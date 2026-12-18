import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "dist/1.2.3"
        self.enterContext(
            patch.dict(os.environ, GITHUB_SHA="abc", GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1")
        )
        self.enterContext(patch.object(release, "ROOT", self.root))
        test = dict(
            ok=True,
            frozen=True,
            exit_code=0,
            backend_import="ok",
            ui_pages=4,
            decoded_frames=12,
            ffmpeg="test",
            qt_platform="xcb",
            roles=["viewer", "controller"],
            system_ffmpeg_excluded=True,
        )
        for system, items in release.PLATFORMS.items():
            directory = self.root / f"elink-{release.platform_id(system)}"
            directory.mkdir()
            report = dict(
                platform=release.platform_id(system),
                version="1.2.3",
                commit="abc",
                run_id="42",
                run_attempt="1",
                self_test=test,
                deb_test=test,
                bundled_ffmpeg={"sha256": "abc"},
            )
            if system == "android":
                report.update(
                    application_id="com.elink.client",
                    signed=True,
                    version_code=3,
                    abis=["arm64-v8a"],
                    certificate_sha256="a" * 64,
                )
            lines = []
            for key, suffix in items.items():
                path = directory / f"Elink-1.2.3-{suffix}"
                path.write_bytes(key.encode())
                sha = release.digest(path)
                report[key] = dict(name=path.name, size=len(key), sha256=sha)
                lines.append(f"{sha}  {path.name}")
            (directory / "SHA256SUMS.txt").write_text("\n".join(lines), encoding="ascii")
            release.write_json(directory / "verification.json", report)

    def assemble(self):
        release.assemble("1.2.3", self.root, self.output)

    def test_block_missing_or_corrupt_asset(self):
        path = next(self.root.glob("*/*.deb"))
        path.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.assemble()
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.assemble()
        self.assertFalse(self.output.exists())

    def test_reject_mixed_runs_or_failed_self_test(self):
        path = self.root / "elink-linux-x64/verification.json"
        report = json.loads(path.read_text())
        for field in ["run_attempt", "commit", "run_id", "platform", "version"]:
            release.write_json(path, dict(report, **{field: "other"}))
            with self.assertRaises(ValueError):
                self.assemble()
        report["deb_test"]["ok"] = False
        release.write_json(path, report)
        with self.assertRaises(ValueError):
            self.assemble()
        self.assertFalse(self.output.exists())

    def test_archive_rechecks_existing_files_without_overwriting(self):
        self.assemble()
        assets = [
            dict(
                name=p.name,
                size=p.stat().st_size,
                digest="sha256:" + release.digest(p),
                browser_download_url=f"{release.WEB}/releases/download/v1.2.3/{p.name}",
            )
            for p in self.output.iterdir()
        ]
        self.assertEqual(len(assets), 8)
        run = dict(head_sha="abc", id=42, run_attempt=1, html_url="run")
        entry = dict(
            tag_name="v1.2.3",
            published_at="now",
            draft=False,
            prerelease=False,
            assets=assets,
            html_url="release",
        )
        with (
            patch.object(release, "api", return_value=entry),
            patch.object(release, "download") as fetch,
        ):
            release.archive("1.2.3", run)
            release.archive("1.2.3", run)
            fetch.assert_not_called()
            latest = self.output.parent / "package-summary.json"
            before = latest.read_bytes()
            next(self.output.glob("*.zip")).write_bytes(b"bad")
            with self.assertRaises(ValueError):
                release.archive("1.2.3", run)
            self.assertEqual(latest.read_bytes(), before)

    def test_partial_download_and_server_ignoring_range(self):
        asset = dict(
            name="test",
            size=6,
            state="uploaded",
            browser_download_url="https://github.com/test",
            digest="sha256:" + hashlib.sha256(b"abcdef").hexdigest(),
        )
        path = self.root / "test"
        for status in (206, 200):
            path.write_bytes(b"abc")
            reply = io.BytesIO(b"def" if status == 206 else b"abcdef")
            reply.status = status
            reply.headers = {"Content-Range": "bytes 3-5/6"}
            with patch.object(release.urllib.request, "urlopen", return_value=reply) as fetch:
                release.download(asset, self.root)
                self.assertEqual(fetch.call_args.args[0].get_header("Range"), "bytes=3-")
            self.assertEqual(path.read_bytes(), b"abcdef")

    def test_failed_workflow_stops_release(self):
        run = dict(
            head_sha="abc",
            head_branch="main",
            html_url="test",
            status="completed",
            conclusion="failure",
        )
        with patch.object(release, "api", return_value={"workflow_runs": [run]}):
            with self.assertRaisesRegex(ValueError, "Failed workflow"):
                release.workflow("abc", "main", wait=True)


if __name__ == "__main__":
    unittest.main()
