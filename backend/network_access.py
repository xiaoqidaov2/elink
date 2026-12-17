"""Locally approved, single-host firewall grants. No discovery callbacks here."""

import ipaddress
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path


def address(value):
    ip = ipaddress.IPv4Address(value)
    if (
        str(ip) != value
        or ip.is_multicast
        or ip.is_loopback
        or ip.is_unspecified
        or ip.is_reserved
        or ip.packed[0] == 0
    ):
        raise ValueError("需要单个有效的 IPv4 地址")
    return str(ip)


def _run(args, *, query=False, timeout=18):
    env = os.environ.copy()
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    else:
        env.pop("LD_LIBRARY_PATH", None)
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError("无法访问系统防火墙管理服务") from exc
    if result.returncode == 1 and query and not result.stderr.strip():
        return False
    if result.returncode:
        raise OSError("系统未授权、防火墙策略受管或规则已变化，请在本机核对")
    return True if query else result.stdout.decode("utf-8", "replace").strip()


def _ps(script, *, authorize=False):
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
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


def scope(ip, local, interface, port):
    ip, local = address(ip), address(local)
    if ip == local or type(port) is not int or not 1 <= port <= 65535 or not interface:
        raise ValueError("需要远端单机地址和本机的有效监听端口")
    result = dict(ip=ip, local=local, interface=interface, port=port)
    if sys.platform == "linux" and Path("/usr/bin/firewall-cmd").is_file():
        if not re.fullmatch(r"[\w.:-]{1,64}", interface):
            raise ValueError("无效的网络接口")
        zone = _run(["/usr/bin/firewall-cmd", "--get-zone-of-interface=" + interface])
        if not re.fullmatch("[a-zA-Z0-9_-]+", zone):
            raise ValueError("无法确定当前 firewalld 区域")
        return dict(result, backend="firewalld", zone=zone)
    if sys.platform == "win32":
        if not getattr(sys, "frozen", False):
            raise ValueError("源码模式不为通用 Python 解释器添加规则，请使用打包的 Elink")
        profile = _ps(
            f"$a=Get-NetIPAddress -AddressFamily IPv4 -IPAddress '{local}';"
            "(Get-NetConnectionProfile -InterfaceIndex $a.InterfaceIndex).NetworkCategory.ToString()"
        )
        if profile not in ("Private", "DomainAuthenticated"):
            raise ValueError("Windows 自动配置仅用于已确认的专用或域网络")
        return dict(
            result,
            backend="windows",
            zone="Private" if profile == "Private" else "Domain",
            program=str(Path(sys.executable).resolve()),
        )
    raise ValueError("未检测到受支持的防火墙，请在系统设置中检查网络访问")


def _firewalld(record, action, *, permanent=False, temporary=False):
    ip, local = address(record["ip"]), address(record["local"])
    port, tag, zone = record["port"], record["tag"], record["zone"]
    if (
        type(port) is not int
        or not 1 <= port <= 65535
        or type(tag) is not int
        or not 1000 <= tag < 32000
        or not re.fullmatch("[a-zA-Z0-9_-]+", zone)
    ):
        raise ValueError("无效的防火墙规则")
    rule = (
        f'rule family="ipv4" priority="{tag}" source address="{ip}/32" '
        f'destination address="{local}/32" port port="{port}" protocol="tcp" accept'
    )
    args = ["/usr/bin/firewall-cmd", "--zone=" + zone, f"--{action}-rich-rule=" + rule]
    if permanent:
        args.append("--permanent")
    if temporary:
        args.append("--timeout=150")
    return _run(args, query=action == "query")


def _windows(record, action):
    # No user-provided PowerShell fragments. Recheck the exact rule before removal.
    ip, local = address(record["ip"]), address(record["local"])
    port, tag, zone = record["port"], record["tag"], record["zone"]
    if (
        type(port) is not int
        or not 1 <= port <= 65535
        or type(tag) is not int
        or zone not in ("Private", "Domain")
        or not getattr(sys, "frozen", False)
        or record["program"] != str(Path(sys.executable).resolve())
    ):
        raise ValueError("程序或防火墙配置已变化，请在 Windows 中核对")
    name = f"Elink-Desktop-{tag}-{ip}-{port}"
    exe = record["program"].replace("'", "''")
    alias = record["interface"].replace("'", "''")
    if (
        not alias
        or re.search(r'[\x00-\x1f*?\[\]`"“”‘’‚‛„]', alias + exe)
        or action not in ("add", "remove")
        or not 1000 <= tag < 32000
    ):
        raise ValueError("无效的应用路径、网络接口或规则参数")
    script = (
        f"$n='{name}';$exe='{exe}';$i='{alias}';"
        "$r=Get-NetFirewallRule -PolicyStore PersistentStore | Where-Object Name -eq $n;"
    )
    if action == "add":
        script += (
            "if($r){throw 'exists'};New-NetFirewallRule -Name $n -DisplayName $n -Group 'Elink' "
            f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {port} -Program $exe "
            f"-LocalAddress '{local}' -RemoteAddress '{ip}' -InterfaceAlias $i -Profile {zone} | Out-Null"
        )
    else:
        script += (
            "if(!$r){return};$a=$r|Get-NetFirewallAddressFilter;$p=$r|Get-NetFirewallPortFilter;"
            "if($r.Group -ne 'Elink' -or $r.Direction -ne 'Inbound' -or $r.Action -ne 'Allow' "
            f"-or $r.Profile -ne '{zone}' -or ($a.LocalAddress -join ',') -ne '{local}' "
            f"-or ($a.RemoteAddress -join ',') -ne '{ip}' -or ($p.LocalPort -join ',') -ne '{port}' "
            "-or $p.Protocol -ne 'TCP' -or ($r|Get-NetFirewallApplicationFilter).Program -ne $exe "
            "-or (($r|Get-NetFirewallInterfaceFilter).InterfaceAlias -join ',') -ne $i){throw 'changed'};"
            "$r|Remove-NetFirewallRule"
        )
    _ps(script, authorize=True)


def grant(network, *, prepare=None):
    record = dict(network, tag=1000 + secrets.randbelow(31000))
    if scope(*(record[k] for k in ("ip", "local", "interface", "port"))) != network:
        raise ValueError("网络配置已变化，请重新确认")
    if record["backend"] == "firewalld":
        if _run(
            [
                "/usr/bin/firewall-cmd",
                "--zone=" + record["zone"],
                f"--query-port={record['port']}/tcp",
            ],
            query=True,
        ):
            return None  # Existing administrator rule, never claim it.
        if _firewalld(record, "query") or _firewalld(record, "query", permanent=True):
            raise ValueError("检测到相同的现有规则，请勿重复创建")
        if prepare:
            prepare(record)
        _firewalld(record, "add", temporary=True)
    else:
        if prepare:
            prepare(record)
        _windows(record, "add")
    return record


def retain(record):
    if record["backend"] == "firewalld":
        if not _firewalld(record, "query"):
            raise ValueError("临时规则已失效")
        _firewalld(record, "add", permanent=True)
        _firewalld(record, "remove")
        _firewalld(record, "add")


def remove(record):
    if record["backend"] == "firewalld" and sys.platform == "linux":
        for permanent in (True, False):
            if _firewalld(record, "query", permanent=permanent):
                _firewalld(record, "remove", permanent=permanent)
    elif record["backend"] == "windows" and sys.platform == "win32":
        _windows(record, "remove")
    else:
        raise ValueError("原防火墙不可用")
