"""SDP test adapter and real aiortc desktop sessions with native media."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from backend.errors.network import NetworkError
from backend.logging.logger import get_logger
from backend.media.packet import Packet
from backend.signaling.sdp import SdpSession, build_answer, build_offer
from backend.transport.webrtc.data_channel import DataChannel, DataChannelConfig
from backend.transport.webrtc.ice import IceTransport
from backend.transport.webrtc.media_track import MediaTrack

logger = get_logger(__name__)
_capability_lock = threading.Lock()


class ConnectionState(str):
    NEW = "new"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass
class PeerConnectionConfig:
    video_payload_type: int = 96
    audio_payload_type: int = 111
    ssrc: int = 0x12345678
    stun_servers: list[tuple[str, int]] = field(default_factory=list)
    data_channel: DataChannelConfig = field(default_factory=DataChannelConfig)


class PeerConnection:
    """一个对端连接。"""

    def __init__(
        self,
        config: PeerConnectionConfig | None = None,
        *,
        local_fingerprint: str = "",
        ice_ufrag: str = "",
        ice_pwd: str = "",
    ) -> None:
        self.config = config or PeerConnectionConfig()
        self.state = ConnectionState.NEW
        self.local_fingerprint = local_fingerprint
        self.ice_ufrag = ice_ufrag
        self.ice_pwd = ice_pwd

        self.ice = IceTransport()
        self.tracks: dict[str, MediaTrack] = {}
        self.data_channel: DataChannel | None = None
        self.remote_sdp: SdpSession | None = None
        self.local_sdp: SdpSession | None = None
        self._created_at = time.time()

    # ---- 协商 ----
    def create_offer(self) -> SdpSession:
        """生成 offer（只调用 ``sdp.py``，不碰字符串）。"""
        self.state = ConnectionState.CONNECTING
        self.ice.gather(self.config.stun_servers)

        from backend.security.dtls_srtp import DtlsSrtpParameters

        dtls = DtlsSrtpParameters(
            fingerprint=self.local_fingerprint or "sha-256 " + "0" * 95,
            setup="actpass",
            ice_ufrag=self.ice_ufrag,
            ice_pwd=self.ice_pwd,
        )
        session = build_offer(
            video_codecs={str(self.config.video_payload_type): "H264/90000"},
            audio_codecs={str(self.config.audio_payload_type): "opus/48000/2"},
            dtls=dtls,
            candidates=list(self.ice.agent.local),
        )
        self.local_sdp = session
        logger.info("已生成 offer: %s", session.describe())
        return session

    def set_remote_description(self, session: SdpSession) -> None:
        """记录对端 SDP 并启动连通性检查。"""
        self.remote_sdp = session
        pair = self.ice.start_checks(session)
        if pair is None:
            self.state = ConnectionState.FAILED
            raise NetworkError("ICE 未能建立连通", detail=self.ice.describe())
        self.state = ConnectionState.CONNECTED
        logger.info("PeerConnection 已连通: %s", self.ice.describe())

    def create_answer(self) -> SdpSession:
        if self.remote_sdp is None:
            raise NetworkError("收到 offer 之前不能生成 answer")
        from backend.security.dtls_srtp import DtlsSrtpParameters

        dtls = DtlsSrtpParameters(
            fingerprint=self.local_fingerprint or "sha-256 " + "0" * 95,
            setup="active",
            ice_ufrag=self.ice_ufrag,
            ice_pwd=self.ice_pwd,
        )
        session = build_answer(self.remote_sdp, dtls=dtls)
        self.ice.attach_local_candidates(session)
        self.local_sdp = session
        self.state = ConnectionState.CONNECTED
        return session

    # ---- 轨道 ----
    def add_track(self, mid: str = "0", codec=None) -> MediaTrack:
        from backend.media.stream import CodecId

        track = MediaTrack(
            payload_type=self.config.video_payload_type,
            ssrc=self.config.ssrc,
            codec=codec or CodecId.H264,
            mid=mid,
        )
        self.tracks[mid] = track
        logger.debug("新增轨道: %s", track.describe())
        return track

    def send_packet(self, packet: Packet, mid: str = "0") -> list[bytes]:
        track = self.tracks.get(mid)
        if track is None:
            raise NetworkError(f"轨道不存在: {mid}")
        return [rtp.pack() for rtp in track.send_packet(packet)]

    def receive_rtp(self, data: bytes, mid: str = "0") -> Packet | None:
        track = self.tracks.get(mid)
        if track is None:
            return None
        return track.receive_rtp(data)

    # ---- DataChannel ----
    def create_data_channel(self, config: DataChannelConfig | None = None) -> DataChannel:
        self.data_channel = DataChannel(config or self.config.data_channel)
        logger.debug("创建 DataChannel: %s", self.data_channel.describe())
        return self.data_channel

    # ---- 生命周期 ----
    def close(self) -> None:
        self.ice.stop()
        for track in self.tracks.values():
            track.close()
        self.tracks.clear()
        if self.data_channel is not None:
            self.data_channel.close()
            self.data_channel = None
        self.state = ConnectionState.CLOSED
        logger.info("PeerConnection 已关闭（存活 %.1fs）", time.time() - self._created_at)

    def describe(self) -> str:
        return (
            f"PeerConnection[{self.state}] tracks={len(self.tracks)} "
            f"ice={self.ice.state} uptime={time.time() - self._created_at:.1f}s"
        )


class RtcSession:
    """Actual aiortc session, signaled over the existing desktop connection."""

    def __init__(self, service, config, settings, renderer=None):
        import asyncio

        from aiortc import RTCConfiguration, RTCPeerConnection

        from backend.control_channel.datachannel import RtcControlChannel

        self.service, self.config, self.settings = service, config, settings
        self.metrics = service._video_metrics
        self.renderer = renderer
        self.loop = asyncio.get_running_loop()
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.control = RtcControlChannel(self.loop, self.fail)
        self.tracks = []
        self.tasks = set()
        self.adapter = self.encoder = None
        self._failure = None
        self._loss = {}
        self._last_stats = time.monotonic()
        self._last_bytes = self._last_frames = 0
        self._last_payload = 0
        self._connected = False
        self._closing = False
        self._update_lock = asyncio.Lock()
        self._adjusting = False
        self._feedback_stamp = self._feedback_at = None
        self._last_captured = 0
        self.pc.on("datachannel", self.control.attach)
        self.pc.on("track", self._track)
        self.pc.on("connectionstatechange", self._state)
        self.pc.on("iceconnectionstatechange", self._transport_state)
        self._transport_snapshot()

    def fail(self, exc):
        if self._closing or self.service._stop.is_set() or self.service._expected_stop.is_set():
            return
        try:
            self._transport_snapshot()
        except Exception:
            logger.debug("记录 WebRTC 失败状态时发生错误", exc_info=True)
        self._failure = exc
        if type(exc).__name__ == "CaptureError":
            # Notify before closing the peer: track-ended can otherwise win the negotiation race.
            self.service.record_failure(exc)
            self.service.state_changed.emit("error", str(exc))
        self.service._stop.set()

    def _task(self, coroutine):
        import asyncio

        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def _transport_snapshot(self):
        """Refresh the best-effort WebRTC transport snapshot in session stats."""
        from backend.transport.webrtc.ice import describe_runtime_ice

        snapshot = {
            "connection_state": getattr(self.pc, "connectionState", "unknown"),
            "ice_state": getattr(self.pc, "iceConnectionState", "unknown"),
            "dtls_state": "unknown",
            "local_candidates": [],
            "selected_pairs": [],
        }
        try:
            snapshot["selected_pairs"] = describe_runtime_ice(self.pc)
        except Exception:
            logger.debug("读取 WebRTC ICE 诊断失败", exc_info=True)
        snapshot["local_candidates"] = self._local_candidate_snapshot()
        try:
            transports = {}
            for transceiver in self.pc.getTransceivers():
                sender = getattr(transceiver, "sender", None)
                transport = getattr(sender, "transport", None)
                if transport is not None:
                    transports[id(transport)] = transport
            sctp = getattr(self.pc, "sctp", None)
            if sctp is not None and getattr(sctp, "transport", None) is not None:
                transport = sctp.transport
                transports[id(transport)] = transport
            states = [getattr(transport, "state", "unknown") for transport in transports.values()]
            snapshot["dtls_state"] = states[0] if len(states) == 1 else states
        except Exception:
            logger.debug("读取 WebRTC DTLS 诊断失败", exc_info=True)
        self.service.stats.extra["rtc_transport"] = snapshot
        return snapshot

    def _local_candidate_snapshot(self):
        candidates = []
        seen = set()
        try:
            transports = {}
            for transceiver in self.pc.getTransceivers():
                sender = getattr(transceiver, "sender", None)
                dtls_transport = getattr(sender, "transport", None)
                ice_transport = getattr(dtls_transport, "transport", None)
                if ice_transport is not None:
                    transports[id(ice_transport)] = ice_transport
            sctp = getattr(self.pc, "sctp", None)
            if sctp is not None and getattr(sctp, "transport", None) is not None:
                ice_transport = getattr(sctp.transport, "transport", None)
                if ice_transport is not None:
                    transports[id(ice_transport)] = ice_transport
            for transport in transports.values():
                gatherer = getattr(transport, "iceGatherer", None)
                if gatherer is None:
                    continue
                try:
                    local_candidates = gatherer.getLocalCandidates()
                except (AttributeError, RuntimeError):
                    continue
                for candidate in local_candidates:
                    entry = {
                        "address": getattr(candidate, "ip", None),
                        "port": getattr(candidate, "port", None),
                        "protocol": getattr(candidate, "protocol", None),
                        "type": getattr(candidate, "type", None),
                    }
                    key = (entry["address"], entry["port"], entry["protocol"], entry["type"])
                    if key not in seen:
                        seen.add(key)
                        candidates.append(entry)
        except Exception:
            logger.debug("读取本地 ICE 候选诊断失败", exc_info=True)
        return candidates

    async def _transport_state(self):
        self._transport_snapshot()

    async def _state(self):
        self._transport_snapshot()
        if self.pc.connectionState == "connected":
            self._connected = True
            from backend.qos.pacing import mark_rtc_sockets
            from backend.transport.webrtc.ice import describe_runtime_ice

            mark_rtc_sockets(self.pc)
            self.service.stats.extra["ice_routes"] = describe_runtime_ice(self.pc)
        elif self.pc.connectionState in {"failed", "closed"} and not self._closing:
            self.fail(NetworkError("WebRTC 连接已断开"))

    def _track(self, track):
        from backend.transport.webrtc.media_track import LatestQueue

        track._queue = LatestQueue(maxsize=1 if track.kind == "video" else 3)
        if track.kind == "video":
            track._queue.metrics = self.metrics
        self._task(self._consume(track))

    async def _consume(self, track):
        import asyncio

        import av
        from aiortc.mediastreams import MediaStreamError

        from backend.media.frame import Frame

        try:
            if track.kind == "audio":
                from backend.platform import detect

                if not detect().is_windows:
                    # Drain the negotiated track so decoded samples cannot accumulate.
                    while not self.service._stop.is_set():
                        await track.recv()
                    return
                from backend.media.audio.playback.windows.wasapi_playback import WasapiPlayback

                output = WasapiPlayback()
                self.service._audio_output = output
                output.volume = self.settings.volume / 100
                try:
                    output.open()
                except Exception as exc:
                    self.service.log.emit(f"系统声音播放不可用：{exc}", "warn")
                    return
                resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000)
            while not self.service._stop.is_set():
                image = await track.recv()
                if track.kind == "video":
                    frame = Frame.from_av(image, native=True)
                    self.metrics.record("delivered", frame.pts)
                    self.renderer.render(frame)
                else:
                    for audio in resampler.resample(image):
                        output.write_samples(audio.to_ndarray().T.copy())
                        stats = self.service.stats.extra
                        stats["audio_frames"] = stats.get("audio_frames", 0) + 1
        except (MediaStreamError, asyncio.CancelledError):
            if not self._closing and not self.service._stop.is_set():
                self.fail(NetworkError("WebRTC 媒体轨道已结束"))
        except Exception as exc:
            self.fail(exc)

    async def prepare(self):
        import copy
        from types import SimpleNamespace

        from aiortc import RTCRtpSender, rtcrtpreceiver
        from aiortc.codecs import CODECS
        from aiortc.rtcrtpparameters import RTCRtcpFeedback, RTCRtpCodecParameters

        from backend.bootstrap import build_capture, prepare_environment
        from backend.media.stream import CodecId, StreamInfo
        from backend.media.video.codec.inprocess import InprocessEncoder
        from backend.pipeline.receive_pipeline import ReceivePipelineStats
        from backend.pipeline.video_pipeline import VideoPipelineStats
        from backend.qos.pacing import install_rtp_pacer
        from backend.transport.webrtc.media_track import (
            DesktopTrack,
            EncodeAhead,
            LoopbackTrack,
            SelectedEncoder,
            tune_receiver,
        )

        # Keep the negotiated H.264 level consistent with 1080p120/4K60.
        with _capability_lock:
            if not any(
                c.mimeType.lower() == "video/h264"
                and c.parameters.get("profile-level-id") == "640034"
                for c in CODECS["video"]
            ):
                template = copy.deepcopy(
                    next(c for c in CODECS["video"] if c.mimeType.lower() == "video/h264")
                )
                template.payloadType = max(c.payloadType for c in CODECS["video"]) + 1
                template.parameters["profile-level-id"] = "640034"
                CODECS["video"].append(template)
            for subtype in ("H265", "AV1"):
                if not any(
                    c.mimeType.lower() == f"video/{subtype.lower()}" for c in CODECS["video"]
                ):
                    CODECS["video"].append(
                        RTCRtpCodecParameters(
                            mimeType=f"video/{subtype}",
                            clockRate=90000,
                            payloadType=max(c.payloadType for c in CODECS["video"]) + 1,
                            rtcpFeedback=[RTCRtcpFeedback("nack"), RTCRtcpFeedback("nack", "pli")],
                        )
                    )
            if not getattr(rtcrtpreceiver.depayload, "_elink", False):
                original_depayload = rtcrtpreceiver.depayload

                def depayload(codec, payload):
                    if codec.mimeType.lower() in {"video/h265", "video/av1"}:
                        return len(payload).to_bytes(2, "big") + payload
                    return original_depayload(codec, payload)

                depayload._elink = True
                rtcrtpreceiver.depayload = depayload
        _, registry = prepare_environment(self.config)
        codec = self.config.encode.codec
        mime = "video/h265" if codec == "hevc" else f"video/{codec}"
        stream = StreamInfo(
            codec=CodecId(codec),
            width=self.config.encode.width,
            height=self.config.encode.height,
            framerate=self.config.capture.fps,
        )
        host = self.service.mode == "host"
        stats = VideoPipelineStats() if host else ReceivePipelineStats()
        self.service._pipeline = SimpleNamespace(stats=stats, stream=stream, capture=None)
        self.service._control = self.control
        if host:
            from backend.input_injection.session import InputSession
            from backend.platform import detect
            from backend.qos.congestion_control import VideoAdaptation
            from backend.qos.stats import HostResources

            self._resources = HostResources()
            self._resource_read = None
            self._effective_fps = self.settings.fps
            self._adaptation = VideoAdaptation(self.settings.fps, self.settings.bitrate_kbps)
            self.service._input_session = InputSession(
                self.service._inject_remote_input,
                notify=self.control.send_command,
                allow_text=self.settings.mobile_session and detect().is_windows,
                allow_touch=self.settings.mobile_session
                and self.settings.mobile_touch
                and detect().is_windows,
            )
            self.control.on_message(
                lambda event: self.service._on_remote_input(event, self.settings)
                if self.service._control is self.control and not self.service._stop.is_set()
                else None
            )
            if getattr(self.service, "_portal", None) is not None:
                from backend.media.video.capture.linux.portal import PortalCapture

                capture = PortalCapture(self.service._portal, self.config.capture)
            else:
                capture = build_capture(self.config)

            if detect().is_windows:
                from backend.media.video.codec.d3d11_encoder import available

                capture.gpu_enabled = available(self.config.encode)
            preferred = getattr(self.service, "_preferred_capture", False)
            if preferred:
                capture.preferred_start = True
            self.service._pipeline.capture = capture
            video = DesktopTrack(capture, self.fail, self.metrics)
            self.tracks.append(video)
            if preferred or not detect().is_windows:
                await video.ready.wait()
                if self._failure:
                    raise self._failure
                if capture.config.backend == "auto":
                    from dataclasses import replace

                    self.settings = replace(self.settings, capture_backend="auto")
                    self.service._host_live = self.settings
            self.encoder = registry.create_encoder(
                codec, self.settings.encoder, stream, self.config.encode
            )
            if not isinstance(self.encoder, InprocessEncoder):
                raise NetworkError("WebRTC 编码器需要可用的进程内实现")
            sender = self.pc.addTrack(video)
            sender._RTCRtpSender__encoder = SelectedEncoder(self.encoder, stats, self.fail, video)
            self._encode_ahead = EncodeAhead(sender)
            if detect().is_windows and (
                not self.settings.mobile_session or self.settings.mobile_audio
            ):
                self.tracks.append(
                    LoopbackTrack(
                        lambda exc: self.service.log.emit(f"系统声音采集不可用：{exc}", "warn")
                    )
                )
                self.pc.addTrack(self.tracks[-1])
            else:
                self.pc.addTransceiver("audio", direction="inactive")
            self.control.attach(self.pc.createDataChannel("control", ordered=True))
            # Keep both streams reliable on the shared SCTP association. Motion
            # stays unordered: the receiver discards late positions by sequence.
            self.control.attach(self.pc.createDataChannel("motion", ordered=False))
        else:
            self.control.on_message(
                lambda event: self.service._on_remote_event(event, self.settings)
                if self.service._control is self.control and not self.service._stop.is_set()
                else None
            )
            transceiver = self.pc.addTransceiver("video", direction="recvonly")
            self.pc.addTransceiver("audio", direction="recvonly")
            self.adapter = registry.create_decoder(
                codec, self.settings.decoder, stream, self.config.encode
            )
            self.adapter.output_callback = None
            self._receiver_cleanup = tune_receiver(
                transceiver.receiver,
                self.adapter,
                self.fail,
                stats,
                self.metrics,
                fps=self.config.capture.fps,
            )
            self.adapter = self._receiver_cleanup.decoder
            self.renderer.metrics = self.metrics
            self.renderer.open()
            if hasattr(self.renderer, "prepare_ms"):
                stats.extra["display_prepare_ms"] = self.renderer.prepare_ms
        for transceiver in self.pc.getTransceivers():
            if transceiver.kind == "video":
                preferences = [
                    c
                    for c in RTCRtpSender.getCapabilities("video").codecs
                    if c.mimeType.lower() == mime
                ]
                if host and self.config.encode.h264_baseline_31:
                    preferences = [
                        c
                        for c in preferences
                        if c.parameters.get("profile-level-id") == "42e01f"
                        and str(c.parameters.get("packetization-mode")) == "1"
                    ]
                    if not preferences:
                        raise NetworkError("当前 WebRTC 不支持移动端 H.264 Baseline 3.1")
                else:
                    preferences.sort(key=lambda c: c.parameters.get("profile-level-id") != "640034")
                transceiver.setCodecPreferences(preferences)
        stats.extra["encoder" if host else "decoder"] = (
            self.settings.encoder if host else self.settings.decoder
        )
        if host:
            stats.extra["capture_ms"] = video.capture_ms
        install_rtp_pacer(
            self.pc, self.config.encode.bitrate_kbps * 1000, self.config.capture.fps, self.metrics
        )
        for transport in {t.sender.transport for t in self.pc.getTransceivers()}:
            original = transport._send_rtp

            async def send(data, original=original):
                try:
                    await original(data)
                except Exception as exc:
                    self.fail(exc)
                    raise

            transport._send_rtp = send
        if host:
            self.service.host_prepared.emit()
            await self.pc.setLocalDescription(await self.pc.createOffer())
            self.service.rtc_signal.emit({"type": "offer", "sdp": self.pc.localDescription.sdp})

    async def signal(self, value):
        from aiortc import RTCSessionDescription

        if (
            not isinstance(value, dict)
            or value.get("type") not in {"offer", "answer"}
            or not isinstance(value.get("sdp"), str)
            or len(value["sdp"]) > 100000
        ):
            raise NetworkError("WebRTC 会话描述无效")
        expected = "answer" if self.service.mode == "host" else "offer"
        if value["type"] != expected:
            raise NetworkError("WebRTC 会话描述角色不匹配")
        await self.pc.setRemoteDescription(RTCSessionDescription(**value))
        if value["type"] == "offer":
            await self.pc.setLocalDescription(await self.pc.createAnswer())
            self.service.rtc_signal.emit({"type": "answer", "sdp": self.pc.localDescription.sdp})

    async def reconfigure(self, picture, selection):
        from dataclasses import replace

        from backend.qos.congestion_control import VideoAdaptation

        async with self._update_lock:
            if (
                "capture_backend" in picture
                and selection["encoder"] == self.settings.encoder
                and all(
                    picture[k] == getattr(self.settings, k)
                    for k in ("width", "height", "fps", "bitrate_kbps")
                )
            ):
                # Keep the current adaptive limits when only the capture policy changes.
                await self._apply_picture(
                    dict(
                        picture,
                        fps=self._effective_fps,
                        bitrate_kbps=self.config.encode.bitrate_kbps,
                    ),
                    selection,
                )
                self.settings = replace(self.settings, capture_backend=picture["capture_backend"])
                self.service._host_live = self.settings
                return
            await self._apply_picture(picture, selection)
            self.settings = replace(self.settings, **picture, encoder=selection["encoder"])
            self.service._host_live = self.settings
            self._adaptation = VideoAdaptation(self.settings.fps, self.settings.bitrate_kbps)
            self.service.stats.extra.pop("adaptation_reason", None)

    async def _apply_picture(self, picture, selection):
        import asyncio
        from dataclasses import replace

        from backend.qos.pacing import install_rtp_pacer

        previous = dict(
            width=self.encoder.stream.width,
            height=self.encoder.stream.height,
            fps=self._effective_fps,
            bitrate_kbps=self.config.encode.bitrate_kbps,
        )
        track = next(t for t in self.tracks if t.kind == "video")
        capture_changed = any(picture[k] != previous[k] for k in ("width", "height", "fps"))
        capture = getattr(track, "capture", None)
        switching = "capture_backend" in picture
        if switching:
            previous.update(capture_backend=capture.config.backend, restore_backend=capture.backend)
            capture_changed = True
        if (switching or getattr(capture, "backend", None) == "wgc") and getattr(
            capture, "backend", None
        ) not in ("x11grab", "pipewire"):
            from backend.media.video.codec.d3d11_encoder import available

            previous["gpu_enabled"] = track.capture.gpu_enabled
            gpu = available(replace(self.config.encode, encoder=selection["encoder"]))
            picture = dict(picture, gpu_enabled=gpu)
            capture_changed |= gpu != previous["gpu_enabled"]
        async with self._encode_ahead.ordered_update():
            if capture_changed:
                await asyncio.wrap_future(track.request_update(picture))
            try:
                stream = self.encoder.stream.copy_with(
                    width=picture["width"], height=picture["height"], framerate=picture["fps"]
                )
                config = replace(
                    self.config.encode,
                    width=picture["width"],
                    height=picture["height"],
                    framerate=picture["fps"],
                    bitrate_kbps=picture["bitrate_kbps"],
                    encoder=selection["encoder"],
                )
                await asyncio.wrap_future(self.encoder.request_update(stream, config))
            except (Exception, asyncio.CancelledError):
                if capture_changed:
                    await asyncio.wrap_future(track.request_update(previous))
                    self.encoder.force_keyframe = True
                raise
        self.config.encode = config
        self._effective_fps = picture["fps"]
        self.service._pipeline.stream = stream
        self.service._pipeline.stats.extra["encoder"] = selection["encoder"]
        install_rtp_pacer(self.pc, picture["bitrate_kbps"] * 1000, picture["fps"])

    async def _adjust_video(self, controller, fps, kbps, reason):
        try:
            async with self._update_lock:
                if (
                    controller is not self._adaptation
                    or self._closing
                    or self.service._stop.is_set()
                ):
                    return
                picture = dict(
                    width=self.encoder.stream.width,
                    height=self.encoder.stream.height,
                    fps=fps,
                    bitrate_kbps=kbps,
                )
                await self._apply_picture(picture, {"encoder": self.settings.encoder})
                self.service.stats.extra["adaptation_reason"] = reason
                logger.info("WebRTC video %s: %s fps, %s kbps", reason, fps, kbps)
        except Exception:
            self.service.stats.extra["adaptation_reason"] = reason + "-failed"
            logger.warning(
                "WebRTC video update failed: %s, %s fps, %s kbps", reason, fps, kbps, exc_info=True
            )
        finally:
            self._adjusting = False

    def _sample_video(self, now, feedback, stats, pipeline):
        from backend.qos.stats import QualitySample

        video = next(t for t in self.tracks if t.kind == "video")
        captured = video.frames

        def recent_mean(values, count):
            recent = list(values.copy())[-min(count, 240) :] if values and count > 0 else []
            return sum(recent) / len(recent) if recent else None

        # Never count repeated getStats snapshots as new RTCP reports.
        if feedback is not None and feedback.timestamp != self._feedback_stamp:
            self._feedback_stamp, self._feedback_at = feedback.timestamp, now
            if feedback.roundTripTime is not None:
                stats.extra.update(rtt_ms=feedback.roundTripTime * 1000, rtt_sampled_at=now)
        pacers = {
            getattr(t.sender.transport, "_elink_pacer", None) for t in self.pc.getTransceivers()
        }
        resources = {}
        if self._resource_read is not None and self._resource_read.done():
            resources = self._resource_read.result()
            self._resource_read = None
        if self._resource_read is None:
            self._resource_read = self.loop.run_in_executor(None, self._resources.sample)
        sample = QualitySample(
            timestamp=now,
            actual_fps=stats.fps,
            bitrate_kbps=stats.bitrate_kbps,
            activity_fps=getattr(getattr(video, "activity", None), "fps", None),
            feedback_age=now - self._feedback_at if self._feedback_at is not None else None,
            loss_rate=feedback.fractionLost / 256 if feedback else 0,
            jitter_ms=feedback.jitter / 90 if feedback else 0,
            rtt_ms=(feedback.roundTripTime or 0) * 1000 if feedback else 0,
            capture_ms=recent_mean(video.capture_ms, captured - self._last_captured),
            encode_ms=recent_mean(
                pipeline.extra.get("encode_ms"), pipeline.frames_encoded - self._last_frames
            ),
            send_wait_ms=max((p.take_wait_ms() for p in pacers if p), default=0),
            **resources,
        )
        self._last_captured = captured
        controller = self._adaptation
        stats.extra.update(
            video_load=vars(sample),
            stale_frames=video.stale_frames,
            requested_fps=controller.target_fps,
            requested_kbps=controller.target_kbps,
            effective_fps=self._effective_fps,
            effective_kbps=self.config.encode.bitrate_kbps,
        )
        if self._adjusting or self._update_lock.locked() or not self._connected:
            return
        change = controller.decide(sample, self._effective_fps, self.config.encode.bitrate_kbps)
        stats.extra["adaptation_hold"] = controller.hold_reason
        if change:
            self._adjusting = True
            self._task(self._adjust_video(controller, *change))

    async def run(self):
        import asyncio

        from backend.control_channel.base import ChannelState
        from backend.control_channel.protocol import ControlCommand

        await self.prepare()
        self.service._rtc_ready.set()
        available = False
        next_progress = 0.0
        try:
            while not self.service._stop.is_set():
                while not self.service._rtc_inbox.empty():
                    await self.signal(self.service._rtc_inbox.get_nowait())
                if self.control.state == ChannelState.OPEN:
                    if not available:
                        available = True
                        self.service.input_available.emit(True)
                        self.service.control_changed.emit("WebRTC 控制通道已连接")
                    if self.service.mode == "host":
                        capture = self.service._pipeline.capture
                        cursor = getattr(capture, "cursor_state", {})
                        if self.service._input_session:
                            self.service._input_session.watchdog()
                            now = time.monotonic()
                            if now >= next_progress:
                                next_progress = now + 0.25
                                progress = self.service._input_session.progress()
                                self.service.stats.extra["input_local"] = progress
                                cursor = {**cursor, "input_progress": progress}
                        self.control.send_command(ControlCommand("cursor", cursor))
                    else:
                        self.service.input_heartbeat(self.control)
                elif available:
                    raise NetworkError("WebRTC 控制通道已断开")
                if time.monotonic() - self._last_stats >= 1:
                    await self.sample_stats()
                await asyncio.sleep(0.05)
            if self._failure:
                raise self._failure
        finally:
            await self.close()

    async def sample_stats(self):
        from backend.control_channel.protocol import ControlCommand

        stats = self.service.stats
        extra = stats.extra
        extra["input_channel"] = self.control.snapshot()
        if self.service.mode == "viewer":
            with self.service._input_lock:
                extra["input_local"] = dict(
                    epoch=self.service._input_epoch,
                    generated=self.service._received_moves,
                    merged=self.service._merged_moves,
                    sent=self.service._moves_sent,
                    recovering=self.service._recovering,
                )
        extra.pop("packet_loss_percent", None)
        report = await self.pc.getStats()
        network_bytes = 0
        payload_bytes = 0
        feedback = None
        for item in report.values():
            if item.type == "outbound-rtp" and item.kind == "video":
                payload_bytes += item.bytesSent
            if item.type == "transport":
                network_bytes += (
                    item.bytesSent if self.service.mode == "host" else item.bytesReceived
                )
            if item.type in {"inbound-rtp", "remote-inbound-rtp"} and item.kind == "video":
                previous = self._loss.get(item.id)
                total = item.packetsReceived + item.packetsLost
                if previous and total > previous[0]:
                    loss = max(0, item.packetsLost - previous[1]) / (total - previous[0])
                    extra["packet_loss_percent"] = min(100, loss * 100)
                self._loss[item.id] = (total, item.packetsLost)
                if item.type == "remote-inbound-rtp":
                    feedback = item
        now = time.monotonic()
        interval = now - self._last_stats
        pipeline_stats = self.service._pipeline.stats
        host = self.service.mode == "host"
        frames = pipeline_stats.frames_encoded if host else self.service._presented
        stats.fps = (frames - self._last_frames) / interval
        stats.bitrate_kbps = max(0, network_bytes - self._last_bytes) * 8 / interval / 1000
        stats.bytes_out = network_bytes
        stats.frames_out = frames
        stats.elapsed_s = now - self.service._started_at
        if host:
            self._sample_video(now, feedback, stats, pipeline_stats)
        window = self.metrics.snapshot(interval)
        window["session"] = id(self)
        if not host and hasattr(self, "_receiver_cleanup"):
            window["decode_queue"] = self._receiver_cleanup.status()
        window["transport_kbps"] = round(stats.bitrate_kbps, 2)
        window["loss_percent"] = extra.get("packet_loss_percent")
        if host:
            capture = self.service._pipeline.capture
            window["counts"]["payload_bytes"] = max(0, payload_bytes - self._last_payload)
            self._last_payload = payload_bytes
            window.update(
                requested_fps=extra["requested_fps"],
                requested_kbps=extra["requested_kbps"],
                effective_fps=self._effective_fps,
                effective_kbps=extra["effective_kbps"],
                adapted=(
                    self._effective_fps != extra["requested_fps"]
                    or extra["effective_kbps"] != extra["requested_kbps"]
                ),
                last_action=extra.get("adaptation_reason"),
                capture_backend=getattr(capture, "backend", None),
                activity_fps=extra.get("video_load", {}).get("activity_fps"),
                capture_first_ms=getattr(capture, "first_ms", None),
                capture_failures=list(getattr(capture, "failures", ())),
                capture_switch=getattr(capture, "switch_reason", None),
                capture_output=getattr(getattr(capture, "_source", None), "output_name", None),
                capture_luid=getattr(getattr(capture, "_source", None), "adapter_luid", None),
                capture_adapter=getattr(getattr(capture, "_source", None), "adapter_name", None),
                encoder=self.encoder.name,
                encoder_target_bps=self.encoder.target_bitrate,
                frame_route=getattr(self.encoder, "frame_route", "cpu"),
                texture_error=getattr(self.encoder, "texture_error", None),
                encoder_context_bps=self.encoder.applied_bps,
                payload_kbps=round(window["counts"]["payload_bytes"] * 8 / interval / 1000, 2),
            )
        extra["video_window"] = window
        self._last_frames, self._last_bytes, self._last_stats = frames, network_bytes, now
        extra.update(sampled_at=now, codec=self.config.encode.codec, **pipeline_stats.extra)
        if self.adapter and hasattr(self.adapter, "decode_ms") and self.adapter.decode_ms:
            extra["decode_ms"] = sum(self.adapter.decode_ms) / len(self.adapter.decode_ms)
            extra["decode_label"] = "解码"
            pipeline_stats.extra["decode_call_ms"] = self.adapter.decode_ms
            pipeline_stats.extra["pixel_convert_ms"] = self.adapter.convert_ms
        if host and self.control.state == "open":
            self.control.send_command(
                ControlCommand(
                    "host_stats",
                    {
                        "encoder": self.settings.encoder,
                        "rtt_ms": extra.get("rtt_ms"),
                        "video": {
                            k: window[k]
                            for k in (
                                "requested_fps",
                                "requested_kbps",
                                "effective_fps",
                                "effective_kbps",
                                "adapted",
                                "last_action",
                                "fps",
                                "payload_kbps",
                                "transport_kbps",
                                "last_pts",
                            )
                        },
                    },
                )
            )
        self.service.stats_changed.emit(stats)

    async def close(self):
        import asyncio

        self._closing = True
        if hasattr(self, "_receiver_cleanup"):
            self._receiver_cleanup()
        self.service.set_input_focus(False)
        for track in self.tracks:
            track.stop()
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        try:
            await asyncio.wait_for(self.pc.close(), timeout=5)
        finally:
            for track in self.tracks:
                await track.close()
            if hasattr(self, "_encode_ahead"):
                await self._encode_ahead.close()
            if self.adapter:
                self.adapter.close()
            if self.encoder:
                self.encoder.close()
            if self.renderer:
                self.renderer.close()
            if self.service._audio_output:
                self.service._audio_output.close()
                self.service._audio_output = None
