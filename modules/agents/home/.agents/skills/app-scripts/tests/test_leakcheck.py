"""The leak finder must catch every form a secret escapes in, and the documented hand-overs must be clean."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote, quote_plus

SCRIPTS = Path(os.path.abspath(__file__)).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import leakcheck


class LeakcheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="leakcheck-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.secret = leakcheck.canary()

    def test_every_escaped_encoded_or_partial_form_is_found(self):
        secret, data = self.secret, self.secret.encode()
        forms = {
            "whole": secret, "json": json.dumps(secret), "repr": repr(secret), "url": quote(secret, safe=""),
            "form": quote_plus(secret), "start": secret[:9], "end": secret[-9:], "masked": f"****{secret[-8:]}",
            "hex": data.hex(), "HEX": data.hex().upper(), "bytes": data,
            **{f"base64 after {n}": base64.b64encode(b"u" * n + data + b"!") for n in range(4)},
            **{f"urlsafe after {n}": base64.urlsafe_b64encode(b"u" * n + data) for n in range(4)},
        }
        for name, form in forms.items():
            with self.subTest(form=name):
                found = leakcheck.find(secret, stderr=form)
                self.assertTrue(found)
                self.assertEqual(leakcheck.find(secret, report=found), [])

    def test_clean_output_and_other_secrets_are_not_reported(self):
        other = leakcheck.canary()
        self.assertEqual(leakcheck.find(self.secret, stdout='{"ok": true}', stderr=b"", other=other, argv=["login"]), [])

    def test_folders_are_searched_by_content_and_file_name(self):
        (self.root / "logs").mkdir()
        (self.root / "logs/app.log").write_text(f"token={self.secret}")
        (self.root / self.secret[:10]).touch()
        self.assertEqual(len(leakcheck.find(self.secret, run_dir=self.root)), 2)
        with self.assertRaises(FileNotFoundError):
            leakcheck.find(self.secret, run_dir=self.root / "missing")

    def test_a_value_too_weak_to_search_for_is_refused(self):
        for weak in ("", "hunter2", "a-b-c-d-e-f-g"):
            with self.subTest(weak=weak), self.assertRaises(ValueError):
                leakcheck.find(weak, stdout="")

    def run_shell(self, script: str, **recorder: object) -> tuple[subprocess.CompletedProcess, dict]:
        tool = leakcheck.recorder(self.root, "tool", **recorder)
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "P": self.secret}
        proc = subprocess.run(["sh", "-c", script], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, check=False, timeout=20)
        return proc, tool.calls()[0]

    def test_the_documented_stdin_hand_over_shows_the_secret_only_on_stdin(self):
        # Run the skill's own text, as an agent copies it.
        text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
        (recipe,) = re.findall(r"^vw exec ID --env P=password -- sh -c '(.*)'$", text, re.MULTILINE)
        proc, call = self.run_shell(recipe.replace("docker", "tool"))
        self.assertEqual((proc.returncode, call["stdin"]), (0, self.secret))
        self.assertEqual(call["argv"], ["login", "HOST", "-u", "USER", "--password-stdin"])
        self.assertEqual(leakcheck.find(self.secret, out=proc.stdout, err=proc.stderr, argv=call["argv"], env=call["env"]), [])

    def test_a_secret_in_an_argument_or_echoed_by_the_program_is_caught(self):
        _, call = self.run_shell('tool login --password "$P"')
        self.assertEqual(leakcheck.find(self.secret, argv=call["argv"]), ["argv (plain)"])
        proc, _ = self.run_shell('printf %s "$P" | tool login', echo=True, status=1)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(leakcheck.find(self.secret, err=proc.stderr), ["err (plain)"])

    def test_a_file_hand_over_is_recorded_and_its_echo_is_caught(self):
        value = self.root / "value"
        value.write_text(self.secret)
        proc, call = self.run_shell(f"tool ship --address-file {value}", echo=True)
        self.assertEqual(call["files"], {str(value): self.secret})
        self.assertEqual(leakcheck.find(self.secret, argv=call["argv"]), [])
        self.assertIn("err (plain)", leakcheck.find(self.secret, err=proc.stderr))


if __name__ == "__main__":
    unittest.main()
