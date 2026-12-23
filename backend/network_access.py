# Copyright (c) 2026 Elink contributors
"""Locally approved, single-host firewall grants. No discovery callbacks here."""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Literal, overload

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    _Record = Mapping[str, object]

_MAX_PORT = 65535
_MIN_PRIORITY = 1000
_PRIORITY_LIMIT = 32000
_FIREWALL_CMD = "/usr/bin/firewall-cmd"
_ZONE = re.compile(r"[a-zA-Z0-9_-]+")


def _text(record: _Record, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        reason = f"无效的防火墙字段: {key}"
        raise ValueError(reason)
    return value


def _port(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_PORT:
        reason = "需要有效的监听端口"
        raise ValueError(reason)
    return value


def _priority(record: _Record) -> int:
    tag = record.get("tag")
    if type(tag) is not int or not _MIN_PRIORITY <= tag < _PRIORITY_LIMIT:
        reason = "无效的防火墙规则编号"
        raise ValueError(reason)
    return tag


def address(value: str) -> str:
    """Require the canonical address of one remote IPv4 host.

    Returns:
        The validated host address.

    Raises:
        ValueError: The input is not a single usable host.

    """
    ip = ipaddress.IPv4Address(value)
    # The whole 0/8 range, including the unspecified address, is not a remote host.
    if str(ip) != value or ip.is_multicast or ip.is_loopback or ip.is_reserved or ip.packed[0] == 0:
        reason = "需要单个有效的 IPv4 地址"
        raise ValueError(reason)
    return value


@overload
def _run(args: list[str], *, query: Literal[False] = False, timeout: int = 18) -> str: ...


@overload
def _run(args: list[str], *, query: Literal[True], timeout: int = 18) -> bool: ...


def _run(args: list[str], *, query: bool = False, timeout: int = 18) -> str | bool:
    env = os.environ.copy()
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    else:
        env.pop("LD_LIBRARY_PATH", None)
    try:
        result = subprocess.run(
            args,
            check=False,  # A query returning 1 without stderr means the rule is absent.
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = "无法访问系统防火墙管理服务"
        raise OSError(reason) from exc
    if result.returncode == 1 and query and not result.stderr.strip():
        return False
    if result.returncode:
        reason = "系统未授权、防火墙策略受管或规则已变化，请在本机核对"
        raise OSError(reason)
    return True if query else result.stdout.decode("utf-8", "replace").strip()


def _ps(script: str, *, authorize: bool = False) -> str:
    powershell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    if authorize:
        # Only this fixed NetSecurity operation asks for UAC, never the desktop process.
        arguments = "-NoProfile -NonInteractive -Command $ErrorActionPreference='Stop';" + script
        script = (
            "$argsForRule='" + arguments.replace("'", "''") + "';"
            "$job=Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') "
            "-ArgumentList $argsForRule -Verb RunAs -WindowStyle Hidden -PassThru -Wait;"
            "exit $job.ExitCode"
        )
    return _run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$ErrorActionPreference='Stop';" + script,
        ],
        timeout=90 if authorize else 8,
    )


def _interface_zone(interface: str) -> str:
    if not re.fullmatch(r"[\w.:-]{1,64}", interface):
        reason = "无效的网络接口"
        raise ValueError(reason)
    zone = _run([_FIREWALL_CMD, "--get-zone-of-interface=" + interface])
    if not _ZONE.fullmatch(zone):
        reason = "无法确定当前 firewalld 区域"
        raise ValueError(reason)
    return zone


def scope(ip: str, local: str, interface: str, port: int) -> dict[str, object]:
    """Resolve the current policy without writing any firewall rule.

    Returns:
        The exact host, interface, port and platform policy for local approval.

    Raises:
        ValueError: The platform cannot provide a narrowly scoped policy.

    """
    if address(ip) == address(local) or not interface:
        reason = "需要远端单机地址和本机的有效监听端口"
        raise ValueError(reason)
    result: dict[str, object] = {
        "ip": ip,
        "local": local,
        "interface": interface,
        "port": _port(port),
    }
    if sys.platform == "linux" and Path(_FIREWALL_CMD).is_file():
        result.update(backend="firewalld", zone=_interface_zone(interface))
        return result
    if sys.platform == "win32":
        if not getattr(sys, "frozen", False):
            reason = "源码模式不为通用 Python 解释器添加规则，请使用打包的 Elink"
            raise ValueError(reason)
        profile = _ps(
            f"$a=Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{local}';"
            "(Get-NetConnectionProfile -InterfaceIndex $a.InterfaceIndex)"
            ".NetworkCategory.ToString()",
        )
        if profile not in {"Private", "DomainAuthenticated"}:
            reason = "Windows 自动配置仅用于已确认的专用或域网络"
            raise ValueError(reason)
        result.update(
            backend="windows",
            zone="Private" if profile == "Private" else "Domain",
            program=str(Path(sys.executable).resolve()),
        )
        return result
    reason = "未检测到受支持的防火墙，请在系统设置中检查网络访问"
    raise ValueError(reason)


def _firewalld(
    record: _Record,
    action: Literal["query", "add", "remove"],
    *,
    permanent: bool = False,
    temporary: bool = False,
) -> bool:
    ip, local = address(_text(record, "ip")), address(_text(record, "local"))
    port, tag, zone = _port(record.get("port")), _priority(record), _text(record, "zone")
    if not _ZONE.fullmatch(zone):
        reason = "无效的防火墙规则"
        raise ValueError(reason)
    rule = (
        f'rule family="ipv4" priority="{tag}" source address="{ip}/32" '
        f'destination address="{local}/32" port port="{port}" protocol="tcp" accept'
    )
    args = [_FIREWALL_CMD, "--zone=" + zone, f"--{action}-rich-rule=" + rule]
    if permanent:
        args.append("--permanent")
    if temporary:
        args.append("--timeout=150")
    if action == "query":
        return _run(args, query=True)
    _run(args)
    return True


def _windows(record: _Record, action: Literal["add", "remove"]) -> None:
    # Only operate on the installed application and an exact matching rule.
    ip, local = address(_text(record, "ip")), address(_text(record, "local"))
    port, tag, zone = _port(record.get("port")), _priority(record), _text(record, "zone")
    program = _text(record, "program")
    if (
        zone not in {"Private", "Domain"}
        or not getattr(sys, "frozen", False)
        or program != str(Path(sys.executable).resolve())
    ):
        reason = "程序或防火墙配置已变化，请在 Windows 中核对"
        raise ValueError(reason)
    name = f"Elink-Desktop-{tag}-{ip}-{port}"
    exe = program.replace("'", "''")
    alias = _text(record, "interface").replace("'", "''")
    if re.search(r'[\x00-\x1f*?\[\]`"\u201c\u201d\u2018-\u201b\u201e]', alias + exe):
        reason = "无效的应用路径或网络接口"
        raise ValueError(reason)
    script = (
        f"$n='{name}';$exe='{exe}';$i='{alias}';"
        "$r=Get-NetFirewallRule -PolicyStore PersistentStore | Where-Object Name -eq $n;"
    )
    if action == "add":
        script += (
            "if($r){throw 'exists'};New-NetFirewallRule -Name $n -DisplayName $n -Group 'Elink' "
            f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {port} -Program $exe "
            f"-LocalAddress '{local}' -RemoteAddress '{ip}' "
            f"-InterfaceAlias $i -Profile {zone} | Out-Null"
        )
    else:
        script += (
            "if(!$r){return};$a=$r|Get-NetFirewallAddressFilter;$p=$r|Get-NetFirewallPortFilter;"
            "if($r.Group -ne 'Elink' -or $r.Direction -ne 'Inbound' -or $r.Action -ne 'Allow' "
            f"-or $r.Profile -ne '{zone}' "
            f"-or ($a.LocalAddress -join ',') -ne '{local}' "
            f"-or ($a.RemoteAddress -join ',') -ne '{ip}' "
            f"-or ($p.LocalPort -join ',') -ne '{port}' "
            "-or $p.Protocol -ne 'TCP' -or ($r|Get-NetFirewallApplicationFilter).Program -ne $exe "
            "-or (($r|Get-NetFirewallInterfaceFilter).InterfaceAlias -join ',') -ne $i)"
            "{throw 'changed'};"
            "$r|Remove-NetFirewallRule"
        )
    _ps(script, authorize=True)


def grant(
    network: _Record,
    *,
    prepare: Callable[[dict[str, object]], None] | None = None,
) -> dict[str, object] | None:
    """Reconfirm a locally approved scope and journal it before modifying policy.

    Returns:
        The rule we own, or None if an administrator already opened the port.

    Raises:
        ValueError: The scope changed or would collide with another rule.

    """
    record = scope(
        _text(network, "ip"),
        _text(network, "local"),
        _text(network, "interface"),
        _port(network.get("port")),
    )
    if record != network:
        reason = "网络配置已变化，请重新确认"
        raise ValueError(reason)
    record = {**record, "tag": _MIN_PRIORITY + secrets.randbelow(_PRIORITY_LIMIT - _MIN_PRIORITY)}
    linux = record["backend"] == "firewalld"
    if linux:
        if _run(
            [
                _FIREWALL_CMD,
                "--zone=" + _text(record, "zone"),
                f"--query-port={record['port']}/tcp",
            ],
            query=True,
        ):
            return None  # Existing administrator rule, never claim it.
        if _firewalld(record, "query") or _firewalld(record, "query", permanent=True):
            reason = "检测到相同的现有规则，请勿重复创建"
            raise ValueError(reason)
    if prepare is not None:
        prepare(record.copy())
    if linux:
        _firewalld(record, "add", temporary=True)
    else:
        _windows(record, "add")
    return record


def retain(record: _Record) -> None:
    """Persist a live temporary rule after approval.

    Raises:
        ValueError: The rule has already expired.

    """
    if record.get("backend") == "firewalld":
        if not _firewalld(record, "query"):
            reason = "临时规则已失效"
            raise ValueError(reason)
        _firewalld(record, "add", permanent=True)
        _firewalld(record, "remove")
        _firewalld(record, "add")


def remove(record: _Record) -> None:
    """Remove only a recorded grant on its original platform.

    Raises:
        ValueError: The recorded backend is unavailable.

    """
    if record.get("backend") == "firewalld" and sys.platform == "linux":
        for permanent in (True, False):
            if _firewalld(record, "query", permanent=permanent):
                _firewalld(record, "remove", permanent=permanent)
    elif record.get("backend") == "windows" and sys.platform == "win32":
        _windows(record, "remove")
    else:
        reason = "原防火墙不可用"
        raise ValueError(reason)
