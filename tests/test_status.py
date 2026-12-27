"""Offline tests for the read-only status table and systemd unit."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from bot import score, status
from bot.const import RF_FIRST

ROOT = Path(__file__).resolve().parent.parent
NOW = "2026-12-27T12:00:00Z"


def make_window(ret, *, fills=10, accepted=10, tagged=10, out=0, pre=0):
    return {
        "splits": [
            {"day": "2026-12-27", "return": str(ret), "rf": str(RF_FIRST)}
        ],
        "gates": {
            "window_fills": fills,
            "orders_accepted": accepted,
            "tagged_orders": tagged,
            "out_of_class_fills": out,
            "pre_window_fills": pre,
        },
        "summary": {"end_equity": "100000", "mppm_gamma10": "99.0"},
    }


class StubVenues:
    payloads = {}

    def __init__(self, handle, key):
        self.handle = handle
        self.payload = self.payloads[handle]

    def account(self):
        return self.payload["account"]

    def window(self):
        return self.payload["window"]


class StatusTests(unittest.TestCase):
    def setUp(self):
        StubVenues.payloads = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.keys = self.dir / "keys.env"
        lines = ["MAKEFUN_ACCOUNT_ID=user_test"]
        for slot in ("S1", "S2", "S3", "S4", "S5"):
            handle = f"agent-{slot.lower()}"
            lines.extend([
                f"{slot}_HANDLE={handle}",
                f"{slot}_AGENT_ID=agt_{slot.lower()}",
                f"{slot}_KEY=not-a-real-key-{slot.lower()}",
            ])
            StubVenues.payloads[handle] = {
                "account": {"equity": "100000"},
                "window": make_window(0.01),
            }
        self.keys.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(self.keys, 0o600)
        self.commits = self.dir / "commits.env"

    def set_window(self, slot, window):
        handle = f"agent-{slot.lower()}"
        StubVenues.payloads[handle]["window"] = window

    def write_commits(self, entries):
        text = "".join(f"{name}={value}\n" for name, value in entries.items())
        self.commits.write_text(text, encoding="utf-8")

    def run_status(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = status.main(
                keys_path=self.keys,
                commits_path=self.commits,
                venue_cls=StubVenues,
                out=out,
            )
        return code, out.getvalue(), err.getvalue()

    def test_eligible_best_uses_projected_score_and_full_sha(self):
        full = "a" * 40
        self.write_commits({
            "S1_COMMIT": "1" * 40,
            "S1_COMMIT8": "1" * 8,
            "S2_COMMIT8": "2" * 8,
            "S3_COMMIT": full,
            "S3_COMMIT8": full[:8],
        })
        self.set_window("S1", make_window(0.01))
        self.set_window("S2", make_window(0.5, accepted=0, tagged=0))
        self.set_window("S3", make_window(0.03, tagged=9))
        self.set_window("S4", make_window(0.04, out=1))
        self.set_window("S5", make_window(0.02, fills=9))
        code, out, err = self.run_status()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[-1], f"BEST S3 {full}")
        s2 = lines[1]
        self.assertIn("tagged_share=0.00", s2)
        self.assertIn("ELIGIBLE=NO", s2)
        expected = f"{score.score([0.03], [RF_FIRST]):.4f}"
        self.assertIn(f"projected_score={expected}", lines[2])
        self.assertIn("ELIGIBLE=YES", lines[2])
        self.assertIn("out_of_class_fills=1", lines[3])
        self.assertIn("window_fills=9", lines[4])

    def test_best_none_is_uppercase_when_nothing_is_eligible(self):
        self.write_commits({"S1_COMMIT": "b" * 40, "S1_COMMIT8": "b" * 8})
        for slot in ("S1", "S2", "S3", "S4", "S5"):
            self.set_window(slot, make_window(0.02, tagged=7))
        code, out, err = self.run_status()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.strip().splitlines()[-1], "BEST NONE")

    def test_keys_file_mode_must_be_600(self):
        os.chmod(self.keys, 0o644)
        code, out, err = self.run_status()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("600", err)
        self.assertNotIn("not-a-real-key", err)


class ServiceFileTests(unittest.TestCase):
    def test_unit_uses_explicit_placeholders(self):
        text = (ROOT / "deploy" / "quiet-fleet.service").read_text(
            encoding="utf-8"
        )
        for expected in (
            "Description=quiet fleet paper trading bot",
            "After=network-online.target",
            "Wants=network-online.target",
            "StartLimitIntervalSec=0",
            "User=<VPS_USER>",
            "WorkingDirectory=/home/<VPS_USER>/quiet-fleet",
            "Environment=STATE_DIR=/home/<VPS_USER>/quiet-fleet-state",
            "Environment=PYTHONUNBUFFERED=1",
            "ExecStart=/usr/bin/python3.13 -m bot.fleet",
            "Restart=always",
            "RestartSec=10",
            "TimeoutStopSec=90",
            "MemoryMax=512M",
            "CPUQuota=50%",
            "TasksMax=32",
            "WantedBy=multi-user.target",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("YOUR_VPS_USER", text)


if __name__ == "__main__":
    unittest.main()
