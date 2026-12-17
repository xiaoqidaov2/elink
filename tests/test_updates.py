import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frontend.desktop import updates


class UpdateTests(unittest.TestCase):
    def release(self, version="9.0.0", **flags):
        tag = "v" + version
        return dict(
            tag_name=tag,
            assets=[
                dict(
                    name=name,
                    size=100,
                    browser_download_url=f"{updates.RELEASES_URL}/download/{tag}/{name}",
                )
                for name in (f"Elink-{version}-windows-x64.zip", "SHA256SUMS.txt")
            ],
            **flags,
        )

    def test_select_verified_assets_and_preview_policy(self):
        releases = [self.release(), self.release("10.0.0-beta.1", prerelease=True)]
        self.assertEqual(updates.select_release(releases)["version"], "10.0.0-beta.1")
        self.assertEqual(
            updates.select_release(releases, include_preview=False)["version"], "9.0.0"
        )
        releases[0]["assets"][0]["browser_download_url"] = "https://example.com/payload"
        with self.assertRaisesRegex(ValueError, "来源"):
            updates.select_release(releases, include_preview=False)
        self.assertIsNone(updates.select_release([self.release("0.0.1")]))

    def test_extract_rejects_escape_and_accepts_complete_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "update.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("Elink/../escape", "bad")
            with self.assertRaises(ValueError):
                updates.extract_verified(archive, root / "payload", threading.Event())
            self.assertFalse((root / "escape").exists())
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("Elink/Elink.exe", "test")
                bundle.writestr("Elink/_internal/library", "test")
            result = updates.extract_verified(archive, root / "payload", threading.Event())
            self.assertTrue(result.is_file())

    def test_checksum_failure_and_cancel_leave_no_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "Elink"
            target.mkdir()
            (target / "Elink.exe").touch()
            release = updates.select_release([self.release()])
            content = b"invalid zip"
            release["size"] = len(content)
            checksum = "0" * 64 + "  " + release["name"]
            with (
                patch.object(updates, "data_dir", return_value=root / "data"),
                patch.object(updates, "read_small", return_value=checksum.encode()),
                patch.object(updates, "response_for", return_value=io.BytesIO(content)),
            ):
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    updates.prepare_update(release, target, threading.Event(), lambda *_: None)
            self.assertEqual(list(root.glob(".Elink-update-*")), [])
            self.assertEqual(list((root / "data/updates").iterdir()), [])

    def test_update_helper_contains_handoff_and_rollback(self):
        script = (updates.resource_dir() / "apply-update.ps1").read_text(encoding="utf-8")
        for text in (
            "helper-ready",
            "armed",
            "app-ready",
            "Previous application restored",
            "-LiteralPath",
        ):
            self.assertIn(text, script)

    def test_installed_application_selects_verified_installer(self):
        entry = self.release()
        for suffix in ("linux-x64.tar.gz", "linux-amd64.deb"):
            entry["assets"].append(dict(name=f"Elink-9.0.0-{suffix}", size=500))
        with self.assertRaisesRegex(ValueError, "setup.exe"):
            updates.select_release([entry], scope="currentuser")
        content = b"installer"
        name = "Elink-9.0.0-windows-x64-setup.exe"
        entry["assets"].append(
            dict(
                name=name,
                size=len(content),
                browser_download_url=f"{updates.RELEASES_URL}/download/v9.0.0/{name}",
            )
        )
        release = updates.select_release([entry], scope="currentuser")
        self.assertEqual(release["name"], name)
        self.assertTrue(updates.select_release([entry])["name"].endswith(".zip"))
        with tempfile.TemporaryDirectory() as directory:
            # Windows runners can supply TEMP with an 8.3 alias such as RUNNER~1.
            root = Path(directory).resolve()
            (root / "_internal").mkdir()
            (root / "Elink.exe").touch()
            (root / "unins000.exe").touch()
            (root / "unins000.dat").touch()
            with (
                patch.object(updates.sys, "platform", "win32"),
                patch.object(updates.sys, "frozen", True, create=True),
                patch.object(updates.sys, "executable", str(root / "Elink.exe")),
            ):
                self.assertEqual(updates.installation_dir(), root)
            checksum = (
                hashlib.sha256(content).hexdigest()
                + "  "
                + name
                + "\n"
                + "0" * 64
                + "  Elink-9.0.0-linux-amd64.deb\n"
            )
            with (
                patch.object(updates, "data_dir", return_value=root / "data"),
                patch.object(updates, "read_small", return_value=checksum.encode()),
                patch.object(updates, "response_for", return_value=io.BytesIO(content)),
            ):
                stage = updates.prepare_update(release, root, threading.Event(), Mock())
            self.assertEqual((stage / "setup.exe").read_bytes(), content)
            self.assertTrue((root / "unins000.exe").exists())

    def test_confirm_starts_download_without_browser_or_duplicate_tasks(self):
        from frontend.desktop.ui import window

        ui = Mock(_exit_requested=False, _update_stage="check", _update_cancel=threading.Event())
        result = dict(version="9.0.0", scope="currentuser")
        with (
            patch.object(window, "QMessageBox") as box,
            patch.object(window, "QDesktopServices") as desktop,
            patch.object(updates, "installation_dir", return_value=Path("Elink")),
        ):
            prompt = box.return_value
            prompt.clickedButton.return_value = None
            window.MainWindow._update_finished(ui, result, "")
            ui._run_update_task.assert_not_called()
            prompt.clickedButton.return_value = prompt.addButton.return_value
            window.MainWindow._update_finished(ui, result, "")
            ui._update_worker = Mock()
            window.MainWindow._check_updates(ui)
            ui._run_update_task.assert_called_once()
            stage, action = ui._run_update_task.call_args.args
            self.assertEqual(stage, "download")
            with patch.object(updates, "prepare_update") as prepare:
                action()
                self.assertIs(prepare.call_args.args[0], result)
            desktop.openUrl.assert_not_called()
            ui.request_exit.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows update helper")
    def test_installer_handoff_in_isolated_directory(self):
        compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        if not compiler.is_file():
            self.skipTest("Windows C# compiler unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "installer.cs"
            source.write_text(
                r"""
using System; using System.IO; using System.Linq; using System.Threading;
class Stub {
    static int Main(string[] args) {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        if (args.Length > 0) {
            string dest = args.Single(x => x.StartsWith("/DIR=")).Substring(5);
            if (!args.Contains("/currentuser") || !args.Contains("/SILENT")) return 7;
            if (File.Exists(Path.Combine(dir, "fail"))) return 8;
            File.WriteAllText(Path.Combine(dest, "build-info.json"), "{\"elink\":\"9.0.0\"}");
            return 0;
        }
        string ready = Environment.GetEnvironmentVariable("ELINK_UPDATE_READY");
        File.AppendAllText(Path.Combine(dir, "starts"), ready == null ? "old" : "new");
        if (ready != null) File.WriteAllText(ready, "9.0.0");
        Thread.Sleep(800); return 0;
    }
}""",
                encoding="ascii",
            )
            exe = root / "stub.exe"
            subprocess.run(
                [str(compiler), "/nologo", "/target:winexe", f"/out:{exe}", str(source)],
                check=True,
                capture_output=True,
            )
            for fail in (False, True):
                with self.subTest(fail=fail):
                    data = root / str(fail) / "data"
                    target = data.parent / "Elink Test"
                    (target / "_internal").mkdir(parents=True)
                    (target / "build-info.json").write_text(
                        json.dumps({"elink": updates.__version__})
                    )
                    shutil.copy2(exe, target / "Elink.exe")
                    workspace = data / "updates/.Elink-update-test"
                    workspace.mkdir(parents=True)
                    (data / "config").write_text("preserved")
                    shutil.copy2(exe, workspace / "setup.exe")
                    if fail:
                        (workspace / "fail").touch()
                    release = dict(
                        scope="currentuser",
                        version="9.0.0",
                        sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
                    )
                    with subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        stdin=subprocess.PIPE,
                    ) as parent:
                        with (
                            patch.object(updates.os, "getpid", return_value=parent.pid),
                            patch.object(updates, "installation_dir", return_value=target),
                            patch.object(updates, "installation_scope", return_value="currentuser"),
                        ):
                            helper = updates.launch_helper(workspace, target, data, release)
                        (workspace / "armed").touch()
                        parent.stdin.close()
                        self.assertEqual(
                            helper.wait(timeout=20),
                            int(fail),
                            (workspace / "update.log").read_text(encoding="utf-8-sig"),
                        )
                    time.sleep(1.2)
                    self.assertEqual((target / "starts").read_text(), "old" if fail else "new")
                    self.assertEqual((data / "config").read_text(), "preserved")

    @unittest.skipUnless(sys.platform == "win32", "Windows update helper")
    def test_helper_replaces_and_rolls_back_isolated_application(self):
        compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        if not compiler.is_file():
            self.skipTest("Windows C# compiler unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "stub.cs"
            source.write_text(
                "using System; using System.IO; using System.Threading; "
                "class Stub { static void Main() { "
                "string dir = AppDomain.CurrentDomain.BaseDirectory; "
                'string pid = Path.Combine(dir, "pid.txt"); '
                'File.WriteAllText(pid + ".tmp", '
                "System.Diagnostics.Process.GetCurrentProcess().Id.ToString()); "
                'File.Move(pid + ".tmp", pid); '
                'if (File.Exists(Path.Combine(dir, "fail"))) return; '
                'string ready = Environment.GetEnvironmentVariable("ELINK_UPDATE_READY"); '
                'if (!String.IsNullOrEmpty(ready)) File.WriteAllText(ready, "ok"); '
                "Thread.Sleep(60000); } }",
                encoding="ascii",
            )
            executable = root / "stub.exe"
            subprocess.run(
                [str(compiler), "/nologo", "/target:winexe", f"/out:{executable}", str(source)],
                check=True,
                capture_output=True,
            )
            for fail in (False, True):
                with self.subTest(fail=fail):
                    case = root / str(fail)
                    target = case / "Elink"
                    target.mkdir(parents=True)
                    shutil.copy2(executable, target / "Elink.exe")
                    (target / "original").touch()
                    workspace = Path(tempfile.mkdtemp(prefix=".Elink-update-", dir=case))
                    payload = workspace / "payload/Elink"
                    payload.mkdir(parents=True)
                    shutil.copy2(executable, payload / "Elink.exe")
                    if fail:
                        (payload / "fail").touch()
                    # Keep the parent alive until the helper has acquired its process handle.
                    parent = subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        stdin=subprocess.PIPE,
                    )
                    try:
                        with patch.object(updates.os, "getpid", return_value=parent.pid):
                            helper = updates.launch_helper(workspace, target, case / "data")
                        (workspace / "armed").touch()
                        parent.stdin.close()
                        parent.wait(timeout=5)
                        log = workspace / "update.log"
                        expected = "Previous application restored" if fail else "Update successful"
                        # PowerShell may still hold update.log exclusively until the helper exits.
                        self.assertEqual(helper.wait(timeout=15), int(fail))
                        self.assertIn(expected, log.read_text(encoding="utf-8-sig"))
                        deadline = time.monotonic() + 15
                        while not (target / "pid.txt").exists() and time.monotonic() < deadline:
                            time.sleep(0.05)
                        self.assertTrue((target / "pid.txt").exists())
                        self.assertEqual((target / "original").exists(), fail)
                        if not fail:
                            self.assertTrue((workspace / "app-ready").is_file())
                    finally:
                        parent.stdin.close()
                        if parent.poll() is None:
                            parent.terminate()
                            parent.wait(timeout=5)
                        for path in case.rglob("pid.txt"):
                            pid = int(path.read_text())
                            subprocess.run(
                                ["taskkill", "/PID", str(pid), "/F"], capture_output=True
                            )


if __name__ == "__main__":
    unittest.main()
