"""The /tmp pressure trigger: threshold, debounce, failure handling and dispatcher wiring."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parents[2]
sys.path.insert(0, str(ROOT / "hooks"))
import native
import tmp_guard


class Recorder:
    def __init__(self, error: Exception | None = None):
        self.calls: list[list[str]] = []
        self.error = error

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(argv, 0)


class TmpGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tmp-guard-")
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)

    def at(self, percent: float):
        return patch.object(tmp_guard, "used_percent", return_value=percent)

    def test_below_threshold_starts_nothing(self):
        start = Recorder()
        with self.at(tmp_guard.THRESHOLD_PERCENT - 0.1):
            self.assertFalse(tmp_guard.check(self.state, now=1000.0, start=start))
        self.assertEqual(start.calls, [])

    def test_above_threshold_starts_the_unit_once_per_debounce_window(self):
        start = Recorder()
        with self.at(tmp_guard.THRESHOLD_PERCENT):
            self.assertTrue(tmp_guard.check(self.state, now=1000.0, start=start))
            self.assertFalse(tmp_guard.check(self.state, now=1000.0 + tmp_guard.DEBOUNCE_SECONDS - 1, start=start))
            self.assertTrue(tmp_guard.check(self.state, now=1000.0 + tmp_guard.DEBOUNCE_SECONDS + 1, start=start))
        self.assertEqual(start.calls, [["systemctl", "--user", "start", "--no-block", tmp_guard.UNIT]] * 2)

    def test_failures_never_raise(self):
        with self.at(99.0):
            self.assertFalse(tmp_guard.check(self.state, now=1.0, start=Recorder(subprocess.TimeoutExpired("x", 3))))
        with patch.object(tmp_guard, "used_percent", side_effect=OSError("gone")):
            self.assertFalse(tmp_guard.check(self.state, now=1.0, start=Recorder()))

    def test_used_percent_matches_df_formula(self):
        fake = os.statvfs_result((4096, 4096, 100, 40, 30, 0, 0, 0, 0, 255))
        with patch.object(tmp_guard.os, "statvfs", return_value=fake):
            # used 60, available to users 30: df shows 60 / 90
            self.assertAlmostEqual(tmp_guard.used_percent("/x"), 100 * 60 / 90)

    def test_dispatcher_checks_on_every_providers_pre_tool_event_only(self):
        payloads = {
            "claude": {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "true"}},
            "codex": {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "true"}},
            "antigravity": {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "true"}}},
        }
        for provider, payload in payloads.items():
            with self.subTest(provider=provider), patch.object(tmp_guard, "check") as check, \
                    patch.object(native.rust_cache_guard, "check"), \
                    patch.object(native.model_guard, "guard", return_value=None), \
                    patch.object(native.vcs_guard, "guard", return_value=None), \
                    patch.object(native, "budget", None):
                native.dispatch(provider, payload)
                check.assert_called_once()
        with patch.object(tmp_guard, "check") as check, patch.object(native.vcs_guard, "remind", return_value=None):
            native.dispatch("claude", {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {}})
            check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
