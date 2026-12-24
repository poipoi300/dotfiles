"""The Rust cache disk-pressure trigger: thresholds, unit check, debounce, and dispatcher wiring."""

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
import rust_cache_guard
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


class RustCacheGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="rust-cache-guard-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.home = self.root / "home"
        unit = self.home / ".config" / "systemd" / "user" / rust_cache_guard.UNIT
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Unit]\n", encoding="utf-8")

    def test_skips_when_unit_is_absent(self):
        other_home = self.root / "no-dev-home"
        other_home.mkdir()
        start = Recorder()
        with patch.object(rust_cache_guard, "disk_pressure", return_value=(95.0, 10.0)):
            self.assertFalse(rust_cache_guard.check(self.state, home=other_home, now=1000.0, start=start))
        self.assertEqual(start.calls, [])

    def test_below_both_thresholds_starts_nothing(self):
        start = Recorder()
        with patch.object(
            rust_cache_guard,
            "disk_pressure",
            return_value=(rust_cache_guard.USED_THRESHOLD_PERCENT - 1.0, rust_cache_guard.FREE_THRESHOLD_GIB + 10.0),
        ):
            self.assertFalse(rust_cache_guard.check(self.state, home=self.home, now=1000.0, start=start))
        self.assertEqual(start.calls, [])

    def test_triggers_on_low_free_gib_or_high_percent_with_debounce(self):
        start = Recorder()
        with patch.object(rust_cache_guard, "disk_pressure", return_value=(60.0, rust_cache_guard.FREE_THRESHOLD_GIB - 1.0)):
            self.assertTrue(rust_cache_guard.check(self.state, home=self.home, now=1000.0, start=start))
            self.assertFalse(
                rust_cache_guard.check(
                    self.state,
                    home=self.home,
                    now=1000.0 + rust_cache_guard.DEBOUNCE_SECONDS - 1,
                    start=start,
                )
            )
            self.assertTrue(
                rust_cache_guard.check(
                    self.state,
                    home=self.home,
                    now=1000.0 + rust_cache_guard.DEBOUNCE_SECONDS + 1,
                    start=start,
                )
            )
        self.assertEqual(start.calls, [["systemctl", "--user", "start", "--no-block", rust_cache_guard.UNIT]] * 2)

    def test_failures_never_raise(self):
        with patch.object(rust_cache_guard, "disk_pressure", return_value=(95.0, 5.0)):
            self.assertFalse(
                rust_cache_guard.check(
                    self.state,
                    home=self.home,
                    now=1.0,
                    start=Recorder(subprocess.TimeoutExpired("x", 3)),
                )
            )
        with patch.object(rust_cache_guard, "disk_pressure", side_effect=OSError("gone")):
            self.assertFalse(rust_cache_guard.check(self.state, home=self.home, now=1.0, start=Recorder()))

    def test_dispatcher_checks_on_pre_tool_only(self):
        payloads = {
            "claude": {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "true"}},
            "codex": {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "true"}},
            "antigravity": {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "true"}}},
        }
        for provider, payload in payloads.items():
            with (
                self.subTest(provider=provider),
                patch.object(tmp_guard, "check"),
                patch.object(rust_cache_guard, "check") as check,
                patch.object(native.model_guard, "guard", return_value=None),
                patch.object(native.vcs_guard, "guard", return_value=None),
                patch.object(native, "budget", None),
            ):
                native.dispatch(provider, payload)
                check.assert_called_once()
        with (
            patch.object(tmp_guard, "check"),
            patch.object(rust_cache_guard, "check") as check,
            patch.object(native.vcs_guard, "remind", return_value=None),
        ):
            native.dispatch("claude", {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {}})
            check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
