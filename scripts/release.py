"""Coordinate Elink releases. Only the publish command changes Git refs."""

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from frontend.desktop import __version__

ROOT = Path(__file__).resolve().parents[1]
REPO = "yuyuyu501/elink"
API = f"https://api.github.com/repos/{REPO}"
WEB = f"https://github.com/{REPO}"
PLATFORMS = {
    "windows": {"zip": "windows-x64.zip", "installer": "windows-x64-setup.exe"},
    "linux": {"tar": "linux-x64.tar.gz", "deb": "linux-amd64.deb"},
    "android": {"apk": "android-universal.apk", "aab": "android-universal.aab"},
}


def platforms(version):
    if tuple(map(int, version.split("."))) < (0, 7, 8):
        return {key: items for key, items in PLATFORMS.items() if key != "android"}
    return PLATFORMS


def platform_id(platform):
    return "android-universal" if platform == "android" else platform + "-x64"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    for attempt in range(3):
        try:
            return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()
        except subprocess.CalledProcessError:
            if args[0] not in ("ls-remote", "push") or attempt == 2:
                raise
            time.sleep(2**attempt)


def check_version(version):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    require(
        re.fullmatch(r"\d+\.\d+\.\d+", version) and version == project["version"] == __version__,
        "Product version mismatch",
    )
    android = (ROOT / "frontend/android/app/build.gradle.kts").read_text("utf-8")
    require(
        f'versionName = "{version}"' in android and 'applicationId = "com.elink.client"' in android,
        "Android version mismatch",
    )
    require(android_code() > 2, "Android versionCode must increase")
    notes = ROOT / f"releases/v{version}.md"
    require(
        notes.read_text(encoding="utf-8").splitlines()[0] == f"# Elink {version}",
        "Release notes mismatch",
    )


def android_code():
    gradle = (ROOT / "frontend/android/app/build.gradle.kts").read_text("utf-8")
    return int(re.search(r"versionCode = (\d+)", gradle)[1])


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write_json(path, data):
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def verify_platform(directory, report, platform, version, source):
    require(
        report["platform"] == platform_id(platform)
        and report["version"] == version
        and all(report[k] == v and v for k, v in source.items()),
        f"{platform}: wrong build",
    )
    checks = ["self_test", "deb_test"] if platform == "linux" else ["self_test"]
    if platform == "android":
        require(
            report["signed"] is True
            and report["application_id"] == "com.elink.client"
            and type(report["version_code"]) is int
            and report["version_code"] >= 3
            and re.fullmatch("[0-9a-f]{64}", report["certificate_sha256"])
            and "arm64-v8a" in report["abis"],
            "Invalid Android verification",
        )
        if version == __version__:
            require(report["version_code"] == android_code(), "Unexpected Android version code")
        checks = []
    for key in checks:
        test = report[key]
        require(
            test["ok"] is True
            and test["frozen"] is True
            and test["exit_code"] == 0
            and test["ui_pages"] >= 4
            and test["decoded_frames"] > 0
            and test["backend_import"] == "ok"
            and test["ffmpeg"],
            f"{platform}: failed {key}",
        )
        if platform == "linux":
            roles = ["viewer"] if version in ("0.7.3", "0.7.4") else ["viewer", "controller"]
            require(
                test["roles"] == roles and test["qt_platform"] == "xcb",
                "Expected Xvfb client without hosting",
            )
        else:
            require(
                test["system_ffmpeg_excluded"] and report["bundled_ffmpeg"]["sha256"],
                "External FFmpeg",
            )
    hashes = {}
    for key, suffix in PLATFORMS[platform].items():
        name = f"Elink-{version}-{suffix}"
        item, path = report[key], directory / name
        require(
            item["name"] == name
            and not path.is_symlink()
            and path.stat().st_size == item["size"] > 0
            and digest(path) == item["sha256"],
            f"Asset mismatch: {name}",
        )
        hashes[name] = item["sha256"]
    return hashes


def checksum_lines(hashes):
    return [f"{value}  {name}" for name, value in hashes.items()]


