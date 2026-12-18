"""Verify the Gradle release outputs in the Android job, never publish directly."""

import os
import re
import shutil
import subprocess
from pathlib import Path

from scripts.release import (
    PLATFORMS,
    ROOT,
    __version__,
    android_code,
    check_version,
    checksum_lines,
    digest,
    require,
    write_json,
)


def inspect_apk(badging: str, certificates: str, bundle_cert: str, expected: str) -> dict:
    package = re.search(
        r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']+)'", badging, re.M
    )
    require(
        package and package.groups() == ("com.elink.client", str(android_code()), __version__),
        "Wrong Android app or version",
    )
    require(
        "application-debuggable" not in badging and "Android Debug" not in certificates,
        "Debug build",
    )
    abis = re.search(r"^native-code: (.+)", badging, re.M)
    require(abis, "No native Android runtime")
    fingerprints = re.findall(
        r"^Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]{64})$", certificates, re.M
    )
    expected = expected.strip().replace(":", "").lower()
    require(len(fingerprints) == 1 and fingerprints[0].lower() == expected, "Unexpected APK signer")
    bundle = re.search(r"SHA256:\s*([0-9A-Fa-f:]+)", bundle_cert)
    require(bundle and bundle[1].replace(":", "").lower() == expected, "Unexpected AAB signer")
    return dict(
        application_id=package[1],
        version_code=int(package[2]),
        signed=True,
        certificate_sha256=expected,
        abis=re.findall(r"'([^']+)'", abis[1]),
    )


def main() -> None:
    check_version(__version__)
    tools = Path(os.environ["ANDROID_HOME"]) / "build-tools/35.0.0"
    outputs = ROOT / "frontend/android/app/build/outputs"
    apk = outputs / "apk/release/app-release.apk"
    aab = outputs / "bundle/release/app-release.aab"

    def run(*args):
        return subprocess.check_output(args, encoding="utf-8", env=dict(os.environ, LC_ALL="C"))

    require("jar verified." in run("jarsigner", "-verify", aab), "Unsigned Android bundle")
    report = inspect_apk(
        run(tools / "aapt", "dump", "badging", apk),
        run(tools / "apksigner", "verify", "--print-certs", apk),
        run("keytool", "-printcert", "-jarfile", aab),
        os.environ["ELINK_ANDROID_CERT_SHA256"],
    )
    report.update(
        platform="android-universal",
        version=__version__,
        commit=os.environ["GITHUB_SHA"],
        run_id=os.environ["GITHUB_RUN_ID"],
        run_attempt=os.environ["GITHUB_RUN_ATTEMPT"],
    )
    directory = ROOT / "out/artifacts/elink-android-universal"
    directory.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for key, file in (("apk", apk), ("aab", aab)):
        name = f"Elink-{__version__}-{PLATFORMS['android'][key]}"
        shutil.copyfile(file, directory / name)
        hashes[name] = digest(file)
        report[key] = dict(name=name, size=file.stat().st_size, sha256=hashes[name])
    write_json(directory / "verification.json", report)
    (directory / "SHA256SUMS.txt").write_text(
        "\n".join(checksum_lines(hashes)) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main()
