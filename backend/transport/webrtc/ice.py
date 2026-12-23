# Copyright (c) 2026 Elink contributors
"""Adapt ICE gathering and connectivity checks to WebRTC SDP.

**只做适配，不重复实现候选逻辑**（候选收集/配对/检查都在 ``nat/ice.py``）。
这里负责两件 WebRTC 特有的事：

1. 把本地候选写进 SDP 的 ``m=`` 段（``a=candidate:``），把对端候选从 SDP 读出来；
2. 在 ICE 完成/失败时把结果映射成传输层状态。

注意 ufrag/pwd 属于 SDP 会话级参数，必须两端一致；BUNDLE 场景下所有媒体段
共用一组凭据（这里取第一个有值的段）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from operator import attrgetter
from typing import TYPE_CHECKING

from backend.logging.logger import get_logger
from backend.nat.candidate import Candidate, CandidateSet, CandidateType, NatError
from backend.nat.ice import IceAgent, IceConfig, IceError, IceState

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from aioice.ice import CandidatePair as RuntimePair
    from aiortc import RTCIceTransport, RTCPeerConnection

    from backend.nat.candidate import CandidatePair
    from backend.nat.ice import TurnServer
    from backend.signaling.sdp import SdpMedia, SdpSession

logger = get_logger(__name__)


@dataclass
class IceTransport:
    """Bridge the ICE agent and SDP media descriptions."""

    agent: IceAgent = field(default_factory=IceAgent)

    @property
    def state(self) -> str:
        """The agent's current state, including failed renegotiations."""
        return self.agent.state

    # ---- SDP <-> 候选 ----
    def attach_local_candidates(self, session: SdpSession) -> None:
        """Replace each media section's candidates with the gathered local paths."""
        candidates = self.agent.local.sorted()
        for media in session.media:
            media.remove_attribute("candidate")
            for candidate in candidates:
                media.add_candidate(candidate)

    @staticmethod
    def set_remote_from_sdp(session: SdpSession) -> list[Candidate]:
        """Collect remote candidates from session and media attributes.

        Returns:
            Deduplicated remote candidates in descending priority order.

        """
        candidates: list[Candidate] = []
        for value in session.attributes:
            if value.startswith("candidate:"):
                try:
                    candidates.append(Candidate.from_sdp(value[len("candidate:") :]))
                except NatError:
                    logger.debug("忽略无法解析的会话级候选")

        for media in session.media:
            candidates.extend(media.candidates)

        # 去重（同一候选可能既在会话级又在媒体级出现）
        resolved = CandidateSet(candidates).sorted()
        logger.debug("解析到对端候选 %d 个", len(resolved))
        return resolved

    # ---- 启停 ----
    def gather(self, stun_servers: list[tuple[str, int]] | None = None) -> None:
        """Refresh local paths, honoring an explicitly empty STUN list."""
        if stun_servers is not None:
            self.agent.config.stun_servers = stun_servers
        self.agent.gather()

    def start_checks(self, remote: SdpSession) -> Candidate | None:
        """Replace stale candidates before checking even an empty remote description.

        Returns:
            The selected remote candidate, or None if no pair succeeded.

        """
        self.agent.set_remote_candidates(self.set_remote_from_sdp(remote))
        try:
            pair = self.agent.check()
        except IceError as exc:
            logger.warning("ICE 无法开始: %s", exc)
            return None
        return pair.remote if pair else None

    def stop(self) -> None:
        """Release the selected path and any pending allocations."""
        self.agent.close()

    @property
    def chosen_pair(self) -> CandidatePair | None:
        """The nominated pair while connected, otherwise None."""
        return self.agent.nominated

    @property
    def ready(self) -> bool:
        """Whether the agent has a nominated path."""
        return self.state == IceState.CONNECTED

    def describe(self) -> str:
        """Describe the transport's ICE session.

        Returns:
            The agent's state, candidate counts and selected path.

        """
        return self.agent.describe()


def build_ice_config(
    stun_servers: list[tuple[str, int]] | None = None,
    turns: list[TurnServer] | None = None,
    check_timeout_s: float = 0.5,
) -> IceConfig:
    """Build the candidate configuration from the negotiated server lists.

    Returns:
        An ICE configuration with the supplied servers and check timeout.

    """
    return IceConfig(
        stun_servers=stun_servers or [],
        turns=turns or [],
        check_timeout_s=check_timeout_s,
    )


def host_candidate_media(media: SdpMedia, candidate: Candidate) -> None:
    """Append a host candidate for peers supporting a single media section."""
    if candidate.type is not CandidateType.HOST:
        logger.debug("非 host 候选写入媒体段: %s", candidate)
    media.add_candidate(candidate)


# aiortc exposes the nominated pairs only through aioice's private mapping.
_nominated: Callable[[RTCIceTransport], Mapping[int, RuntimePair]] = attrgetter(
    "_connection._nominated",
)


def describe_runtime_ice(pc: RTCPeerConnection) -> list[dict[str, object]]:
    """Read nominated routes from each distinct aiortc ICE transport.

    Returns:
        Route snapshots, or an empty list when no selected paths are available.

    """
    routes: list[dict[str, object]] = []
    seen: set[int] = set()
    try:
        transceivers = pc.getTransceivers()
    except (AttributeError, RuntimeError):
        return routes
    for transceiver in transceivers:
        try:
            transport = transceiver.sender.transport.transport
            if id(transport) in seen:
                continue
            seen.add(id(transport))
            routes.extend(
                {
                    "state": getattr(transport, "state", "unknown"),
                    "local": [pair.local_candidate.host, pair.local_candidate.port],
                    "remote": [pair.remote_candidate.host, pair.remote_candidate.port],
                    "protocol": pair.local_candidate.transport,
                }
                for pair in _nominated(transport).values()
            )
        except (AttributeError, RuntimeError):
            # Gathering, failed checks, and a closed transport can lack an ICE
            # connection or nominated pairs; these are diagnostic-only paths.
            continue
    return routes
