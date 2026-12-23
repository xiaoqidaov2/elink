# Copyright (c) 2026 Elink contributors
"""Elink discovery candidates from the operating system's existing network tables."""

from __future__ import annotations

import ctypes
import ipaddress
import os
import pathlib
import socket
import sys
from ctypes import wintypes
from itertools import chain
from typing import TYPE_CHECKING, TypedDict, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from .network_interfaces import NetworkInterface

AF_INET = 2
_HOST_PREFIX = 32
_RESOLVED = 2
_ARP_COLUMNS = 6
_LIMITED_BROADCAST = ipaddress.IPv4Address("255.255.255.255")
_Row = TypeVar("_Row", bound=ctypes.Structure)
_Record = TypeVar("_Record")


class CandidateAddress(TypedDict):
    """Identify an IPv4 target and the interface used to reach it."""

    ip: str
    interface_index: int


class Neighbor(CandidateAddress):
    """Represent a neighbor with its resolution state."""

    state: int


class HostRoute(CandidateAddress):
    """Represent a routing table destination and its prefix length."""

    prefix_length: int


class _SockaddrIn(ctypes.Structure):
    _fields_ = [
        ("family", wintypes.USHORT),
        ("port", wintypes.USHORT),
        ("address", ctypes.c_ubyte * 4),
        ("zero", ctypes.c_ubyte * 8),
    ]


class _SockaddrIn6(ctypes.Structure):
    _fields_ = [
        ("family", wintypes.USHORT),
        ("port", wintypes.USHORT),
        ("flowinfo", wintypes.ULONG),
        ("address", ctypes.c_ubyte * 16),
        ("scope_id", wintypes.ULONG),
    ]


class _SockaddrInet(ctypes.Union):
    _fields_ = [("ipv4", _SockaddrIn), ("ipv6", _SockaddrIn6)]


class _IpAddressPrefix(ctypes.Structure):
    _fields_ = [("prefix", _SockaddrInet), ("prefix_length", ctypes.c_ubyte)]


class _MibIpNetRow2(ctypes.Structure):
    _fields_ = [
        ("address", _SockaddrInet),
        ("interface_index", wintypes.ULONG),
        ("interface_luid", ctypes.c_ulonglong),
        ("physical_address", ctypes.c_ubyte * 32),
        ("physical_address_length", wintypes.ULONG),
        ("state", wintypes.ULONG),
        ("flags", ctypes.c_ubyte),
        ("reachability_time", wintypes.ULONG),
    ]


class _MibIpNetTable2(ctypes.Structure):
    _fields_ = [("count", wintypes.ULONG), ("rows", _MibIpNetRow2 * 1)]


class _MibIpForwardRow2(ctypes.Structure):
    _fields_ = [
        ("interface_luid", ctypes.c_ulonglong),
        ("interface_index", wintypes.ULONG),
        ("destination_prefix", _IpAddressPrefix),
        ("next_hop", _SockaddrInet),
        ("site_prefix_length", ctypes.c_ubyte),
        ("valid_lifetime", wintypes.ULONG),
        ("preferred_lifetime", wintypes.ULONG),
        ("metric", wintypes.ULONG),
        ("protocol", wintypes.ULONG),
        ("loopback", ctypes.c_ubyte),
        ("autoconfigure_address", ctypes.c_ubyte),
        ("publish", ctypes.c_ubyte),
        ("immortal", ctypes.c_ubyte),
        ("age", wintypes.ULONG),
        ("origin", wintypes.ULONG),
    ]


class _MibIpForwardTable2(ctypes.Structure):
    _fields_ = [("count", wintypes.ULONG), ("rows", _MibIpForwardRow2 * 1)]


def _active_interfaces(interfaces: Iterable[NetworkInterface]) -> Iterator[NetworkInterface]:
    return (iface for iface in interfaces if iface["up"] and not iface["loopback"])


def _discovery_scope(interfaces: list[NetworkInterface]) -> tuple[set[int], set[str]]:
    active = {
        iface["index"]
        for iface in _active_interfaces(interfaces)
        if any(_parse_discovery_ipv4(entry["ip"]) is not None for entry in iface["addresses"])
    }
    local = {
        entry["ip"]
        for iface in interfaces
        if iface["index"] in active
        for entry in iface["addresses"]
    }
    return active, local


