import ctypes
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises
from frontend.desktop import privileges
import os


class PrivilegeTests(unittest.TestCase):
    def test_restart_preserves_root_and_explicit_ui_route(self):
        execute = Mock(return_value=42)
        with patch.object(ctypes, "WinDLL", return_value=SimpleNamespace(ShellExecuteW=execute)):
            privileges.restart_elevated(Path("out/test-data"))
        args = execute.call_args.args
        self.assertEqual(args[1], "runas")
        self.assertIn("--ui --elevated-restart", args[3])
        self.assertIn(str(Path("out/test-data").resolve()), args[3])

    def test_cancel_keeps_current_instance(self):
        execute = Mock(return_value=5)
        with patch.object(ctypes, "WinDLL", return_value=SimpleNamespace(ShellExecuteW=execute)):
            with self.assertRaises(OSError):
                privileges.restart_elevated(Path("out/test-data"))

    def test_handoff_waits_and_closes_process_handle(self):
        api = SimpleNamespace(
            OpenProcess=Mock(return_value=17),
            WaitForSingleObject=Mock(return_value=0),
            CloseHandle=Mock(),
        )
        with patch.object(ctypes, "WinDLL", return_value=api):
            privileges.wait_for_previous(123)
        api.WaitForSingleObject.assert_called_once_with(17, 30000)
        api.CloseHandle.assert_called_once_with(17)

    def setUp(self) -> None:
        # Isolate all Win32 entry points, including on hosts without ctypes.WinDLL.
        self.api = Mock(
            spec=["ShellExecuteW", "OpenProcess", "WaitForSingleObject", "CloseHandle"],
        )
        self.enterContext(patch.object(ctypes, "WinDLL", return_value=self.api, create=True))

    def test_timeout_closes_process_handle_before_reporting_failure(self) -> None:
        self.api.OpenProcess.return_value = 17
        self.api.WaitForSingleObject.return_value = 258  # WAIT_TIMEOUT
        with raises(TimeoutError, match="尚未退出"):
            privileges.wait_for_previous(123, timeout_ms=50)
        self.api.WaitForSingleObject.assert_called_once_with(17, 50)
        self.api.CloseHandle.assert_called_once_with(17)

    def test_no_process_handle_distinguishes_exited_from_access_denied(self) -> None:
        self.api.OpenProcess.return_value = None
        denied = PermissionError("access denied")
        with (
            patch.object(ctypes, "get_last_error", side_effect=[87, 5], create=True),
            patch.object(ctypes, "WinError", return_value=denied, create=True) as win_error,
        ):
            privileges.wait_for_previous(123)
            win_error.assert_not_called()
            with raises(PermissionError) as error:
                privileges.wait_for_previous(123)
            self.assertIs(error.value, denied)
            win_error.assert_called_once_with(5)
        self.api.WaitForSingleObject.assert_not_called()
        self.api.CloseHandle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