def assemble(version, inputs, output):
    source = {k: os.environ["GITHUB_" + k.upper()] for k in ("run_id", "run_attempt")}
    source["commit"] = os.environ["GITHUB_SHA"]
    reports, hashes = {}, {}
    for platform in platforms(version):
        folder = inputs / f"elink-{platform_id(platform)}"
        report = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
        current = verify_platform(folder, report, platform, version, source)
        require(
            (folder / "SHA256SUMS.txt").read_text("ascii").splitlines() == checksum_lines(current),
            f"{platform}: inconsistent checksums",
        )
        reports[platform] = report
        hashes.update(current)
    output.mkdir(parents=True, exist_ok=False)
    for platform, report in reports.items():
        for key in PLATFORMS[platform]:
            name = report[key]["name"]
            shutil.copyfile(inputs / f"elink-{platform_id(platform)}" / name, output / name)
    (output / "SHA256SUMS.txt").write_text(
        "\n".join(checksum_lines(hashes)) + "\n", encoding="ascii"
    )
    write_json(output / "verification.json", dict(version=version, platforms=reports, **source))


def api(path):
    url = API + path
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                return json.load(response)
        except (OSError, http.client.HTTPException) as exc:
            if shutil.which("curl"):
                fallback = subprocess.run(
                    ["curl", "-fsS", "--max-time", "20", url], capture_output=True
                )
                if not fallback.returncode:
                    return json.loads(fallback.stdout)
            if attempt == 3 or getattr(exc, "code", None) == 404:
                raise
            time.sleep(2**attempt)


def workflow(sha, ref, filename="windows-release.yml", wait=False):
    deadline = time.monotonic() + 3600
    query = f"/actions/workflows/{filename}/runs?head_sha={sha}&event=push&per_page=30"
    while True:
        runs = api(query)["workflow_runs"]
        run = next((r for r in runs if r["head_sha"] == sha and r["head_branch"] == ref), None)
        if run:
            print(run["html_url"], run["conclusion"] or run["status"], flush=True)
            if run["status"] == "completed":
                require(run["conclusion"] == "success", f"Failed workflow: {run['html_url']}")
                return run
        if not wait:
            if not run:
                print(f"No push run yet: {filename} {ref} {sha}")
            return None
        require(time.monotonic() < deadline, "Workflow timed out; resume with the same version")
        time.sleep(45)


def download(asset, folder):
    path = folder / asset["name"]
    size = asset["size"]
    require(
        asset["state"] == "uploaded" and 0 < size <= 2**31 and not path.is_symlink(),
        "Invalid asset",
    )
    for attempt in range(5):
        offset = path.stat().st_size if path.exists() else 0
        if offset >= size:
            if offset == size and "sha256:" + digest(path) == asset["digest"]:
                return
            offset = 0
        request = urllib.request.Request(asset["browser_download_url"])
        if offset:
            request.add_header("Range", f"bytes={offset}-")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                if response.status == 206:
                    require(
                        response.headers.get("Content-Range")
                        == f"bytes {offset}-{size - 1}/{size}",
                        "Unexpected download range",
                    )
                else:
                    require(response.status == 200, "Unexpected download response")
                    offset = 0
                with path.open("ab" if offset else "wb") as target:
                    while data := response.read(256 * 1024):
                        require(target.tell() + len(data) <= size, "Oversized asset")
                        target.write(data)
            if path.stat().st_size == size and "sha256:" + digest(path) == asset["digest"]:
                print("Verified:", path.name, flush=True)
                return
        except (OSError, http.client.HTTPException):
            if attempt == 4:
                raise
        time.sleep(2**attempt)
    raise ValueError(f"Incomplete or corrupt download: {path.name}")


def archive(version, run):
    tag = "v" + version
    release = api("/releases/tags/" + tag)
    require(
        release["tag_name"] == tag
        and release["published_at"]
        and not release["draft"]
        and not release["prerelease"],
        "Release not public",
    )
    assets = {a["name"]: a for a in release["assets"]}
    expected = {f"Elink-{version}-{s}" for p in platforms(version).values() for s in p.values()}
    expected.update(("SHA256SUMS.txt", "verification.json"))
    require(
        assets.keys() == expected and len(release["assets"]) == len(expected),
        "Release asset set mismatch",
    )
    for name, asset in assets.items():
        require(
            asset["browser_download_url"] == f"{WEB}/releases/download/{tag}/{name}", "Wrong origin"
        )
    final = ROOT / "dist" / version
    work = ROOT / "out/downloads" / f"{tag}-{run['id']}-{run['run_attempt']}"
    folder = final if final.exists() else work
    require(not folder.is_symlink(), "Unexpected link")
    if folder == work:
        work.mkdir(parents=True, exist_ok=True)
        require(all(p.name in expected for p in work.iterdir()), "Unexpected download files")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda a: download(a, work), assets.values()))
    hashes = {name: digest(folder / name) for name in sorted(assets)}
    require(
        all(
            "sha256:" + h == assets[n]["digest"]
            and (folder / n).stat().st_size == assets[n]["size"]
            for n, h in hashes.items()
        ),
        "Archive mismatch; not replacing local files",
    )
    record = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
    source = dict(
        commit=run["head_sha"], run_id=str(run["id"]), run_attempt=str(run["run_attempt"])
    )
    require(
        record["version"] == version and all(record[k] == v for k, v in source.items()), "Wrong run"
    )
    checked = {}
    for platform in platforms(version):
        checked.update(
            verify_platform(folder, record["platforms"][platform], platform, version, source)
        )
    require(
        (folder / "SHA256SUMS.txt").read_text("ascii").splitlines() == checksum_lines(checked),
        "Bad manifest",
    )
    summary = dict(
        record,
        tag=tag,
        workflow_url=run["html_url"],
        release_url=release["html_url"],
        hashes=hashes,
        github_asset_digests_verified=True,
        package_dir=str(final),
        assets={name: str(final / name) for name in sorted(expected)},
    )
    if folder == work:
        final.parent.mkdir(exist_ok=True)
        work.rename(final)
    write_json(final / "package-summary.json", summary)
    latest = final.parent / "package-summary.json"
    if not latest.exists() or tuple(
        map(int, json.loads(latest.read_text("utf-8-sig"))["version"].split("."))
    ) <= tuple(map(int, version.split("."))):
        write_json(latest, summary)
    print(release["html_url"], final)


