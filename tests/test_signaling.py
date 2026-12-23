# Copyright (c) 2026 Elink contributors
"""Local signaling: room membership, framing and connection shutdown."""
from __future__ import annotations


import secrets
import socket
import ssl
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests._raises import raises

from backend.errors.network import NetworkError, TransportClosedError
from backend.event.bus import EventBus
from backend.event.events import Event, PipelineStopped
from backend.security.auth import Authenticator, AuthError, TokenSigner, generate_secret
from backend.session.reconnect import BackoffPolicy
from backend.session.state import SessionState, SessionStateMachine, StateChange
from backend.signaling import messages as msg
from backend.signaling.client import SignalingClient
from backend.signaling.sdp import SdpError, SdpSession
from backend.signaling.server import SignalingServer, create_authenticator


class LifecycleTests(unittest.TestCase):
    def test_repeated_unsubscribe_does_not_remove_another_registration(self) -> None:
        changes: list[StateChange] = []
        machine = SessionStateMachine()
        unsubscribe = machine.on_change(changes.append)
        machine.on_change(changes.append)
        unsubscribe()
        unsubscribe()
        connecting = machine.transition(SessionState.CONNECTING)
        machine.transition(SessionState.CONNECTING)
        self.assertEqual(changes, [connecting])
        self.assertEqual(machine.history, [connecting])

    def test_cancel_after_clear_does_not_remove_a_new_subscription(self) -> None:
        events: list[Event] = []
        bus = EventBus()
        unsubscribe = bus.subscribe(Event, events.append)
        bus.clear()
        bus.subscribe(Event, events.append)
        unsubscribe()
        stopped = PipelineStopped(stage="video")
        bus.publish(stopped)
        self.assertEqual(events, [stopped])

    def test_unlimited_retry_keeps_the_backoff_bounded(self) -> None:
        policy = BackoffPolicy(initial_s=1.0, multiplier=2.0, max_s=16.0, jitter=0.0)
        self.assertEqual(policy.delay_for(2048), policy.max_s)

    def test_session_and_media_attributes_do_not_leak_between_sections(self) -> None:
        session = SdpSession.parse(
            "v=0\na=ext:session\nm=video 9 RTP/AVP 96\na=ext:video\n"
            "a=rtpmap:96 H264/90000\na=fmtp:96 mode=1; flags=2\n"
            "m=audio 9 RTP/AVP 111\na=ext:audio\na=rtpmap:111 opus/48000/2\n",
        )
        self.assertEqual(session.attributes, ["ext:session"])
        video, audio = session.media
        self.assertEqual(video.get_all("ext"), ["video"])
        self.assertEqual(video.rtpmap, {"96": "H264/90000"})
        self.assertEqual(video.fmtp, {"96": "mode=1; flags=2"})
        self.assertEqual(audio.get_all("ext"), ["audio"])
        self.assertEqual(audio.rtpmap, {"111": "opus/48000/2"})
        self.assertEqual(audio.fmtp, {})

    @staticmethod
    def test_invalid_numeric_port_reports_an_sdp_error() -> None:
        with raises(SdpError, match="端口"):
            SdpSession.parse("v=0\nm=video \N{SUPERSCRIPT TWO} RTP/AVP 96\n")


class FrameTests(unittest.TestCase):
    def test_incomplete_frames_are_not_padded(self) -> None:
        frame = msg.encode_frame(msg.Ping(nonce="complete"))
        for fragment in (frame[:2], frame[:-1]):
            with self.subTest(fragment=fragment):
                writer, reader = socket.socketpair()
                with writer, reader:
                    writer.sendall(frame + fragment)
                    writer.shutdown(socket.SHUT_WR)
                    message = msg.read_frame(reader)
                    assert isinstance(message, msg.Ping)
                    self.assertEqual(message.nonce, "complete")
                    self.assertIsNone(msg.read_frame(reader))

    def test_malformed_fields_do_not_become_anonymous_joins(self) -> None:
        for data in (
            b"\xff",
            b'{"type":[]}',
            b'{"type":"Join","payload":[]}',
            b'{"type":"Join","payload":{"session_id":42}}',
            b'{"type":"Join","payload":{"token":[]}}',
            b'{"type":"Join","payload":{"unknown":true}}',
            b'{"type":"Ping","payload":{"id":false}}',
            b'{"type":"Ping","payload":{"timestamp":true}}',
            b'{"type":"CapabilityOffer","payload":{"codecs":[23]}}',
            b'{"type":"IceCandidate","payload":{"sdp_m_line_index":false}}',
        ):
            with self.subTest(data=data), raises(msg.SignalingError):
                msg.decode(data)
        offer = msg.CapabilityOffer(codecs=("h264", "av1"), encoders=("libx264",))
        self.assertEqual(msg.decode(msg.encode(offer)), offer)
        self.assertEqual(
            msg.decode(b'{"type":"Ping","payload":{"id":"n","timestamp":42}}'),
            msg.Ping(id="n", timestamp=42.0),
        )

    def test_invalid_length_is_rejected_before_receiving_the_body(self) -> None:
        for length in (0, msg.MAX_FRAME + 1):
            writer, reader = socket.socketpair()
            with self.subTest(length=length), writer, reader:
                writer.sendall(length.to_bytes(4, "big"))
                writer.shutdown(socket.SHUT_WR)
                with raises(NetworkError):
                    msg.read_frame(reader)


