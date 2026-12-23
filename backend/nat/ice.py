# Copyright (c) 2026 Elink contributors
"""Collect ICE candidates, pair them and check connectivity.

这是 WebRTC 与自有协议**共用**的候选管理；``transport/webrtc/ice.py`` 只是
把这套逻辑接到 WebRTC 的 SDP 上，不重复实现候选逻辑。

流程：

1. **收集**：host（本机网卡）+ srflx（STUN）+ relay（TURN）；
2. **配对**：组合本地与远端候选，按 RFC 8445 优先级排序；
3. **检查**：对每对发 STUN Binding 请求，最先成功的一对变为 nominated；
4. **完成**：有 nominated 对即 ``connected``；全部失败即 ``failed``。

检查是串行 + 有超时的：串行足够应付 4~8 个候选，并且避免一次性打爆 NAT。
"""

from __future__ import annotations

import heapq
import socket
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from operator import attrgetter
from typing import NotRequired, TypedDict

from backend.errors.network import NetworkError
from backend.logging.logger import get_logger
from backend.nat.candidate import (
    Candidate,
    CandidatePair,
    CandidateSet,
    CandidateType,
    Transport,
)
from backend.nat.stun import (
    CLASS_SUCCESS,
    StunClient,
    StunError,
    build_binding_request,
    resolve_endpoint,
    responses,
    validate_limits,
)
from backend.nat.turn import TurnClient, TurnError

logger = get_logger(__name__)


class IceError(NetworkError):
    """No compatible candidate pair could be checked."""


class IceState:
    """Lifecycle states shared with the SDP transport."""

    __slots__ = ()
    NEW = "new"
    GATHERING = "gathering"
    CHECKING = "checking"
    CONNECTED = "connected"
    FAILED = "failed"
    CLOSED = "closed"


class TurnServer(TypedDict):
    """Relay endpoint with optional account details."""

    server: tuple[str, int]
    username: NotRequired[str]
    password: NotRequired[str]


@dataclass
class IceConfig:
    """Server lists and the limits for serial connectivity checks."""

    stun_servers: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    turns: list[TurnServer] = field(default_factory=list[TurnServer], repr=False)
    check_timeout_s: float = 0.5
    max_pairs: int = 32

    def __post_init__(self) -> None:
        """Validate the serial check budget before gathering candidates.

        Raises:
            ValueError: No candidate could be checked within this budget.

        """
        validate_limits(self.check_timeout_s, 1)
        if type(self.max_pairs) is not int or self.max_pairs < 1:
            reason = "ICE 候选对上限必须为正整数"
            raise ValueError(reason)