def candidate_addresses(
    interfaces: list[NetworkInterface],
    neighbors: list[Neighbor],
    routes: list[HostRoute],
) -> list[CandidateAddress]:
    """Filter neighbors and host routes to active local interfaces.

    Returns:
        Unique remote targets sorted by interface index and numeric IPv4 address.

    """
    active, local = _discovery_scope(interfaces)
    candidates: set[tuple[int, ipaddress.IPv4Address]] = set()
    resolved = (row for row in neighbors if row["state"] >= _RESOLVED)
    host_routes = (row for row in routes if row["prefix_length"] == _HOST_PREFIX)
    for row in chain(resolved, host_routes):
        index, ip = row["interface_index"], row["ip"]
        if index in active and ip not in local and (address := _parse_discovery_ipv4(ip)):
            candidates.add((index, address))
    return [{"ip": str(address), "interface_index": index} for index, address in sorted(candidates)]


def _linux_neighbors(interfaces: list[NetworkInterface]) -> list[Neighbor]:
    try:
        with pathlib.Path("/proc/net/arp").open(encoding="ascii", errors="replace") as rows:
            return _arp_neighbors(rows, interfaces)
    except OSError:
        return []


def _resolved_arp_entries(rows: Iterable[str], excluded: set[str]) -> Iterator[tuple[str, str]]:
    for row in rows:
        fields = row.split()
        if len(fields) != _ARP_COLUMNS:
            continue
        ip, _, flags, mac, _, device = fields
        if ip in excluded or mac == "00:00:00:00:00:00" or not _parse_discovery_ipv4(ip):
            continue
        try:
            resolved = int(flags, 0) & 0x02  # ATF_COM: resolved hardware address
        except ValueError:
            continue
        if resolved:
            yield ip, device


def _arp_neighbors(rows: Iterable[str], interfaces: list[NetworkInterface]) -> list[Neighbor]:
    active = {iface["index"] for iface in _active_interfaces(interfaces)}
    excluded = {entry["broadcast"] for iface in interfaces for entry in iface["addresses"]}
    indices: dict[str, int] = {}
    neighbors: list[Neighbor] = []
    for ip, device in _resolved_arp_entries(rows, excluded):
        try:
            if device not in indices:
                indices[device] = socket.if_nametoindex(device)
        except (ValueError, OSError):
            continue
        if indices[device] in active:
            neighbors.append({"ip": ip, "interface_index": indices[device], "state": _RESOLVED})
    return neighbors


def network_candidates(interfaces: list[NetworkInterface]) -> list[CandidateAddress]:
    """Read unicast discovery targets from local network tables.

    Returns:
        Eligible targets, or an empty list if the tables are unavailable.

    """
    if sys.platform == "linux":
        return candidate_addresses(interfaces, _linux_neighbors(interfaces), [])
    if os.name != "nt":
        return []
    try:
        api = ctypes.WinDLL("iphlpapi", use_last_error=True)
        api.FreeMibTable.argtypes = [ctypes.c_void_p]
        api.FreeMibTable.restype = None
        neighbors = _read_table(api, "GetIpNetTable2", _MibIpNetTable2, _MibIpNetRow2, _neighbor)
        routes = _read_table(
            api,
            "GetIpForwardTable2",
            _MibIpForwardTable2,
            _MibIpForwardRow2,
            _host_route,
        )
    except (AttributeError, OSError):
        return []
    return candidate_addresses(interfaces, neighbors, routes)


def _read_table(
    api: ctypes.WinDLL,
    name: str,
    table_type: type[_MibIpNetTable2 | _MibIpForwardTable2],
    row_type: type[_Row],
    convert: Callable[[_Row], _Record],
) -> list[_Record]:
    getter = getattr(api, name)
    getter.argtypes = [wintypes.USHORT, ctypes.POINTER(ctypes.c_void_p)]
    getter.restype = wintypes.ULONG
    table_pointer = ctypes.c_void_p()
    result = getter(AF_INET, ctypes.byref(table_pointer))
    if result:
        raise ctypes.WinError(result)
    if not table_pointer.value:
        return []
    try:
        table = ctypes.cast(table_pointer, ctypes.POINTER(table_type)).contents
        rows = ctypes.cast(table_pointer.value + table_type.rows.offset, ctypes.POINTER(row_type))
        return [convert(rows[index]) for index in range(table.count)]
    finally:
        api.FreeMibTable(table_pointer)


def _address(sockaddr: _SockaddrInet) -> str:
    if sockaddr.ipv4.family != AF_INET:
        return ""
    return socket.inet_ntoa(bytes(sockaddr.ipv4.address))


def _neighbor(row: _MibIpNetRow2) -> Neighbor:
    return {
        "ip": _address(row.address),
        "interface_index": row.interface_index,
        "state": row.state,
    }


def _host_route(row: _MibIpForwardRow2) -> HostRoute:
    return {
        "ip": _address(row.destination_prefix.prefix),
        "interface_index": row.interface_index,
        "prefix_length": row.destination_prefix.prefix_length,
    }


def _parse_discovery_ipv4(value: str) -> ipaddress.IPv4Address | None:
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        return None
    return address if address != _LIMITED_BROADCAST else None
