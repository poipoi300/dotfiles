"""Unit tests for the non-secret Vaultwarden rbw helper CLI."""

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
    return subprocess.CompletedProcess(["rbw"], returncode, stdout, stderr)


class VaultwardenHelperTests(unittest.TestCase):
    def test_status_reports_missing_locked_and_unlocked(self):
        with mock.patch.object(vw.shutil, "which", return_value=None):
            self.assertEqual(vw.status(), {"ok": True, "installed": False, "unlocked": False})
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(1)) as run:
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": False})
            self.assertEqual(run.call_args.args[0], ["rbw", "unlocked"])
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertTrue(run.call_args.kwargs["start_new_session"])
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(0)):
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": True})

    def test_run_rbw_strips_prompt_env_and_pins_invalid_wayland_socket(self):
        fake_env = {
            "PATH": "/usr/bin",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-1",
            "XDG_SESSION_TYPE": "wayland",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "RBW_TTY": "/dev/pts/0",
            "TERM": "xterm-256color",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(0)) as run:
            vw._run_rbw(["unlocked"])
        child_env = run.call_args.kwargs["env"]
        self.assertEqual(child_env["XDG_RUNTIME_DIR"], "/run/user/1000")
        self.assertEqual(child_env["WAYLAND_DISPLAY"], "/dev/null")
        for removed in ("DISPLAY", "XDG_SESSION_TYPE", "DBUS_SESSION_BUS_ADDRESS", "RBW_TTY", "TERM"):
            self.assertNotIn(removed, child_env)

    def test_find_omits_user_by_default_preserves_tabs_in_name_and_counts_malformed(self):
        stdout = (
            "uuid-1\tLogin\tSchool\tOmnivox\tRimouski\n"
            "broken-row-only-two\tcols\n"
            "uuid-2\tLogin\tOther\tExample\n"
        )
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", side_effect=[_completed(0), _completed(0, stdout)]) as run:
            result = vw.find("rimouski")
        self.assertEqual(run.call_args_list[1].args[0], ["rbw", "list", "--fields", "id,type,folder,name"])
        self.assertEqual(result, {
            "ok": True,
            "items": [{"id": "uuid-1", "type": "Login", "folder": "School", "name": "Omnivox\tRimouski"}],
            "skipped_malformed": 1,
        })

    def test_find_include_user_and_folder_filter(self):
        stdout = "uuid-1\tLogin\tSchool\talice@example.invalid\tOmnivox\n"
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", side_effect=[_completed(0), _completed(0, stdout)]) as run:
            result = vw.find("alice", folder="School", include_user=True)
        self.assertEqual(run.call_args_list[1].args[0], ["rbw", "list", "--fields", "id,type,folder,user,name"])
        self.assertEqual(result["items"][0]["user"], "alice@example.invalid")

    def test_find_handles_locked_vault_and_lock_between_calls_without_leaking_stderr(self):
        secret_url = "https://private-vault.internal.invalid"
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(1, "", secret_url)):
            with self.assertRaises(vw.VaultError) as ctx:
                vw.find("omnivox")
        self.assertEqual(ctx.exception.reason, "vault_locked")
        self.assertNotIn(secret_url, str(ctx.exception))

        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", side_effect=[_completed(0), _completed(1, "", secret_url)]):
            with self.assertRaises(vw.VaultError) as ctx:
                vw.find("omnivox")
        self.assertEqual(ctx.exception.reason, "vault_error")
        self.assertNotIn(secret_url, str(ctx.exception))

    def test_cli_rejects_unknown_and_abbreviated_flags_without_stderr_or_echo(self):
        sentinel = "SENTINEL-SECRET-ARG-42"
        for argv in (["find", "x", f"--{sentinel}"], ["find", "x", "--include"], ["bogus", sentinel]):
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