class IceAgent:
    """Collect, rank and check compatible candidates."""

    def __init__(self, config: IceConfig | None = None) -> None:
        """Start with no selected path or pending checks."""
        self.config = config or IceConfig()
        self.local = CandidateSet()
        self.remote = CandidateSet()
        self.pairs: list[CandidatePair] = []
        self.state: str = IceState.NEW
        self.nominated: CandidatePair | None = None
        self._turn_clients: dict[tuple[str, int], TurnClient] = {}
        self._sockets: dict[tuple[str, int], socket.socket] = {}
        self._resources = ExitStack()

    # ---- 收集 ----
    def gather_host_candidates(self, ports: list[int] | None = None) -> list[Candidate]:
        """Bind host sockets on non-loopback IPv4 interfaces.

        Returns:
            Host candidates for the sockets successfully bound.

        """
        self.state = IceState.GATHERING
        candidates: list[Candidate] = []
        for index, address in enumerate(_local_addresses()):
            port = ports[index] if ports and index < len(ports) else 0
            with ExitStack() as pending:
                sock = pending.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                try:
                    sock.bind((address, port))
                except OSError as exc:
                    logger.debug("本地 ICE 地址绑定失败: %s", exc)
                    continue
                candidate = Candidate(address, sock.getsockname()[1], foundation=f"host{index}")
                self._retain_socket(candidate, sock, pending)
                candidates.append(candidate)
        return candidates

    def _retain_socket(
        self,
        candidate: Candidate,
        sock: socket.socket,
        pending: ExitStack,
    ) -> None:
        # A reflexive mapping belongs to the socket used to discover it, not its external port.
        self._resources.enter_context(pending.pop_all())
        self._sockets[candidate.endpoint] = sock
        self.local.add(candidate)

    def gather_server_reflexive(self) -> list[Candidate]:
        """Keep the socket that created each server-reflexive mapping.

        Returns:
            Newly gathered mappings in STUN server order.

        """
        candidates: list[Candidate] = []
        client = StunClient()
        for index, server in enumerate(self.config.stun_servers):
            with ExitStack() as pending:
                try:
                    endpoint = resolve_endpoint(server)
                    family = socket.AF_INET6 if ":" in endpoint[0] else socket.AF_INET
                    sock = pending.enter_context(socket.socket(family, socket.SOCK_DGRAM))
                    mapped = client.binding(endpoint, sock)
                except (StunError, OSError) as exc:
                    logger.debug("STUN 探测失败: %s", exc)
                    continue
                if mapped in self._sockets or mapped in self._turn_clients:
                    continue
                candidate = Candidate(*mapped, type=CandidateType.SRFLX, foundation=f"srflx{index}")
                self._retain_socket(candidate, sock, pending)
                candidates.append(candidate)
        return candidates

    def gather_relay(self) -> list[Candidate]:
        """Open TURN allocations and keep their sockets for nominated-path checks.

        Returns:
            Relay candidates for the new allocations retained by this agent.

        """
        candidates: list[Candidate] = []
        for index, turn in enumerate(self.config.turns):
            client = TurnClient(
                turn["server"],
                turn.get("username", ""),
                turn.get("password", ""),
            )
            try:
                relayed = client.open()
            except (TurnError, StunError, OSError) as exc:
                logger.debug("TURN 分配失败: %s", exc)
                continue
            with ExitStack() as pending:
                pending.callback(client.close)
                if relayed in self._sockets or relayed in self._turn_clients:
                    continue
                candidate = Candidate(
                    address=relayed[0],
                    port=relayed[1],
                    type=CandidateType.RELAY,
                    foundation=f"relay{index}",
                )
                self.local.add(candidate)
                self._turn_clients[candidate.endpoint] = client
                self._resources.enter_context(pending.pop_all())
                candidates.append(candidate)
        return candidates

    def gather(self) -> CandidateSet:
        """Replace previous paths with host, mapped and relay candidates.

        Returns:
            The agent's local candidate set, possibly empty.

        """
        self.close()
        with ExitStack() as rollback:
            rollback.callback(self.close)
            self.gather_host_candidates()
            self.gather_server_reflexive()
            self.gather_relay()
            self.state = IceState.CHECKING
            rollback.pop_all()
        return self.local

    # ---- 配对与检查 ----
    def set_remote_candidates(self, candidates: list[Candidate]) -> list[CandidatePair]:
        """Replace the remote description and discard the previous nomination.

        Returns:
            Compatible UDP pairs ranked and limited by the configured check budget.

        """
        self._clear_nomination()
        self.remote = CandidateSet(candidates)
        self.state = IceState.CHECKING
        remote_candidates = self.remote.sorted()
        pairs = (
            CandidatePair(local=local, remote=remote)
            for local in self.local
            for remote in remote_candidates
            if local.transport is remote.transport is Transport.UDP
            and local.component == remote.component
            and (":" in local.address) == (":" in remote.address)
        )
        self.pairs = heapq.nlargest(self.config.max_pairs, pairs, key=attrgetter("priority"))
        return self.pairs

    def _clear_nomination(self) -> None:
        if self.nominated is not None:
            self.nominated.nominated = False
            self.nominated = None

    def check(self) -> CandidatePair | None:
        """Select the first responsive pair in priority order.

        Returns:
            The nominated pair, or None if every check failed.

        Raises:
            IceError: No compatible pairs are available.

        """
        self._clear_nomination()
        if not self.pairs:
            self.state = IceState.FAILED
            reason = "没有可检查的候选对（远端候选为空？）"
            raise IceError(reason)

        for pair in self.pairs:
            pair.state = "in-progress"
            pair.rtt_ms = None
            began = time.perf_counter()
            if self._check_pair(pair):
                pair.state = "succeeded"
                pair.nominated = True
                pair.rtt_ms = (time.perf_counter() - began) * 1000
                self.nominated = pair
                self.state = IceState.CONNECTED
                logger.info("ICE 连通: %s (RTT %.1fms)", pair.describe(), pair.rtt_ms)
                return pair
            pair.state = "failed"

        self.state = IceState.FAILED
        logger.warning("ICE 全部候选对检查失败（%d 个）", len(self.pairs))
        return None

    def _check_pair(self, pair: CandidatePair) -> bool:
        timeout = self.config.check_timeout_s
        try:
            if pair.local.is_relay:
                turn = self._turn_clients.get(pair.local.endpoint)
                return turn is not None and turn.check_binding(pair.remote.endpoint, timeout)
            return self._check_direct(pair, timeout)
        except (StunError, TurnError, OSError) as exc:
            logger.debug("候选对检查失败 %s: %s", pair.describe(), exc)
            return False

    def _check_direct(self, pair: CandidatePair, timeout_s: float) -> bool:
        sock = self._sockets.get(pair.local.endpoint)
        if sock is None:
            return False
        replies = responses(
            sock,
            pair.remote.endpoint,
            build_binding_request(),
            timeout_s=timeout_s,
            retries=1,
        )
        reply = next(replies, None)
        return reply is not None and reply.message_class == CLASS_SUCCESS

    def close(self) -> None:
        """Forget all candidates and release retained UDP sockets and TURN allocations."""
        self._turn_clients.clear()
        self._sockets.clear()
        self._clear_nomination()
        self.state = IceState.CLOSED
        self.pairs.clear()
        self.remote = CandidateSet()
        self.local = CandidateSet()
        self._resources.close()

    def describe(self) -> str:
        """Summarize the current ICE session.

        Returns:
            The state, candidate counts, pair count and selected path.

        """
        nominated = self.nominated.describe() if self.nominated else "无"
        return (
            f"ICE[{self.state}] 本地={len(self.local)} 远端={len(self.remote)} "
            f"候选对={len(self.pairs)} 选中={nominated}"
        )


def _local_addresses() -> list[str]:
    """Enumerate the host's IPv4 interfaces.

    Returns:
        Sorted, distinct local addresses excluding loopback.

    """
    addresses: set[str] = set()
    try:
        hostname = socket.gethostname()
        addresses.update(
            str(info[4][0]) for info in socket.getaddrinfo(hostname, None, socket.AF_INET)
        )
    except OSError as exc:
        logger.debug("本机地址解析失败: %s", exc)

    # UDP connect selects the outbound interface without sending any bytes.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 80))
            addresses.add(probe.getsockname()[0])
    except OSError as exc:
        logger.debug("未找到默认网络接口: %s", exc)

    return sorted(address for address in addresses if not address.startswith("127."))


__all__ = ["IceAgent", "IceConfig", "IceError", "IceState", "Transport", "TurnServer"]
