# Copyright (c) 2026 Elink contributors
"""Local interface inventory used by device discovery."""

import ipaddress
from typing import TypedDict

from PySide6.QtNetwork import QNetworkAddressEntry, QNetworkInterface

POINT_TO_POINT_PREFIX = 31


class InterfaceAddress(TypedDict):
    """Describe an address, prefix length and optional broadcast address."""

    ip: str
    prefix: int
    broadcast: str


class NetworkInterface(TypedDict):
    """Describe one local adapter, including inactive and virtual interfaces."""

    index: int
    name: str
    up: bool
    loopback: bool
    can_broadcast: bool
    addresses: list[InterfaceAddress]


def _address(entry: QNetworkAddressEntry) -> InterfaceAddress:
    ip = entry.ip().toString()
    prefix = entry.prefixLength()
    broadcast = entry.broadcast().toString()
    if not broadcast and ":" not in ip and ip and 0 < prefix < POINT_TO_POINT_PREFIX:
        broadcast = str(ipaddress.IPv4Interface(f"{ip}/{prefix}").network.broadcast_address)
    return {"ip": ip, "prefix": prefix, "broadcast": broadcast}


def network_interfaces() -> list[NetworkInterface]:
    """Read the local adapter inventory from Qt.

    Returns:
        All interfaces and their addresses, including those currently down.

    """
    flags = QNetworkInterface.InterfaceFlag
    return [
        {
            "index": interface.index(),
            "name": interface.humanReadableName(),
            "up": bool(interface.flags() & flags.IsUp and interface.flags() & flags.IsRunning),
            "loopback": bool(interface.flags() & flags.IsLoopBack),
            "can_broadcast": bool(interface.flags() & flags.CanBroadcast),
            "addresses": [_address(entry) for entry in interface.addressEntries()],
        }
        for interface in QNetworkInterface.allInterfaces()
    ]
