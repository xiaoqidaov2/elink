# Copyright (c) 2026 Elink contributors
"""Represent ICE candidates and rank compatible pairs using RFC 8445.

候选的四要素：类型（host/srflx/prflx/relay）、传输（UDP/TCP）、
基地址（base）与优先级。优先级算法按 RFC 8445：

    priority = (2^24) * type_preference + (2^8) * local_preference + (256 - component)

类型优先级决定「先试直连，再试打洞，最后才走中继」——中继最贵也最慢，
必须排在最后。这一条顺序错了，通话会一直走 TURN，带宽费用会莫名其妙升高。
"""

from __future__ import annotations

import enum
import ipaddress
from dataclasses import dataclass, replace
from operator import attrgetter
from typing import TYPE_CHECKING, Self

from backend.errors.base import ElinkError, ErrorCode

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_MAX_PORT = 65535
_MAX_COMPONENT = 256
_MAX_PREFERENCE = 65535
_MAX_PRIORITY = (1 << 31) - 1
_MIN_FIELDS = 8


class NatError(ElinkError):
    """The peer description contains an invalid ICE candidate."""

    code = ErrorCode.NETWORK


class CandidateType(enum.StrEnum):
    """Origin of a transport address."""

    HOST = "host"
    SRFLX = "srflx"
    PRFLX = "prflx"
    RELAY = "relay"

    @property
    def preference(self) -> int:
        """The type preference recommended by RFC 8445."""
        return _TYPE_PREFERENCES[self]


_TYPE_PREFERENCES = {
    CandidateType.HOST: 126,
    CandidateType.PRFLX: 110,
    CandidateType.SRFLX: 100,
    CandidateType.RELAY: 0,
}


class Transport(enum.StrEnum):
    """Transport advertised by a remote or local candidate."""

    UDP = "udp"
    TCP = "tcp"


_Identity = tuple[str, int, Transport, int]


def _address(value: str) -> str:
    if type(value) is not str or "%" in value:
        reason = "ICE 需要不带作用域的 IP 地址"
        raise NatError(reason)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError as exc:
        reason = f"非法地址: {value!r}"
        raise NatError(reason) from exc


def _bounded(value: int, low: int, high: int, name: str) -> None:
    if type(value) is not int or not low <= value <= high:
        reason = f"非法{name}: {value!r}"
        raise NatError(reason)


@dataclass(frozen=True, slots=True)
class Candidate:
    """One canonical IP transport address for an ICE component."""

    address: str
    port: int
    type: CandidateType = CandidateType.HOST
    transport: Transport = Transport.UDP
    foundation: str = "1"
    component: int = 1
    local_preference: int = 65535
    base: str | None = None
    related_address: str | None = None
    related_port: int = 0
    wire_priority: int | None = None

    def __post_init__(self) -> None:
        """Check the wire ranges before sorting or opening any sockets.

        Raises:
            NatError: Transport, foundation or related endpoint is invalid.

        """
        _bounded(self.port, 1, _MAX_PORT, "端口")
        _bounded(self.component, 1, _MAX_COMPONENT, "组件号")
        _bounded(self.local_preference, 0, _MAX_PREFERENCE, "本地优先级")
        if self.wire_priority is not None:
            _bounded(self.wire_priority, 1, _MAX_PRIORITY, "候选优先级")
        if type(self.type) is not CandidateType or type(self.transport) is not Transport:
            reason = "候选类型或传输协议无效"
            raise NatError(reason)
        if type(self.foundation) is not str or self.foundation.split() != [self.foundation]:
            reason = f"非法 foundation: {self.foundation!r}"
            raise NatError(reason)
        object.__setattr__(self, "address", _address(self.address))
        if self.related_address is None:
            _bounded(self.related_port, 0, 0, "关联端口")
        else:
            _bounded(self.related_port, 1, _MAX_PORT, "关联端口")
            object.__setattr__(self, "related_address", _address(self.related_address))
        if self.base is not None:
            object.__setattr__(self, "base", _address(self.base))

    @property
    def identity(self) -> _Identity:
        """A key distinguishing transports and components at the same endpoint."""
        return self.address, self.port, self.transport, self.component

    @property
    def priority(self) -> int:
        """The peer's advertised priority or the locally calculated preference."""
        if self.wire_priority is not None:
            return self.wire_priority
        return (
            (1 << 24) * self.type.preference
            + (1 << 8) * self.local_preference
            + (_MAX_COMPONENT - self.component)
        )

    @property
    def endpoint(self) -> tuple[str, int]:
        """The numeric socket destination."""
        return (self.address, self.port)

    @property
    def is_relay(self) -> bool:
        """Whether this path requires a live TURN allocation."""
        return self.type is CandidateType.RELAY

    def to_sdp(self) -> str:
        """Serialize this candidate for an SDP attribute.

        Returns:
            The attribute value without the candidate prefix.

        """
        parts = [
            self.foundation,
            str(self.component),
            self.transport.value,
            str(self.priority),
            self.address,
            str(self.port),
            "typ",
            self.type.value,
        ]
        if self.related_address:
            parts += ["raddr", self.related_address, "rport", str(self.related_port)]
        if self.base and self.base != self.address:
            parts += ["base", self.base]
        return " ".join(parts)

    @classmethod
    def from_sdp(cls, value: str) -> Self:
        """Parse the mandatory fields and paired extensions from an SDP attribute.

        Returns:
            A candidate retaining the peer's priority.

        Raises:
            NatError: A field is invalid or the endpoint is incomplete.

        """
        tokens = value.split()
        if len(tokens) < _MIN_FIELDS or tokens[6] != "typ" or len(tokens) % 2:
            reason = "候选行字段不完整"
            raise NatError(reason)
        foundation, component, transport, priority, address, port, _, kind = tokens[:_MIN_FIELDS]
        extras = dict(zip(tokens[8::2], tokens[9::2], strict=True))
        if ("raddr" in extras) != ("rport" in extras):
            reason = "候选关联地址和端口必须同时存在"
            raise NatError(reason)
        try:
            return cls(
                address=address,
                port=int(port),
                type=CandidateType(kind),
                transport=Transport(transport.lower()),
                foundation=foundation,
                component=int(component),
                related_address=extras.get("raddr"),
                related_port=int(extras.get("rport", 0)),
                base=extras.get("base"),
                wire_priority=int(priority),
            )
        except (TypeError, ValueError) as exc:
            reason = "非法候选行"
            raise NatError(reason) from exc

    def with_local_preference(self, value: int) -> Self:
        """Recompute priority after clamping a local preference to its 16-bit range.

        Returns:
            A local copy independent of any previously advertised priority.

        Raises:
            NatError: An integer preference is required.

        """
        if type(value) is not int:
            reason = f"非法本地优先级: {value!r}"
            raise NatError(reason)
        return replace(
            self,
            local_preference=max(0, min(_MAX_PREFERENCE, value)),
            wire_priority=None,
        )


