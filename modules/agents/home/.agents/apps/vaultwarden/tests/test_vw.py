"""Unit tests for the non-secret Vaultwarden rbw lock-status helper CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

SCRIPTS = Path(os.path.abspath(__file__)).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import vw


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["rbw", "unlocked"], returncode, stdout, stderr)


class VaultwardenHelperTests(unittest.TestCase):
    def test_saved_uri_keeps_matches_on_one_https_origin(self):
        url = "https://login.example.test/login"
        for match_type in (None, 0, "domain", 1, "host", 2, "starts_with", 3, "exact"):
            with self.subTest(match_type=match_type):
                entry = {"uri": url, "match_type": match_type}
                self.assertTrue(vw.saved_uri_allows(url, [entry]))
                for blocked in (
                    "http://login.example.test/login",
                    "https://child.login.example.test/login",
                    "https://login.example.test.attacker.test/login",
                    "https://login.example.test:444/login",
                    "https://dummy@login.example.test/login",
                    "https://login.example.test\\@outside.test/login",
                    "https://login.example.test/login\n",
                ):
                    self.assertFalse(vw.saved_uri_allows(blocked, [entry]))
        self.assertTrue(vw.saved_uri_allows(url, [{"uri": "https://LOGIN.example.test:443"}]))
        self.assertTrue(vw.saved_uri_allows("https://127.0.0.1/login", [{"uri": "https://127.0.0.1"}]))
        for malformed in ("https://example.123/login", "https://example.0x1/login", "https://login..example.test"):
            with self.subTest(malformed=malformed):
                self.assertFalse(vw.saved_uri_allows(malformed, [{"uri": malformed}]))

    def test_saved_uri_rejects_excluded_and_malformed_match_types(self):
        url = "https://login.example.test/login"
        for match_type in (4, "4", "regular_expression", 5, "5", "never", "unknown", True, 1.0, []):
            with self.subTest(match_type=match_type):
                self.assertFalse(vw.saved_uri_allows(url, [{"uri": url, "match_type": match_type}]))
        self.assertFalse(vw.saved_uri_allows(url, [None, {"uri": 42}, {}]))

    def test_saved_uri_exact_and_path_prefix_rules(self):
        base = "https://login.example.test/login"
        exact = {"uri": base + "?mode=dummy", "match_type": 3}
        self.assertTrue(vw.saved_uri_allows(base + "?mode=dummy", [exact]))
        self.assertFalse(vw.saved_uri_allows(base + "?mode=other", [exact]))
        prefix = {"uri": base, "match_type": "2"}
        self.assertTrue(vw.saved_uri_allows(base + "/step?mode=dummy", [prefix]))
        for suffix in ("-other", "/../outside", "/%2e%2e/outside", "%2Fstep"):
            self.assertFalse(vw.saved_uri_allows(base + suffix, [prefix]))
        self.assertFalse(vw.saved_uri_allows(base + "?mode=dummy", [
            {"uri": base + "?mode=dummy", "match_type": 2},
        ]))

    def test_status_reports_missing_locked_and_unlocked_without_scrubbing_env(self):
        with mock.patch.object(vw.shutil, "which", return_value=None):
            self.assertEqual(vw.status(), {"ok": True, "installed": False, "unlocked": False})
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(1)) as run:
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": False})
            self.assertEqual(run.call_args.args[0], ["rbw", "unlocked"])
            self.assertNotIn("stdin", run.call_args.kwargs)
            self.assertNotIn("env", run.call_args.kwargs)
            self.assertNotIn("start_new_session", run.call_args.kwargs)
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(0)):
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": True})

    def test_cli_rejects_unknown_and_abbreviated_arguments_without_stderr_or_echo(self):
        sentinel = "SENTINEL-SECRET-ARG-42"
        for argv in (["status", f"--{sentinel}"], ["stat"], ["find", sentinel], ["fill-login", sentinel]):
            with self.subTest(argv=argv):
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPTS / "vw.py"), *argv],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stderr, "")
                self.assertNotIn(sentinel, proc.stdout)
                self.assertEqual(json.loads(proc.stdout)["reason"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
