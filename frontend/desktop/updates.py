"""Verified Windows updates for installed and portable builds."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import __version__
from .paths import data_dir, resource_dir

RELEASES_URL = "https://github.com/yuyuyu501/elink/releases"
API_URL = "https://api.github.com/repos/yuyuyu501/elink/releases?per_page=100"
MAX_DOWNLOAD = 1024**3
MAX_EXPANDED = 3 * MAX_DOWNLOAD


def version_key(value):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-([\w.-]+))?", value)
    if not match:
        raise ValueError("版本号无效")
    return (*map(int, match.group(1, 2, 3)), match[4] is None, match[4] or "")


def allowed_url(url):
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and not parts.username
        and not parts.password
        and parts.port in (None, 443)
        and parts.hostname
        in {
            "api.github.com",
            "github.com",
            "release-assets.githubusercontent.com",
            "objects.githubusercontent.com",
        }
    )


def response_for(url):
    if not allowed_url(url):
        raise ValueError("更新下载来源无效")
    response = urlopen(Request(url, headers={"User-Agent": f"Elink/{__version__}"}), timeout=30)
    if not allowed_url(response.geturl()):
        response.close()
        raise ValueError("更新重定向来源无效")
    return response


def read_small(url, limit):
    with response_for(url) as response:
        value = response.read(limit + 1)
    if len(value) > limit:
        raise ValueError("更新响应过大")
    return value


def select_release(entries, current=__version__, include_preview=True, *, scope="portable"):
    candidates = []
    for entry in entries:
        try:
            tag = entry["tag_name"]
            key = version_key(tag)
            if entry.get("draft") or (
                not include_preview and (entry.get("prerelease") or not key[3])
            ):
                continue
            if key <= version_key(current):
                continue
            candidates.append((key, entry))
        except (KeyError, TypeError, ValueError):
            continue
    if not candidates:
        return None
    entry = max(candidates, key=lambda item: item[0])[1]
    tag = entry["tag_name"]
    version = tag.removeprefix("v")
    suffix = ".zip" if scope == "portable" else "-setup.exe"
    name = f"Elink-{version}-windows-x64{suffix}"
    urls = {}
    for filename in (name, "SHA256SUMS.txt"):
        matches = [a for a in entry.get("assets", []) if a.get("name") == filename]
        url = f"{RELEASES_URL}/download/{tag}/{filename}"
        if len(matches) != 1:
            raise ValueError(f"发现 {version}，缺少唯一的更新文件：{filename}")
        size = matches[0].get("size")
        if (
            matches[0].get("browser_download_url") != url
            or type(size) is not int
            or not 0 < size <= MAX_DOWNLOAD
        ):
            raise ValueError(f"更新文件来源或大小无效：{filename}")
        urls[filename] = url
        if filename == name:
            package_size = size
    return dict(version=version, tag=tag, name=name, urls=urls, size=package_size, scope=scope)


def check_release(include_preview=True):
    target = installation_dir()
    scope = installation_scope(target) if target else "portable"
    return select_release(
        json.loads(read_small(API_URL, 4 * 1024 * 1024)),
        include_preview=include_preview,
        scope=scope,
    )


def installation_dir():
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return None
    target = Path(sys.executable).parent
    if (
        target.resolve() != target
        or target.is_symlink()
        or not (target / "Elink.exe").is_file()
        or not (target / "_internal").is_dir()
        or data_dir().resolve().is_relative_to(target)
    ):
        return None
    return target


def installation_scope(target):
    import winreg

    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{A4735807-684B-4757-9EE5-88AFA2E6E791}_is1"
    scopes = set()
    for hive, scope in (
        (winreg.HKEY_CURRENT_USER, "currentuser"),
        (winreg.HKEY_LOCAL_MACHINE, "allusers"),
    ):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    location = winreg.QueryValueEx(handle, "InstallLocation")[0]
                    if location and Path(location).resolve() == target:
                        scopes.add(scope)
            except FileNotFoundError:
                continue
    uninstallers = list(target.glob("unins*.exe"))
    if not scopes and not uninstallers and not any(target.glob("unins*.dat")):
        return "portable"
    if len(scopes) == 1 and any(p.with_suffix(".dat").is_file() for p in uninstallers):
        return scopes.pop()
    raise ValueError("无法确认原安装范围，已停止自动更新。")


def extract_verified(archive, destination, cancelled):
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        if len(members) > 50000 or sum(item.file_size for item in members) > MAX_EXPANDED:
            raise ValueError("更新解压大小超限")
        seen = set()
        for item in members:
            path = PurePosixPath(item.filename)
            if (
                not path.parts
                or path.parts[0] != "Elink"
                or path.is_absolute()
                or any(p in {".", ".."} or ":" in p or p.rstrip(" .") != p for p in path.parts)
                or "\\" in item.filename
                or "\0" in item.filename
                or stat.S_ISLNK(item.external_attr >> 16)
            ):
                raise ValueError("更新包包含无效路径")
            key = str(path).casefold()
            if key in seen:
                raise ValueError("更新包包含重复路径")
            seen.add(key)
            if cancelled.is_set():
                raise InterruptedError("更新已取消")
            bundle.extract(item, destination)
    executable = destination / "Elink" / "Elink.exe"
    if not executable.is_file() or not (executable.parent / "_internal").is_dir():
        raise ValueError("更新包缺少完整程序")
    return executable


def prepare_update(release, target, cancelled, progress):
    root = data_dir() / "updates"
    root.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="download-", dir=root))
    staging = None
    try:
        if cancelled.is_set():
            raise InterruptedError("更新已取消")
        if target.is_symlink() or not (target / "Elink.exe").is_file():
            raise ValueError("更新目标不是完整程序目录")
        checksums = read_small(release["urls"]["SHA256SUMS.txt"], 65536).decode("ascii")
        matches = [
            line.split()
            for line in checksums.splitlines()
            if len(line.split()) == 2 and line.split()[1].lstrip("*") == release["name"]
        ]
        if len(matches) != 1 or not re.fullmatch("[a-fA-F0-9]{64}", matches[0][0]):
            raise ValueError("缺少更新包 SHA-256")
        archive = workspace / release["name"]
        digest, received = hashlib.sha256(), 0
        with (
            response_for(release["urls"][release["name"]]) as response,
            archive.open("wb") as output,
        ):
            while chunk := response.read(256 * 1024):
                if cancelled.is_set():
                    raise InterruptedError("更新已取消")
                received += len(chunk)
                if received > release["size"] or received > MAX_DOWNLOAD:
                    raise ValueError("更新包大小超限")
                digest.update(chunk)
                output.write(chunk)
                progress(received, release["size"])
        if cancelled.is_set():
            raise InterruptedError("更新已取消")
        progress(0, 0)
        if received != release["size"] or digest.hexdigest().lower() != matches[0][0].lower():
            raise ValueError("更新包大小或 SHA-256 校验失败")
        if release["scope"] != "portable":
            staging = Path(tempfile.mkdtemp(prefix=".Elink-update-", dir=root))
            archive.replace(staging / "setup.exe")
            release["sha256"] = digest.hexdigest()
            return staging
        executable = extract_verified(archive, workspace / "payload", cancelled)
        # The windowed PyInstaller executable has no stdout for --version.
        info = json.loads((executable.parent / "build-info.json").read_text(encoding="utf-8"))
        if info.get("elink") != release["version"]:
            raise ValueError("更新程序版本校验失败")
        if cancelled.is_set():
            raise InterruptedError("更新已取消")
        staging = Path(tempfile.mkdtemp(prefix=".Elink-update-", dir=target.parent))
        shutil.copytree(workspace / "payload", staging / "payload")
        if cancelled.is_set():
            raise InterruptedError("更新已取消")
        return staging
    except BaseException:
        if staging is not None:
            shutil.rmtree(staging)
        raise
    finally:
        shutil.rmtree(workspace)


def native_environment():
    environment = {
        k: v for k, v in os.environ.items() if not k.startswith("_PYI_") and k != "_MEIPASS2"
    }
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return environment


def launch_helper(workspace, target, root, release=None):
    metadata = {}
    if release:
        if installation_dir() != target or installation_scope(target) != release["scope"]:
            raise ValueError("更新期间安装目录或安装范围发生变化。")
        metadata = dict(
            scope=release["scope"],
            version=release["version"],
            previous_version=__version__,
            sha256=release.get("sha256"),
        )
    script = workspace / "apply-update.ps1"
    shutil.copy2(resource_dir() / script.name, script)
    plan = workspace / "plan.json"
    plan.write_text(
        json.dumps(
            dict(
                **metadata,
                target=str(target),
                workspace=str(workspace),
                parent_pid=os.getpid(),
                data_root=str(root.resolve()),
            )
        ),
        encoding="utf-8",
    )
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    process = subprocess.Popen(
        [
            str(executable),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-PlanPath",
            str(plan),
        ],
        cwd=workspace,
        env=native_environment(),
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if (workspace / "helper-ready").exists():
            return process
        if process.poll() is not None:
            break
        time.sleep(0.05)
    log = workspace / "update.log"
    detail = log.read_text(encoding="utf-8-sig", errors="replace")[:400] if log.is_file() else ""
    raise RuntimeError(f"更新助手未就绪，当前应用继续运行。{detail}")
