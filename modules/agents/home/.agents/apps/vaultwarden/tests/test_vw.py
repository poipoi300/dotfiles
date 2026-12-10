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
    def test_status_reports_missing_locked_and_unlocked_without_scrubbing_env(self):
        with mock.patch.object(vw.shutil, "which", return_value=None):
            self.assertEqual(vw.status(), {"ok": True, "installed": False, "unlocked": False})
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(1)) as run:
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": False})
            self.assertEqual(run.call_args.args[0], ["rbw", "unlocked"])
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("env", run.call_args.kwargs)
            self.assertNotIn("start_new_session", run.call_args.kwargs)
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(0)):
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": True})

    def test_cli_rejects_unknown_and_abbreviated_arguments_without_stderr_or_echo(self):
        sentinel = "SENTINEL-SECRET-ARG-42"
        for argv in (["status", f"--{sentinel}"], ["stat"], ["find", sentinel], ["bogus", sentinel]):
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
