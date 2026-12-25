"""Denied tool calls are logged without their input and ask the agent to report a wrong denial."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HOOKS = Path(os.path.abspath(__file__)).parents[1]
sys.path.insert(0, str(HOOKS))

import denials
import native


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


class DenialTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="denials-test-")
        self.addCleanup(scratch.cleanup)
        self.state = Path(scratch.name) / "state"

    def test_both_reply_formats_are_logged_and_carry_the_note(self):
        payload = {"tool_name": "Agent", "session_id": "s1", "agent_id": "a1", "tool_input": {"prompt": "secret"}}
        output = denials.report("claude", payload, deny("Low host RAM (2 GiB)."), self.state)
        self.assertEqual(output["hookSpecificOutput"]["permissionDecisionReason"],
                         "Low host RAM (2 GiB)." + denials.FRICTION_NOTE)
        output = denials.report("antigravity", {"toolCall": {"name": "run_command"}, "conversationId": "c"},
                                {"decision": "deny", "reason": "Low host RAM (1 GiB)."}, self.state)
        self.assertIn("Friction:", output["reason"])
        first, second = denials.rows(self.state, 0)
        self.assertEqual((first["provider"], first["tool"], first["session"], first["subagent"]), ("claude", "Agent", "s1", True))
        self.assertEqual((second["tool"], second["session"]), ("run_command", "c"))
        log = self.state / denials.LOG_FILE
        self.assertNotIn("secret", log.read_text())
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertTrue(denials.summary(self.state, 0).strip().startswith("2  in 2 sessions (claude 1, antigravity 1)"))

    def test_other_replies_pass_unchanged_and_unlogged(self):
        for output in ({}, {"decision": "continue", "reason": "findings"},
                       {"hookSpecificOutput": {"permissionDecision": "allow", "permissionDecisionReason": "x"}}):
            self.assertEqual(denials.report("claude", {}, json.loads(json.dumps(output)), self.state), output)
        self.assertFalse(self.state.exists())

    def test_an_unwritable_log_still_denies(self):
        self.state.write_text("a file where the folder belongs")
        output = denials.report("claude", {"tool_name": "Agent"}, deny("No."), self.state)
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_failure_to_report_never_turns_a_denial_into_an_allow(self):
        for broken in (None, types.SimpleNamespace(report=lambda *_: {}["missing"])):
            with patch.object(native, "denials", broken):
                self.assertEqual(native._safe_report_denial("claude", {}, deny("No.")), deny("No."))

    def test_a_log_that_nobody_reads_from_does_not_hold_up_the_denial(self):
        self.state.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.state / denials.LOG_FILE)
        signal.alarm(5)  # opening a pipe without a reader blocks for good
        self.addCleanup(signal.alarm, 0)
        self.assertIn("No.", json.dumps(denials.report("claude", {"tool_name": "Agent"}, deny("No."), self.state)))

    def test_a_truncated_line_is_skipped(self):
        denials.report("claude", {"tool_name": "Agent"}, deny("No."), self.state)
        with (self.state / denials.LOG_FILE).open("a") as log:
            log.write('\n{"at": 1')
        self.assertEqual(len(list(denials.rows(self.state, 0))), 1)

    def test_the_hook_process_reports_through_this_module(self):
        home = self.state.parent
        (home / ".agents").symlink_to(HOOKS.parent)
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "cwd": str(home),
                   "tool_input": {"prompt": "x", "model": "claude-opus-5-6", "options": {"effort": "max"}}}
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import native, pathlib; "
                  "native.ROOT = pathlib.Path(sys.argv[2]); sys.argv = ['native.py', 'claude']; native.main()")
        run = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(HOOKS), str(home / "root")],
                             input=json.dumps(payload), capture_output=True, text=True, check=True, timeout=20)
        self.assertIn("Friction:", json.loads(run.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(len(list(denials.rows(home / "root/hooks/state", 0))), 1)


if __name__ == "__main__":
    unittest.main()
