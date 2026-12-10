"""Isolated CLI tests for batch-loop's checkin.py helper."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "checkin.py"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run checkin.py in isolated Python mode."""
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        text=True,
        capture_output=True,
        check=False,
    )


class CheckinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="batch-checkin-")
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_start_ping_done_and_reset(self) -> None:
        d = str(self.root)
        self.assertEqual(run_cli("start", d, "pr-34", "--ref", "thread-1").returncode, 0)
        res = run_cli("check", d)
        self.assertEqual(res.returncode, 1)
        self.assertIn("running\tpr-34\t", res.stdout)

        self.assertEqual(run_cli("ping", d, "pr-34").returncode, 0)
        self.assertEqual(run_cli("done", d, "pr-34", "merged cleanly\nno issues").returncode, 0)
        res = run_cli("check", d)
        self.assertEqual(res.returncode, 0)
        self.assertIn("reported\tpr-34\t", res.stdout)
        self.assertIn("merged cleanly no issues", res.stdout)

        self.assertEqual(run_cli("start", d, "pr-34", "--ref", "thread-2").returncode, 0)
        self.assertEqual(run_cli("check", d).returncode, 1)

    def test_flags_stale_heartbeat(self) -> None:
        d = str(self.root)
        self.assertEqual(run_cli("start", d, "pr-35").returncode, 0)
        record_file = self.root / "pr-35.json"
        data = json.loads(record_file.read_text(encoding="utf-8"))
        data["updated_at"] = time.time() - 3600
        record_file.write_text(json.dumps(data), encoding="utf-8")

        res = run_cli("check", d, "--stale-min", "10")
        self.assertEqual(res.returncode, 2)
        self.assertIn("stale\tpr-35\t", res.stdout)

    def test_flags_dead_pid(self) -> None:
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", "pass"])
        proc.wait()
        d = str(self.root)
        self.assertEqual(run_cli("start", d, "pr-38", "--pid", str(proc.pid)).returncode, 0)
        res = run_cli("check", d)
        self.assertEqual(res.returncode, 2)
        self.assertIn("dead\tpr-38\t", res.stdout)

    def test_rejects_invalid_item_and_missing_inputs(self) -> None:
        d = str(self.root)
        self.assertNotEqual(run_cli("start", d, "../escape").returncode, 0)
        self.assertNotEqual(run_cli("start", d, "pr-1", "--pid", "0").returncode, 0)
        self.assertNotEqual(run_cli("done", d, "unregistered", "oops").returncode, 0)
        self.assertNotEqual(run_cli("check", d).returncode, 0)
        self.assertNotEqual(run_cli("check", str(self.root / "missing")).returncode, 0)


if __name__ == "__main__":
    unittest.main()
