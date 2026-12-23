import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises
from backend import network_access as net
import re
from ipaddress import IPv4Address


class NetworkAccessTests(unittest.TestCase):
    def setUp(self):
        self.scope = dict(
            ip="192.0.2.5",
            local="192.0.2.6",
            interface="eth0",
            port=49321,
            zone="public",
            backend="firewalld",
        )
        self.run = self.enterContext(patch.object(net, "_run", return_value=False))
        self.run_command = self.run
        self.current = self.enterContext(patch.object(net, "scope", return_value=self.scope))

    def test_no_broad_addresses(self):
        for value in (
            "0.0.0.0",
            "192.0.2.0/24",
            "*",
            "::1",
            "255.255.255.255",
            "127.0.0.1",
            "224.0.0.1",
            "localhost",
            "1.2.3.4 --permanent",
        ):
            with self.assertRaises(ValueError):
                net.address(value)

    def test_temporary_rule_is_scoped_and_expires(self):
        net.grant(self.scope)
        args = self.run.call_args.args[0]
        self.assertIn("--zone=public", args)
        self.assertIn("--timeout=150", args)
        self.assertNotIn("--permanent", args)
        rule = args[2]
        self.assertIn('source address="192.0.2.5/32"', rule)
        self.assertIn('destination address="192.0.2.6/32"', rule)
        self.assertIn('port="49321" protocol="tcp"', rule)

    def test_existing_policy_not_claimed(self):
        self.run.return_value = True
        self.assertIsNone(net.grant(self.scope))
        self.run.assert_called_once()

    def test_changed_zone_stops_before_write(self):
        self.current.return_value = dict(self.scope, zone="another")
        with self.assertRaises(ValueError):
            net.grant(self.scope)
        self.run.assert_not_called()

    def test_journal_write_failure_prevents_rule_creation(self):
        def fail(record):
            self.assertIn("tag", record)
            raise OSError("disk full")

        with self.assertRaisesRegex(OSError, "disk full"):
            net.grant(self.scope, prepare=fail)
        for args in self.run.call_args_list:
            self.assertFalse(any(item.startswith("--add-") for item in args.args[0]))

    def test_permission_denial_does_not_retry_or_escalate(self):
        self.run.side_effect = OSError("denied")
        with self.assertRaises(OSError):
            net.grant(self.scope)
        self.run.assert_called_once()

    def test_changed_or_absent_rule_not_removed(self):
        with patch.object(sys, "platform", "linux"):
            net.remove(dict(self.scope, tag=2001))
        self.assertEqual(self.run.call_count, 2)
        self.assertTrue(
            all("--query-rich-rule=" in args.args[0][2] for args in self.run.call_args_list)
        )

    def test_windows_rule_has_program_interface_profile_and_single_address(self):
        record = dict(
            self.scope,
            tag=1034,
            zone="Private",
            backend="windows",
            program=str(Path(sys.executable).resolve()),
        )
        with patch.object(net, "_ps") as ps, patch.object(sys, "frozen", True, create=True):
            net._windows(record, "add")
            self.assertTrue(ps.call_args.kwargs["authorize"])
            script = ps.call_args.args[0]
            for part in (
                "-Program $exe",
                "-InterfaceAlias $i",
                "-Profile Private",
                "-RemoteAddress '192.0.2.5'",
                "-LocalPort 49321",
                "-Direction Inbound",
                "-Protocol TCP",
            ):
                self.assertIn(part, script)
            net._windows(record, "remove")
            self.assertIn("Get-NetFirewallApplicationFilter", ps.call_args.args[0])
            with self.assertRaises(ValueError):
                net._windows(dict(record, zone="Public"), "add")
            with self.assertRaises(ValueError):
                net._windows(dict(record, interface="*"), "add")

    def test_journal_cannot_change_the_approved_scope(self) -> None:
        def journal(record: dict[str, object]) -> None:
            record["port"] = 443

        grant = net.grant(self.scope, prepare=journal)
        self.assertIsNotNone(grant)
        self.assertIn('port="49321"', self.run_command.call_args.args[0][2])
        self.assertNotIn("tag", self.scope)

    def test_invalid_scope_values_do_not_reach_the_system(self) -> None:
        for field, value in (("port", True), ("port", 0), ("port", 65536), ("interface", None)):
            error = "监听端口" if field == "port" else "interface"
            with self.subTest(field=field, value=value), raises(ValueError, match=error):
                net.grant({**self.scope, field: value})
        self.current.assert_not_called()
        self.run_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