@dataclass
class CandidatePair:
    """A local and remote candidate with the status of their connectivity check."""

    local: Candidate
    remote: Candidate
    state: str = "frozen"  # frozen / waiting / in-progress / succeeded / failed
    nominated: bool = False
    rtt_ms: float | None = None

    @property
    def priority(self) -> int:
        """Pair rank with the controlling side as the tie breaker."""
        local_priority = self.local.priority
        remote_priority = self.remote.priority
        lowest = min(local_priority, remote_priority)
        highest = max(local_priority, remote_priority)
        return (lowest << 32) + (highest << 1) + int(local_priority > remote_priority)

    @property
    def key(self) -> tuple[tuple[str, int], tuple[str, int]]:
        """The local and remote numeric endpoints."""
        return (self.local.endpoint, self.remote.endpoint)

    def describe(self) -> str:
        """Summarize a connectivity check without connection credentials.

        Returns:
            The candidate types, endpoints and check state.

        """
        return (
            f"{self.local.type.value}/{self.remote.type.value} "
            f"{self.local.address}:{self.local.port} -> "
            f"{self.remote.address}:{self.remote.port} [{self.state}]"
        )


class CandidateSet:
    """Index candidates by transport and component, retaining the best duplicate."""

    def __init__(self, candidates: Iterable[Candidate] = ()) -> None:
        """Deduplicate a description in a single pass."""
        self._by_identity: dict[_Identity, Candidate] = {}
        for candidate in candidates:
            self.add(candidate)

    def add(self, candidate: Candidate) -> None:
        """Retain the highest priority for this component and transport address."""
        key = candidate.identity
        previous = self._by_identity.get(key)
        if previous is None or previous.priority < candidate.priority:
            self._by_identity[key] = candidate

    def by_type(self, candidate_type: CandidateType) -> list[Candidate]:
        """Filter candidates by gathering method.

        Returns:
            A snapshot of the matching candidates in insertion order.

        """
        return [item for item in self._by_identity.values() if item.type is candidate_type]

    def sorted(self) -> list[Candidate]:
        """Rank the candidates for connectivity checks.

        Returns:
            Candidates in descending priority order, preserving order on ties.

        """
        return sorted(self._by_identity.values(), key=attrgetter("priority"), reverse=True)

    def __len__(self) -> int:
        """Count distinct candidates.

        Returns:
            The number of unique transport addresses across components.

        """
        return len(self._by_identity)

    def __iter__(self) -> Iterator[Candidate]:
        """Iterate over a snapshot of the candidate set.

        Returns:
            An iterator in descending priority order.

        """
        return iter(self.sorted())
