import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises
from frontend.desktop import wire
from typing import TypedDict

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "protocol/fixtures/v1.json").read_text(encoding="utf-8"))


class WireTests(unittest.TestCase):
    def test_unknown_field_does_not_override_standard_fields(self):
        message = dict(CASES["discovery"][0]["message"], pair_tls=True)
        self.assertTrue(wire.valid_discovery(message))
        self.assertFalse(wire.valid_discovery(dict(message, busy="false")))

    def test_discovery(self):
        for case in CASES["discovery"]:
            payload = wire.discovery_bytes(case["message"])
            with self.subTest(case=case):
                if case["result"] == "invalid":
                    with self.assertRaises(ValueError):
                        wire.decode_discovery(payload)
                    continue
                msg = wire.decode_discovery(payload)
                self.assertEqual(msg, case["message"])
                self.assertEqual(msg.get("probe_only", False), case["result"] == "probe")

    def test_mobile_messages(self):
        cases = CASES["mobile"]
        for key in ("request", "watch"):
            self.assertNotIn("pinned", cases[key])
            self.assertIs(cases["legacy_" + key]["pinned"], False)
        self.assertTrue(wire.valid_discovery(cases["announcement"]))
        self.assertFalse(cases["announcement"].get("mobile_owner_v1", False))
        owner = wire.decode_discovery(wire.discovery_bytes(cases["owner_announcement"]))
        self.assertIs(owner["mobile_owner_v1"], True)
        self.assertTrue(wire.valid_discovery(dict(owner, mobile_owner_v1=False)))
        self.assertFalse(wire.valid_discovery(dict(cases["announcement"], mobile_session_v1=1)))
        for message in cases.values():
            if isinstance(message, dict) and message.get("proto") == wire.SESSION_PROTOCOL:
                self.assertEqual(
                    list(wire.session_messages(bytearray(), wire.encode_session(**message))),
                    [message],
                )
        self.assertNotEqual(cases["wrong_session"]["session"], cases["request"]["session"])
        self.assertLess(cases["stale"]["revision"], cases["select"]["revision"])

    def test_stream(self):
        msgs = CASES["session"]
        valid = [m for key, m in msgs.items() if key != "invalid"]
        data = b"".join(json.dumps(m, ensure_ascii=False).encode() + b"\n" for m in valid)
        split = data.index("中".encode()) + 1
        buf = bytearray()
        received = list(wire.session_messages(buf, data[:split]))
        received.extend(wire.session_messages(buf, data[split:]))
        self.assertEqual(received, valid)
        self.assertFalse(buf)
        self.assertNotEqual(msgs["stale"]["session"], msgs["probe"]["session"])
        for raw in (json.dumps(msgs["invalid"]).encode(), b"{}", b"\xff"):
            with self.assertRaises(ValueError):
                list(wire.session_messages(bytearray(), raw + b"\n"))

    def test_limits_are_bytes_per_message(self):
        limits = CASES["limits"]
        raw = wire.discovery_bytes(CASES["discovery"][0]["message"]).ljust(limits["datagram"])
        wire.decode_discovery(raw)
        with self.assertRaises(ValueError):
            wire.decode_discovery(raw + b" ")
        line = (
            json.dumps(CASES["session"]["ack"], ensure_ascii=False).encode().ljust(limits["line"])
        )
        self.assertEqual(len(list(wire.session_messages(bytearray(), (line + b"\n") * 2))), 2)
        for end in (b" ", b" \n"):
            with self.assertRaises(ValueError):
                list(wire.session_messages(bytearray(), line + end))


class _DiscoveryCase(TypedDict):
    result: str
    message: dict[str, object]

class _Limits(TypedDict):
    datagram: int
    line: int

class _Fixtures(TypedDict):
    discovery: list[_DiscoveryCase]
    session: dict[str, dict[str, object]]
    limits: _Limits

if __name__ == "__main__":
    unittest.main()
