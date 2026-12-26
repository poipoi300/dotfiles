"""Unit tests for t3-agents-sync user-space arcus + provider sync."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "home" / ".local" / "bin" / "t3-agents-sync"


def _load_module():
    loader = importlib.machinery.SourceFileLoader("t3_agents_sync", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("t3_agents_sync", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


t3_agents_sync = _load_module()


class AgentsSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / ".config" / "arcus" / ".git").mkdir(parents=True)
        launch = self.home / ".agents" / "launch.py"
        launch.parent.mkdir(parents=True)
        launch.write_text("# stub\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empty_plan_skips_apply_and_runs_launch_sync(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["/usr/local/bin/arcus", "apply", "-n"]:
                return (0, json.dumps({"plan_hash": "abc", "requires_interactive": False, "steps": []}), "", False)
            return (0, "", "", False)

        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls], ["git", "/usr/local/bin/arcus", sys.executable])
        self.assertNotIn("-non-interactive", [arg for c in calls for arg in c])

    def test_user_only_plan_applies_with_plan_hash_then_syncs(self) -> None:
        calls: list[list[str]] = []
        plan = {
            "plan_hash": "deadbeef1234",
            "requires_interactive": False,
            "steps": [{"stage": 9, "root": False, "op": "restack", "module": "agents"}],
        }

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["/usr/local/bin/arcus", "apply", "-n"]:
                return (0, json.dumps(plan), "", False)
            return (0, "", "", False)

        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 0)
        self.assertIn(
            ["/usr/local/bin/arcus", "apply", "-non-interactive", "-plan-hash", "deadbeef1234"],
            calls,
        )
        self.assertEqual(calls[-1], [sys.executable, "-I", "-B", str(self.home / ".agents/launch.py"), "sync"])

    def test_slow_apply_is_not_killed_mid_restack(self) -> None:
        plan = {
            "plan_hash": "deadbeef1234",
            "requires_interactive": False,
            "steps": [{"stage": 9, "root": False, "op": "restack", "module": "agents"}],
        }
        restack_seconds = 600
        finished: list[bool] = []

        def fake_run(cmd, *, timeout, **kwargs):
            if cmd[1:3] == ["apply", "-n"]:
                return (0, json.dumps(plan), "", False)
            if cmd[1:2] == ["apply"]:
                finished.append(timeout > restack_seconds)
                return (0, "", "", not finished[-1])
            return (0, "", "", False)

        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(finished, [True])
        self.assertEqual(rc, 0)

    def test_interrupted_restack_is_repaired_then_applied(self) -> None:
        interrupted = "arcus: a restack of the home files was interrupted; run 'arcus doctor -fix' first"
        plan = {
            "plan_hash": "deadbeef1234",
            "requires_interactive": False,
            "steps": [{"stage": 9, "root": False, "op": "restack", "module": "agents"}],
        }
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd[1:]))
            if cmd[1:3] == ["apply", "-n"]:
                repaired = ["doctor", "-fix"] in calls
                return (0, json.dumps(plan), "", False) if repaired else (1, "", interrupted, False)
            if cmd[1:] == ["doctor", "-fix"]:
                self.assertGreater(kwargs["timeout"], 600)
                return (1, "", "arcus: 6 problem(s) need attention", False)
            return (0, "", "", False)

        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run), \
             redirect_stderr(io.StringIO()):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 0)
        self.assertIn(["apply", "-non-interactive", "-plan-hash", "deadbeef1234"], calls)

    def test_unit_survives_a_removed_script_and_cannot_reach_root(self) -> None:
        unit = SCRIPT_PATH.parents[2] / ".config" / "systemd" / "user" / "agents-sync.service"
        lines = unit.read_text(encoding="utf-8").splitlines()
        self.assertIn("ExecStart=%h/.local/state/t3-agents-sync/run", lines)
        self.assertIn("NoNewPrivileges=true", lines)
        self.assertFalse([line for line in lines if line.startswith("Condition")])

    def test_root_step_is_skipped_without_failing_sync(self) -> None:
        calls: list[list[str]] = []
        plan = {
            "plan_hash": "deadbeef1234",
            "requires_interactive": False,
            "steps": [
                {"stage": 2, "root": True, "op": "apt-install", "module": "server-base"},
                {"stage": 9, "root": False, "op": "restack", "module": "agents"},
            ],
        }

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["/usr/local/bin/arcus", "apply", "-n"]:
                return (0, json.dumps(plan), "", False)
            return (0, "", "", False)

        err = io.StringIO()
        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run), \
             redirect_stderr(err):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 0)
        self.assertNotIn("-non-interactive", [arg for c in calls for arg in c])
        self.assertIn("skipping 1 root/non-user arcus step", err.getvalue())
        self.assertEqual(calls[-1][-1], "sync")

    def test_interactive_plan_is_skipped(self) -> None:
        calls: list[list[str]] = []
        plan = {
            "plan_hash": "deadbeef1234",
            "requires_interactive": True,
            "steps": [{"stage": 9, "root": False, "op": "restack"}],
        }

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["/usr/local/bin/arcus", "apply", "-n"]:
                return (0, json.dumps(plan), "", False)
            return (0, "", "", False)

        err = io.StringIO()
        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run), \
             redirect_stderr(err):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 0)
        self.assertNotIn("-non-interactive", [arg for c in calls for arg in c])

    def test_apply_failure_still_runs_launch_sync_and_returns_nonzero(self) -> None:
        calls: list[list[str]] = []
        plan = {
            "plan_hash": "deadbeef1234",
            "requires_interactive": False,
            "steps": [{"stage": 9, "root": False, "op": "restack"}],
        }

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["/usr/local/bin/arcus", "apply", "-n"]:
                return (0, json.dumps(plan), "", False)
            if "-non-interactive" in cmd:
                return (1, "", "foreign modification", False)
            return (0, "", "", False)

        err = io.StringIO()
        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run), \
             redirect_stderr(err):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 1)
        self.assertIn("foreign modification", err.getvalue())
        self.assertEqual(calls[-1][-1], "sync")

    def test_git_timeout_and_arcus_oserror_still_run_launch_sync(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[0] == "git":
                return (124, "", "", True)
            if cmd[0] == "/usr/local/bin/arcus":
                raise FileNotFoundError("arcus disappeared")
            return (0, "", "", False)

        err = io.StringIO()
        with patch.object(t3_agents_sync, "_find_arcus", return_value="/usr/local/bin/arcus"), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run), \
             redirect_stderr(err):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 1)
        self.assertIn("git pull timed out", err.getvalue())
        self.assertIn("arcus plan failed", err.getvalue())
        self.assertEqual(calls[-1][-1], "sync")

    def test_missing_arcus_fails_when_arcus_dir_exists_and_still_syncs(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return (0, "", "", False)

        err = io.StringIO()
        with patch.object(t3_agents_sync, "_find_arcus", return_value=None), \
             patch.object(t3_agents_sync, "_run_with_graceful_timeout", side_effect=fake_run), \
             redirect_stderr(err):
            rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(rc, 1)
        self.assertIn("arcus executable not found", err.getvalue())
        self.assertEqual(calls[-1][-1], "sync")

    def test_find_arcus_checks_home_local_bin(self) -> None:
        local_arcus = self.home / ".local" / "bin" / "arcus"
        local_arcus.parent.mkdir(parents=True)
        local_arcus.write_text("#!/bin/sh\n", encoding="utf-8")
        local_arcus.chmod(0o755)
        with patch.object(t3_agents_sync.shutil, "which", return_value=None):
            self.assertEqual(t3_agents_sync._find_arcus(self.home), str(local_arcus))

    def test_graceful_timeout_terminates_process_group_with_inherited_fds(self) -> None:
        pid_file = self.home / "grandchild.pid"
        term_marker = self.home / "got-term"
        # Run under a dedicated Linux subreaper so this test owns reaping the orphaned grandchild
        # and verifies its SIGKILL exit status directly, regardless of any outer subreaper.
        reaper_code = (
            "import ctypes, importlib.machinery, importlib.util, json, os, signal, time\n"
            "from pathlib import Path\n"
            "libc = ctypes.CDLL(None)\n"
            "assert libc.prctl(36, 1, 0, 0, 0) == 0\n"
            f"loader = importlib.machinery.SourceFileLoader('t3_agents_sync', {str(SCRIPT_PATH)!r})\n"
            "spec = importlib.util.spec_from_loader('t3_agents_sync', loader)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "loader.exec_module(mod)\n"
            f"pid_file = Path({str(pid_file)!r})\n"
            f"term_marker = Path({str(term_marker)!r})\n"
            "script = (\n"
            "    f\"trap 'touch {term_marker}; exit 0' TERM; \"\n"
            "    f\"(trap '' TERM; exec sleep 30) & echo $! > {pid_file}; \"\n"
            "    \"wait\"\n"
            ")\n"
            "start = time.monotonic()\n"
            "_, _, _, timed_out = mod._run_with_graceful_timeout(['/bin/sh', '-c', script], timeout=0.2, grace=0.2)\n"
            "elapsed = time.monotonic() - start\n"
            "grandchild_pid = int(pid_file.read_text(encoding='utf-8').strip())\n"
            "reaped_pid, status = os.waitpid(grandchild_pid, 0)\n"
            "print(json.dumps({\n"
            "    'timed_out': timed_out,\n"
            "    'elapsed': elapsed,\n"
            "    'term_seen': term_marker.exists(),\n"
            "    'reaped_pid': reaped_pid,\n"
            "    'grandchild_pid': grandchild_pid,\n"
            "    'signaled': os.WIFSIGNALED(status),\n"
            "    'termsig': os.WTERMSIG(status) if os.WIFSIGNALED(status) else None,\n"
            "}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", reaper_code],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["timed_out"])
        self.assertLess(result["elapsed"], 2.0)
        self.assertTrue(result["term_seen"], "expected SIGTERM before SIGKILL")
        self.assertEqual(result["reaped_pid"], result["grandchild_pid"])
        self.assertTrue(result["signaled"])
        self.assertEqual(result["termsig"], signal.SIGKILL)

    def test_zombie_leader_thread_with_live_sibling_thread_receives_sigkill(self) -> None:
        # Spawn a child whose main thread ignores SIGTERM, starts a sleeping worker thread,
        # and exits via pthread_exit so /proc/<pid>/stat becomes 'Z' while the sibling thread lives.
        worker_script = self.home / "zombie_leader_thread.py"
        worker_script.write_text(
            "import ctypes, signal, threading, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "started = threading.Event()\n"
            "def worker():\n"
            "    started.set()\n"
            "    time.sleep(30)\n"
            "t = threading.Thread(target=worker)\n"
            "t.start()\n"
            "started.wait(2)\n"
            "ctypes.CDLL(None).pthread_exit(ctypes.c_void_p(0))\n",
            encoding="utf-8",
        )
        start = time.monotonic()
        rc, _, _, timed_out = t3_agents_sync._run_with_graceful_timeout(
            [sys.executable, "-I", "-B", str(worker_script)],
            timeout=0.25,
            grace=0.2,
        )
        elapsed = time.monotonic() - start
        self.assertTrue(timed_out)
        self.assertLess(elapsed, 2.0)
        self.assertEqual(rc, -signal.SIGKILL)

    def test_non_utf8_output_from_git_and_arcus_does_not_skip_provider_sync(self) -> None:
        # Real subprocess emitting invalid UTF-8 bytes on stdout/stderr must decode cleanly.
        rc, out, err, timed_out = t3_agents_sync._run_with_graceful_timeout(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok\\xff'); sys.stderr.buffer.write(b'bad\\xfe'); sys.exit(2)"],
            timeout=5,
        )
        self.assertFalse(timed_out)
        self.assertEqual(rc, 2)
        self.assertIn("\ufffd", out)
        self.assertIn("\ufffd", err)

        # Real invalid-UTF-8 arcus plan stub + launch.py marker prove provider sync still runs.
        marker = self.home / "launch-synced"
        (self.home / ".agents" / "launch.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('ok')\n",
            encoding="utf-8",
        )
        fake_arcus = self.home / ".local" / "bin" / "arcus"
        fake_arcus.parent.mkdir(parents=True, exist_ok=True)
        fake_arcus.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'{{invalid\\xffjson')\n",
            encoding="utf-8",
        )
        fake_arcus.chmod(0o755)
        # Drop .git so _pull_dotfiles is a no-op while fake_arcus exercises real invalid-UTF-8 JSON handling.
        (self.home / ".config" / "arcus" / ".git").rmdir()

        err_buf = io.StringIO()
        with patch.object(t3_agents_sync.shutil, "which", return_value=None), redirect_stderr(err_buf):
            exit_rc = t3_agents_sync.run_sync(self.home)

        self.assertEqual(exit_rc, 1)
        self.assertIn("invalid JSON from arcus plan", err_buf.getvalue())
        self.assertTrue(marker.exists(), "launch.py sync must still run after malformed/non-UTF-8 arcus plan")


if __name__ == "__main__":
    unittest.main()
