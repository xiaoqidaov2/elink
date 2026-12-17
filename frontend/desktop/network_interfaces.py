"""Local interface inventory used by device discovery."""

import ipaddress

from PySide6.QtNetwork import QNetworkInterface


def _address(entry) -> dict:
    ip = entry.ip().toString()
    prefix = entry.prefixLength()
    broadcast = entry.broadcast().toString()
    if not broadcast and ":" not in ip and ip and 0 < prefix < 31:
        broadcast = str(ipaddress.IPv4Interface(f"{ip}/{prefix}").network.broadcast_address)
    return {"ip": ip, "prefix": prefix, "broadcast": broadcast}


def network_interfaces() -> list[dict]:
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