class SignalingTests(unittest.TestCase):
    def start_server(self, server: SignalingServer) -> tuple[str, int]:
        address = server.start()
        self.addCleanup(server.stop)
        return address

    def test_external_listener_requires_both_tls_and_authenticated_join(self) -> None:
        address = "192.0.2.1"
        with raises(NetworkError, match="TLS"):
            SignalingServer(address, 0).start()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        anonymous = create_authenticator(secrets.token_hex(), allow_anonymous=True)
        for auth, required in ((None, True), (anonymous, True), (None, False)):
            server = SignalingServer(
                address,
                0,
                tls_context=tls,
                authenticator=auth,
                require_join_auth=required,
            )
            with self.subTest(required=required, auth=auth), raises(AuthError):
                server.start()

    def test_missing_authenticator_rejects_join_and_closes(self) -> None:
        server = SignalingServer(port=0)
        with socket.create_connection(self.start_server(server), timeout=2) as sock:
            sock.sendall(msg.encode_frame(msg.Join(session_id="private")))
            error = msg.read_frame(sock)
            assert isinstance(error, msg.ErrorMessage)
            self.assertEqual(error.code, "auth_failed")
            self.assertTrue(error.fatal)
            self.assertIsNone(msg.read_frame(sock))
            self.assertFalse(server.peers_in("private"))

    def test_scoped_rejoin_revokes_old_membership_and_rejects_other_room(self) -> None:
        signer = TokenSigner(generate_secret())
        server = SignalingServer(port=0, authenticator=Authenticator(signer))
        client = SignalingClient(*self.start_server(server))
        self.addCleanup(client.close)
        client.connect()
        ticket = signer.issue("viewer", session_id="alpha")
        accepted = client.request(msg.Join(session_id="alpha", token=ticket), msg.Join, 2)
        self.assertEqual(accepted.session_id, "alpha")
        self.assertEqual(len(server.peers_in("alpha")), 1)
        refusal = client.request(msg.Join(session_id="beta", token=ticket), msg.ErrorMessage, 2)
        self.assertEqual(refusal.code, "auth_failed")
        self.assertTrue(refusal.fatal)
        self.assertFalse(server.peers_in("alpha"))
        self.assertFalse(server.peers_in("beta"))

    def test_bye_and_leave_revoke_relay_but_allow_rejoining(self) -> None:
        server = SignalingServer(port=0, require_join_auth=False)
        client = SignalingClient(*self.start_server(server))
        self.addCleanup(client.close)
        client.connect()
        for departure in (msg.Bye(), msg.Leave()):
            client.request(msg.Join(), msg.Join, 2)
            client.send(departure)
            self.assertEqual(client.request(msg.Offer(), msg.ErrorMessage, 2).code, "not_joined")
        server.stop()
        with raises(TransportClosedError):
            client.request(msg.Ping(), msg.Pong, 2)

    def test_disconnect_wakes_request_and_reconnect_has_no_stale_response(self) -> None:
        received = threading.Event()
        reasons: list[str] = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            client = SignalingClient(
                "127.0.0.1",
                listener.getsockname()[1],
                on_disconnect=reasons.append,
                on_message=lambda _: received.set(),
            )
            self.addCleanup(client.close)
            client.connect()
            first, _ = listener.accept()
            with first, ThreadPoolExecutor(max_workers=1) as pool:
                first.settimeout(2)
                pending = pool.submit(client.request, msg.Ping(), msg.Pong, 3)
                self.assertIsInstance(msg.read_frame(first), msg.Ping)
                with raises(NetworkError, match="已有请求"):
                    client.request(msg.Ping(), msg.Pong, 1)
                client.close()
                client.close()
                with raises(TransportClosedError):
                    pending.result(timeout=1)
            self.assertEqual(reasons, ["client closed"])
            client.connect()
            second, _ = listener.accept()
            with second:
                second.sendall(msg.encode_frame(msg.Pong(nonce="new")))
                self.assertTrue(received.wait(2))
                self.assertTrue(client.connected)


if __name__ == "__main__":
    unittest.main()
