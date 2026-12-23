"""协议层回归测试：RTP / FEC / 抖动缓冲 / SDP / 控制帧。

不依赖 pytest，可直接运行：

    python tests/test_protocols.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.control_channel import protocol  # noqa: E402
from backend.media.container.rtp import (  # noqa: E402
    H264RtpDepacketizer,
    H264RtpPacketizer,
    depacketize_video,
    packetize_video,
)
from backend.media.packet import Packet  # noqa: E402
from backend.media.stream import CodecId  # noqa: E402
from backend.media.sync.jitter_buffer import JitterBuffer  # noqa: E402
from backend.media.timebase import Timebase  # noqa: E402
from backend.qos.fec import XorFecDecoder, XorFecEncoder  # noqa: E402
from backend.signaling.sdp import (  # noqa: E402
    SdpSession,
    build_answer,
    build_offer,
    negotiate_codecs,
)
import secrets
import socket
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TYPE_CHECKING
from backend.media.container.rtp import H264RtpDepacketizer, H264RtpPacketizer, RtpPacket, depacketize_video, packetize_video
from backend.media.video.codec.decoding.h264.h264 import parse_sps_dimensions
from backend.nat.candidate import Candidate, CandidatePair, CandidateType
from backend.nat.stun import ATTR_ERROR_CODE, ATTR_XOR_MAPPED_ADDRESS, CLASS_ERROR, CLASS_INDICATION, CLASS_REQUEST, CLASS_SUCCESS, HEADER_SIZE, METHOD_BINDING, StunClient, StunError, StunMessage, decode_message_type, encode_message_type, parse_address, xor_address
from backend.security.dtls_srtp import DtlsSrtpParameters, SrtpError
from backend.signaling.sdp import SdpError, SdpSession, build_answer, build_offer, negotiate_codecs


def _nal(nal_type: int, size: int) -> bytes:
    """构造一段 NAL 负载（避免以 0x00 结尾：Annex-B 会把尾部零当作对齐字节剥离）。"""
    return bytes([0x60 | nal_type]) + (bytes(range(1, 256)) * (size // 255 + 1))[: size - 1]


def test_rtp_roundtrip_small_and_fragmented() -> None:
    """小 NAL 走单包、大 NAL 走 FU-A，两者都要能还原。"""
    timebase = Timebase.mpegts()
    small = b"\x00\x00\x00\x01" + _nal(5, 300)
    large = b"\x00\x00\x00\x01" + _nal(1, 5000)
    packet = Packet(data=small + large, codec=CodecId.H264, timebase=timebase, pts=90000)

    packetizer = H264RtpPacketizer(payload_type=96, ssrc=0x11223344, max_payload=1200)
    rtp_packets = packetizer.packetize(packet)
    assert len(rtp_packets) > 2, f"大 NAL 应被分片，实际只产生 {len(rtp_packets)} 包"
    assert rtp_packets[-1].marker, "最后一个 RTP 包必须带 marker"

    depacketizer = H264RtpDepacketizer(payload_type=96)
    restored = None
    for rtp in rtp_packets:
        restored = depacketizer.push(rtp)
    assert restored is not None, "没有还原出 AU"
    assert restored.data == packet.data, "RTP 还原的码流与原始不一致"
    assert restored.pts == 90000


def test_rtp_unpack_roundtrip() -> None:
    from backend.media.container.rtp import RtpPacket

    original = RtpPacket(
        payload_type=96, sequence=65535, timestamp=123456, ssrc=0xDEADBEEF, payload=b"hello"
    )
    parsed = RtpPacket.unpack(original.pack())
    assert parsed.sequence == 65535
    assert parsed.payload == b"hello"
    assert parsed.marker == original.marker


def test_fec_recovers_single_loss() -> None:
    encoder = XorFecEncoder(block_size=4)
    packets = [f"packet-{index}".encode() + bytes([index]) * 10 for index in range(4)]
    parity = None
    for sequence, payload in enumerate(packets):
        result = encoder.push(sequence, payload)
        if result is not None:
            parity = result
    assert parity is not None, "组满后应产出校验包"

    decoder = XorFecDecoder(block_size=4)
    for sequence, payload in enumerate(packets):
        if sequence == 2:  # 假设第 3 个包丢了
            continue
        decoder.push_data(sequence, payload)

    recovered = decoder.push_parity(parity)
    assert recovered is not None, "FEC 应能恢复单个丢包"
    assert recovered[0] == 2
    assert recovered[1] == packets[2], "恢复的数据与原数据不一致"


def test_jitter_buffer_orders_packets() -> None:
    buffer = JitterBuffer(capacity=16, min_delay_ms=0.0, max_delay_ms=0.0)
    for sequence in (2, 0, 3, 1):
        buffer.push(sequence, sequence * 3000, bytes([sequence]))

    order = []
    deadline = time.monotonic() + 2.0
    while len(order) < 4 and time.monotonic() < deadline:
        item = buffer.pop_ready()
        if item is None:
            time.sleep(0.01)
            continue
        order.append(item.sequence)
    assert order == [0, 1, 2, 3], f"抖动缓冲输出顺序错误: {order}"


def test_sdp_roundtrip_and_negotiation() -> None:
    from backend.security.dtls_srtp import DtlsSrtpParameters

    dtls = DtlsSrtpParameters(fingerprint="sha-256 " + ":".join(["AB"] * 32), setup="actpass")
    offer = build_offer(dtls=dtls)
    text = offer.to_string()
    assert text.startswith("v=0\r\n"), "SDP 必须以 v=0 开头"
    assert "m=video" in text and "m=audio" in text
    assert "a=ice-ufrag:" in text

    parsed = SdpSession.parse(text)
    assert len(parsed.media) == 2
    video = parsed.media_of("video")
    assert video is not None
    assert "H264" in "".join(video.rtpmap.values())

    answer = build_answer(parsed)
    common = negotiate_codecs(parsed, answer, "video")
    assert common == ["H264"], common

    assert parsed.dtls_parameters() is not None, "应能读出 DTLS 参数"


def test_control_frame_streaming() -> None:
    event = protocol.build_mouse_move(100, 200)
    data = protocol.encode_json(event)

    decoder = protocol.FrameDecoder()
    frames = []
    for index in range(0, len(data), 3):  # 故意切成 3 字节的小块，模拟 TCP 粘包
        frames.extend(decoder.push(data[index : index + 3]))
    assert len(frames) == 1, f"应恰好解析出 1 帧，实际 {len(frames)}"

    frame_type, payload = frames[0]
    assert frame_type is protocol.FrameType.JSON
    decoded = protocol.decode_json(payload)
    assert isinstance(decoded, protocol.InputEvent)
    assert decoded.x == 100 and decoded.y == 200


def test_control_frame_resync() -> None:
    """前导脏字节不应导致整条流失效。"""
    event = protocol.build_key_event(65, pressed=True)
    data = protocol.encode_json(event)
    decoder = protocol.FrameDecoder()
    frames = decoder.push(b"\x00\xff" + data)
    assert len(frames) == 1
    assert decoder.dropped == 2


def test_hevc_and_av1_rtp_fragment_roundtrip() -> None:
    body = bytes(range(1, 256)) * 10
    for codec, original in (
        ("hevc", b"\0\0\0\1\x40\x01header\0\0\0\1\x26\x01" + body),
        ("av1", b"\x0a\x03seq\x32\xf6\x13" + body),
    ):
        payloads = list(packetize_video(codec, original))
        assert len(payloads) > 2
        framed = b"".join(len(p).to_bytes(2, "big") + p for p in payloads)
        assert depacketize_video(codec, framed) == original
        try:
            depacketize_video(codec, framed[:-1])
        except ValueError:
            pass
        else:
            raise AssertionError("truncated RTP access unit accepted")


def test_mobile_control_frame() -> None:
    path = Path(__file__).resolve().parents[1] / "protocol/fixtures/v1.json"
    mobile = json.loads(path.read_text(encoding="utf-8"))["mobile"]
    frame = bytes.fromhex(mobile["focus_hex"])
    assert protocol.encode_json(mobile["focus"]) == frame
    [(kind, payload)] = protocol.FrameDecoder().push(frame)
    assert kind == protocol.FrameType.JSON
    assert protocol.decode_json(payload) == protocol.ControlCommand(
        "input_focus", {"active": True, "epoch": 1}
    )


def main() -> int:
    failures = 0
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        try:
            func()
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {name}: {exc}")
        else:
            print(f"[ OK ] {name}")
    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


def test_sps_dimensions_follow_crop_units_and_picture_order() -> None:
    # 20 x 15 macroblocks, cropped by 1+2 units on each axis.
    prefix = bytes.fromhex("0000000167")
    for payload, dimensions in (
        ("42001ff8283fa69a", (314, 234)),  # Baseline, 4:2:0
        ("64001ff3c141fd34d0", (317, 237)),  # High, monochrome
        ("64001faca6f8283cd34d", (314, 468)),  # interlaced, POC cycle
        ("64001f93b08800b8283fa69a", (317, 237)),  # 4:4:4, separate planes, scaling list
    ):
        assert parse_sps_dimensions(prefix + bytes.fromhex(payload)) == dimensions
    for invalid in (
        "",
        "42001ff8",
        "64001f973c141fd34d",  # truncated or unsupported chroma
        "64001fac920a0fe9a680",  # reserved picture order type
        "64001facf0507f03283dd0",  # cropping consumes the entire width
    ):
        assert parse_sps_dimensions(prefix + bytes.fromhex(invalid)) is None

def test_stun_wire_classes_match_rfc_values() -> None:
    transaction_id = bytes.fromhex("b7e7a701bc34d686fa87dfae")
    for message_class, wire_type in (
        (CLASS_REQUEST, 0x0001),
        (CLASS_INDICATION, 0x0011),
        (CLASS_SUCCESS, 0x0101),
        (CLASS_ERROR, 0x0111),
    ):
        message = StunMessage(METHOD_BINDING, message_class, transaction_id)
        encoded = message.pack()
        assert struct.unpack_from("!H", encoded)[0] == wire_type
        assert decode_message_type(wire_type) == (METHOD_BINDING, message_class)
        parsed = StunMessage.unpack(encoded)
        assert (parsed.method, parsed.message_class, parsed.transaction_id) == (
            METHOD_BINDING,
            message_class,
            transaction_id,
        )
    for message_class in (1, 0x20, 0x200):
        try:
            encode_message_type(METHOD_BINDING, message_class)
        except StunError:
            continue
        reason = f"invalid STUN class accepted: {message_class:#x}"
        raise AssertionError(reason)

def test_stun_rejects_truncated_attributes_and_errors() -> None:
    transaction_id = bytes(range(12))
    base = StunMessage(METHOD_BINDING, CLASS_REQUEST, transaction_id).pack()
    # A valid four-byte body header with an attribute whose value is missing.
    truncated = base[:2] + struct.pack("!H", 4) + base[4:HEADER_SIZE] + struct.pack("!HH", 1, 1)
    for invalid in (base + b"x", truncated):
        try:
            StunMessage.unpack(invalid)
        except StunError:
            continue
        reason = "invalid STUN attribute accepted"
        raise AssertionError(reason)
    invalid_error = StunMessage(
        METHOD_BINDING,
        CLASS_ERROR,
        transaction_id,
        [(ATTR_ERROR_CODE, bytes(4))],
    )
    try:
        invalid_error.error()
    except StunError:
        pass
    else:
        reason = "invalid STUN error code accepted"
        raise AssertionError(reason)

def test_stun_xor_address_roundtrips_ipv4_ipv6_and_rejects_bad_lengths() -> None:
    transaction_id = bytes.fromhex("b7e7a701bc34d686fa87dfae")
    for address, port in (("192.0.2.1", 3478), ("2001:db8::1", 5349)):
        encoded = xor_address(address, port, transaction_id)
        assert parse_address(encoded, transaction_id, xored=True) == (address, port)
    invalid_addresses = (
        ("bad address", 80, transaction_id),
        ("127.0.0.1", -1, transaction_id),
        ("::1", 80, b"short"),
    )
    for address, port, transaction in invalid_addresses:
        try:
            xor_address(address, port, transaction)
        except StunError:
            continue
        reason = "invalid XOR address accepted"
        raise AssertionError(reason)
    ipv4 = xor_address("127.0.0.1", 3478, transaction_id)
    ipv6 = xor_address("::1", 3478, transaction_id)
    unknown_family = struct.pack("!BBH", 0, 3, 0) + bytes(16)
    for malformed in (ipv4[:-1], ipv4 + bytes(1), ipv6[:-1], ipv6 + bytes(1), unknown_family):
        try:
            parse_address(malformed, transaction_id, xored=True)
        except StunError:
            continue
        reason = "malformed mapped address accepted"
        raise AssertionError(reason)

@contextmanager
def _stun_responder(
    replies: Callable[[bytes], Iterator[StunMessage]],
) -> Generator[tuple[tuple[str, int], socket.socket], None, None]:
    def respond() -> None:
        request, source = server.recvfrom(2048)
        for reply in replies(StunMessage.unpack(request).transaction_id):
            server.sendto(reply.pack(), source)

    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        server.bind(("127.0.0.1", 0))
        server.settimeout(1.5)
        client.bind(("127.0.0.1", 0))
        worker = pool.submit(respond)
        try:
            yield server.getsockname(), client
        finally:
            worker.result(timeout=2)

def test_stun_udp_client_correlates_success_and_restores_socket_timeout() -> None:
    def replies(request_id: bytes) -> Iterator[StunMessage]:
        other_id = bytes(byte ^ 0xFF for byte in request_id)
        for token, port in ((other_id, 49001), (request_id, 49000)):
            yield StunMessage(
                METHOD_BINDING,
                CLASS_SUCCESS,
                token,
                [(ATTR_XOR_MAPPED_ADDRESS, xor_address("203.0.113.9", port, token))],
            )

    with _stun_responder(replies) as (endpoint, client):
        client.settimeout(2.5)
        original_timeout = client.gettimeout()
        mapped = StunClient(timeout_s=0.5, retries=1).binding(endpoint, client)
        assert mapped == ("203.0.113.9", 49000)
        assert client.gettimeout() == original_timeout

def test_stun_udp_error_and_timeout_restore_borrowed_socket() -> None:
    def reject(transaction_id: bytes) -> Iterator[StunMessage]:
        yield StunMessage(
            METHOD_BINDING,
            CLASS_ERROR,
            transaction_id,
            [(ATTR_ERROR_CODE, struct.pack("!HBB", 0, 4, 1) + b"Unauthorized")],
        )

    with _stun_responder(reject) as (endpoint, client):
        client.settimeout(1.75)
        original_timeout = client.gettimeout()
        error = _binding_error(endpoint, client, timeout_s=0.5)
        assert "401" in error, error
        assert "Unauthorized" in error, error
        assert client.gettimeout() == original_timeout
        client.settimeout(0.0)
        _expect_stun_timeout(client)
        assert not client.getblocking()

def _binding_error(
    endpoint: tuple[str, int],
    client: socket.socket | None,
    *,
    timeout_s: float,
) -> str:
    try:
        StunClient(timeout_s=timeout_s, retries=1).binding(endpoint, client)
    except StunError as exc:
        return str(exc)
    reason = "STUN binding unexpectedly succeeded"
    raise AssertionError(reason)

def _expect_stun_timeout(client: socket.socket | None) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))
        error = _binding_error(silent.getsockname(), client, timeout_s=0.01)
        assert "无响应" in error, error

def test_stun_timeout_on_owned_socket() -> None:
    _expect_stun_timeout(None)

def test_fec_uses_wire_sequence_range_across_uint32_wrap() -> None:
    sequences = (0xFFFFFFFE, 0xFFFFFFFF, 0)
    packets = (b"alpha", b"b", b"longer-payload")
    parity = None
    encoder = XorFecEncoder(block_size=3)
    for sequence, payload in zip(sequences, packets, strict=True):
        parity = encoder.push(sequence, payload)
    assert parity is not None
    decoded = type(parity).unpack(parity.sequence, parity.pack())
    assert decoded.block_start == sequences[0]
    assert decoded.lengths == tuple(map(len, packets))
    decoder = XorFecDecoder(block_size=3)
    decoder.push_data(sequences[0], packets[0])
    decoder.push_data(sequences[2], packets[2])
    assert decoder.push_parity(decoded) == (sequences[1], packets[1])
    assert decoder.stats()["pending_blocks"] == 0

def test_fec_rejects_invalid_block_sizes_and_bounds_pending_data() -> None:
    for size in (0, 1, 65, True):
        try:
            XorFecEncoder(size)
        except ValueError:
            continue
        reason = f"invalid FEC block size accepted: {size}"
        raise AssertionError(reason)
    decoder = XorFecDecoder(block_size=4)
    for sequence in range(96):
        decoder.push_data(sequence + 1, b"x")
    assert decoder.stats()["pending_blocks"] <= 64

def test_candidate_pair_priority_follows_rfc_8445() -> None:
    local = Candidate("192.0.2.1", 10000, type=CandidateType.HOST)
    remote = Candidate("198.51.100.1", 20000, type=CandidateType.SRFLX)

    pair = CandidatePair(local=local, remote=remote)
    assert pair.priority == (remote.priority << 32) + (local.priority << 1) + 1
    assert pair.priority < 1 << 64

    tie_break_pair = CandidatePair(local=remote, remote=local)
    assert tie_break_pair.priority == (remote.priority << 32) + (local.priority << 1)
    assert tie_break_pair.priority < pair.priority

def _check_offer_transport(parsed: SdpSession) -> None:
    assert parsed.dtls_parameters() is not None, "应能读出 DTLS 参数"
    assert all(parsed.ice_credentials)
    for media in parsed.media:
        assert (media.ice_ufrag, media.ice_pwd) == parsed.ice_credentials

def test_sdp_uses_explicit_transport_credentials_once_per_media() -> None:
    dtls = DtlsSrtpParameters(
        fingerprint="sha-256 " + ":".join(["AB"] * 32),
        ice_ufrag="sender",
        ice_pwd=secrets.token_urlsafe(18),
    )
    configured = SdpSession.parse(build_offer(dtls=dtls).to_string())
    assert configured.ice_credentials == (dtls.ice_ufrag, dtls.ice_pwd)
    for media in configured.media:
        assert [a for a in media.attributes if a.startswith("ice-ufrag:")] == ["ice-ufrag:sender"]
        assert [a for a in media.attributes if a.startswith("ice-pwd:")] == [
            f"ice-pwd:{dtls.ice_pwd}",
        ]

def test_offer_validates_explicit_ice_parameters() -> None:
    password = secrets.token_urlsafe(18)
    dtls = DtlsSrtpParameters(
        "sha-256 " + ":".join(["AB"] * 32),
        ice_ufrag="sender",
        ice_pwd=password,
    )
    for transport in (None, dtls):
        offer = build_offer(dtls=transport, ice_ufrag="sender", ice_pwd=password)
        assert offer.ice_credentials == ("sender", password)
    for transport, username, secret in (
        (dtls, "other", password),
        (dtls, "sender", secrets.token_urlsafe(18)),
        (None, "sender\r", password),
        (None, "sender", password + "\na=other"),
    ):
        try:
            build_offer(dtls=transport, ice_ufrag=username, ice_pwd=secret)
        except SdpError:
            continue
        reason = "conflicting or malformed ICE attributes were accepted"
        raise AssertionError(reason)

def test_dtls_rejects_malformed_attributes_before_serialization() -> None:
    fingerprint = "sha-256 " + ":".join(["AB"] * 32)
    password = secrets.token_urlsafe(18)
    offer = DtlsSrtpParameters(fingerprint, ice_ufrag="sender", ice_pwd=password)
    assert offer.to_sdp_attributes() == [
        f"a=fingerprint:{fingerprint}",
        "a=setup:actpass",
        "a=ice-ufrag:sender",
        f"a=ice-pwd:{password}",
    ]
    for invalid in (
        DtlsSrtpParameters(fingerprint.replace(":", "::", 1)),
        DtlsSrtpParameters(fingerprint + "\r\n"),
        DtlsSrtpParameters(fingerprint, setup="unknown"),
        DtlsSrtpParameters(fingerprint, ice_ufrag="sender"),
        DtlsSrtpParameters(fingerprint, ice_pwd=password),
        DtlsSrtpParameters(fingerprint, ice_ufrag="sender", ice_pwd=password + "\na=other"),
    ):
        try:
            invalid.to_sdp_attributes()
        except SrtpError:
            continue
        reason = "invalid DTLS attributes were serialized"
        raise AssertionError(reason)

def test_control_invalid_fields_do_not_discard_the_next_frame() -> None:
    for raw in (
        b'{"kind":"command","name":0}',
        b'{"kind":"command","name":"input_focus","args":[]}',
        b'{"kind":"input","event_type":"key","extra":null}',
        b'{"kind":"input","event_type":"missing"}',
    ):
        reader = protocol.FrameDecoder()
        bad = protocol.encode_frame(protocol.FrameType.JSON, raw)
        event = protocol.build_mouse_button(7, 9, 1, pressed=True)
        rejected, accepted = reader.push(bad + protocol.encode_json(event))
        try:
            protocol.decode_json(rejected[1])
        except protocol.ProtocolError:
            pass
        else:
            reason = "invalid control message accepted"
            raise AssertionError(reason)
        assert protocol.decode_json(accepted[1]) == event

def test_av1_single_and_aggregated_elements_share_fragment_state() -> None:
    def framed(*payloads: bytes) -> bytes:
        return b"".join(len(p).to_bytes(2, "big") + p for p in payloads)

    start = b"\x50\x30ab"
    end_and_next = b"\xa0\x02cd\x30ef"
    assert depacketize_video("av1", framed(start, end_and_next)) == b"\x32\x04abcd\x32\x02ef"
    for invalid in (framed(b"\x10"), framed(start), framed(b"\x90cd"), framed(start, b"\x10cd")):
        try:
            depacketize_video("av1", invalid)
        except ValueError:
            continue
        reason = "accepted an empty element or broken AV1 fragment sequence"
        raise AssertionError(reason)

if __name__ == "__main__":
    sys.exit(main())