def publish(version, message):
    tag = "v" + version
    require(
        git("branch", "--show-current") == "main"
        and git("remote", "get-url", "--push", "origin")
        in (WEB, WEB + ".git", f"git@github.com:{REPO}.git"),
        "Check branch and origin",
    )
    staged = git("diff", "--cached", "--name-only")
    require(
        not git(
            "diff",
            "--name-only",
            "--",
            "scripts",
            "tests",
            "backend",
            "frontend",
            "packaging",
            "pyproject.toml",
            "main.py",
            ".github",
            "releases",
            "protocol",
            "assets",
            "licenses",
        ),
        "Unstaged source changes",
    )
    if staged:
        require(
            message
            and not git("tag", "-l", tag)
            and not git("ls-remote", "origin", f"refs/tags/{tag}"),
            "Supply --message for staged changes; version must be unused",
        )
        git("diff", "--cached", "--check")
        subprocess.run([sys.executable, "-m", "scripts.check"], cwd=ROOT, check=True)
        git("commit", "-m", message)
    sha = git("rev-parse", "HEAD")
    git("ls-files", "--error-unmatch", f"releases/{tag}.md")
    existing = git("ls-remote", "origin", f"refs/tags/{tag}")
    if existing:
        require(existing.split()[0] == sha, "Remote tag points elsewhere")
        return sha
    git("push", "origin", "HEAD:refs/heads/main")
    workflow(sha, "main", wait=True)
    workflow(sha, "main", "test.yml", wait=True)
    require(git("ls-remote", "origin", "refs/heads/main").split()[0] == sha, "Remote main changed")
    if git("tag", "-l", tag):
        require(git("rev-parse", tag) == sha, "Local tag points elsewhere")
    else:
        git("tag", tag, sha)
    git("push", "origin", f"refs/tags/{tag}")
    return sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "assemble", "publish", "status", "archive"])
    parser.add_argument("--version", default=__version__)
    parser.add_argument("--message")
    parser.add_argument("--platform", nargs="+", choices=list(PLATFORMS), default=list(PLATFORMS))
    args = parser.parse_args()
    version = args.version
    require(
        set(args.platform) == set(PLATFORMS), "This release requires Windows, Linux and Android"
    )
    require(re.fullmatch(r"\d+\.\d+\.\d+", version), "Invalid version")
    if args.action not in ("status", "archive"):
        check_version(version)
        if os.getenv("GITHUB_REF_TYPE") == "tag":
            require(os.environ["GITHUB_REF_NAME"] == "v" + version, "Tag mismatch")
    if args.action == "check":
        return
    if args.action == "assemble":
        assemble(version, ROOT / "out/artifacts", ROOT / "dist" / version)
        return
    tag = "v" + version
    if args.action == "publish":
        sha = publish(version, args.message)
    else:
        ref = git("ls-remote", "origin", f"refs/tags/{tag}")
        if not ref and args.action == "status":
            workflow(git("rev-parse", "HEAD"), "main")
            return
        require(ref, "Remote tag missing")
        sha = ref.split()[0]
    run = workflow(sha, tag, wait=args.action != "status")
    if args.action != "status":
        archive(version, run)


if __name__ == "__main__":
    main()
