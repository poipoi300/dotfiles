"""Jobs start while memory for them is free, wait otherwise, and end as a whole when they pass their cap."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HOOKS = Path(os.path.abspath(__file__)).parents[1]
sys.path.insert(0, str(HOOKS))

import agent_memory as memory

SCRIPT = [sys.executable, "-I", "-B", str(HOOKS / "agent_memory.py")]


class MemoryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="agent-memory-test-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.slice = self.root / memory.SLICE
        self.slice.mkdir()
        self.entered: list[float] = []
        self.available = 40.0
        for patcher in (patch.object(memory, "slice_folder", lambda: self.slice), patch.object(memory, "POLL_SECONDS", 0.01),
                        patch.object(memory, "available_gib", lambda: self.available),
                        patch.object(memory, "_check_systemd", lambda: None),
                        patch.object(memory, "_enter_scope", lambda cap, label: self.entered.append(cap)),
                        patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def job(self, cap: float, *, used: float = 0.0, age: float = 0.0, pid: int = 1) -> Path:
        """A running job, as the kernel shows it."""
        folder = self.slice / f"agent-job-{pid}-{int(time.monotonic() - age)}.scope"
        folder.mkdir()
        (folder / "memory.max").write_text(f"{int(cap * memory.GIB)}\n")
        (folder / "memory.stat").write_text(f"anon {int(used * memory.GIB)}\nfile 5\nshmem 0\n")
        return folder

    def start(self, cap: float, wait: float = 0.0) -> bool:
        with redirect_stderr(StringIO()):
            return memory.start(cap, "mine", wait)

    def test_a_job_reserves_an_eighth_of_its_cap_until_free_memory_shows_what_it_holds(self):
        job = self.job(80)  # 40 available - 8 kept back - 10 promised = 22
        self.assertEqual(memory.room_gib(), 22.0)
        self.assertFalse(self.start(23 * 8))
        self.assertTrue(self.start(22 * 8))
        self.assertEqual(self.entered, [22 * 8])
        # What a job already holds is missing from free memory, so it is not subtracted twice.
        shutil.rmtree(job)
        self.job(80, used=4)
        self.assertEqual(memory.room_gib(), 26.0)

    def test_a_job_past_its_first_minute_is_promised_nothing(self):
        self.job(80, age=memory.RAMP_SECONDS + 2)
        self.assertEqual(memory.room_gib(), 32.0)

    def test_a_waiting_job_starts_when_another_ends(self):
        job = self.job(240)
        self.assertFalse(self.start(80))
        began = time.monotonic()
        timer = threading.Timer(0.2, shutil.rmtree, [job])
        timer.start()
        self.addCleanup(timer.join)
        self.assertTrue(self.start(80, wait=10))
        self.assertGreater(time.monotonic() - began, 0.15)

    def test_scopes_that_just_ended_or_are_not_jobs_are_ignored(self):
        (self.slice / "agent-job-5-7.scope").mkdir()
        (self.slice / "agent-job-junk.scope").mkdir()
        (self.slice / "other.scope").mkdir()
        self.assertEqual(memory.jobs(), [])
        shutil.rmtree(self.slice)
        self.assertEqual(memory.jobs(), [])

    def test_builders_keep_their_memory_until_they_have_started(self):
        self.assertIsNone(memory.reserve_builders(6, 40.0))  # 32 free: six at 4 leave 8
        self.assertEqual(memory.reserve_builders(3, 40.0), 8.0)
        self.assertEqual(memory.room_gib(), 8.0)  # jobs see them too
        with patch.object(memory.time, "monotonic", return_value=time.monotonic() + memory.BUILDER_RAMP_SECONDS + 1):
            self.assertIsNone(memory.reserve_builders(8, 40.0))
        for junk in ("{", "3", "[[1]]", '[["x", 1]]', "null"):
            (self.root / "agent-builders.json").write_text(junk)
            self.assertIsNone(memory.reserve_builders(8, 40.0), junk)

    def test_builders_launched_together_never_count_on_the_same_memory(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import agent_memory as m; "
                  "from pathlib import Path; m.slice_folder = lambda: Path('/nonexistent'); "
                  "print(int(m.reserve_builders(1, 20.0) is None))")
        racers = [subprocess.Popen([sys.executable, "-I", "-B", "-c", script, str(HOOKS)], stdout=subprocess.PIPE, text=True)
                  for _ in range(12)]
        self.assertEqual(sum(int(racer.communicate()[0]) for racer in racers), 3)  # 12 free fits three at 4

    def test_sizes_and_durations(self):
        self.assertEqual([memory.parse_size(text) for text in ("12G", "512M", "1.5GiB")], [12.0, 0.5, 1.5])
        self.assertEqual([memory.parse_duration(text) for text in ("90", "30m", "2h")], [90.0, 1800.0, 7200.0])
        for bad in ("12", "0G", "0.0000001M", "lots"):
            with self.assertRaises(argparse.ArgumentTypeError):
                memory.parse_size(bad)

    def test_without_a_user_systemd_nothing_runs_and_the_reason_is_given(self):
        if f"/{memory.SLICE}/" in memory._own_cgroup():
            self.skipTest("these tests already run inside a job")
        # A cap no machine has room for: it must not wait half an hour for memory before noticing.
        for cap in ("1M", "9000G"):
            for runtime in (str(self.root), str(self.root / "missing")):
                environment = {"PATH": os.environ["PATH"], "HOME": str(self.root), "XDG_RUNTIME_DIR": runtime}
                result = subprocess.run([*SCRIPT, "--mem", cap, "--", "echo", "ran"], env=environment,
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual((result.returncode, result.stdout), (memory.EXIT_NO_CAP, ""), result.stderr)
                self.assertIn("could not be capped", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_a_stuck_launch_does_not_hold_up_the_builder_check(self):
        with memory._locked(1):  # a hook has 10 seconds before its provider gives up on it
            began = time.monotonic()
            with patch.object(memory, "BUILDER_LOCK_SECONDS", 0.1), self.assertRaises(TimeoutError):
                memory.reserve_builders(1, 40.0)
            self.assertLess(time.monotonic() - began, 2)

    def test_an_interrupted_wait_ends_quietly(self):
        with patch.object(memory, "_own_cgroup", return_value="/"), patch.object(memory, "start", side_effect=KeyboardInterrupt):
            self.assertEqual(memory.main(["true"]), 130)


class RealJobTests(unittest.TestCase):
    """What systemd and the kernel make of it, with jobs of a few MiB."""

    def setUp(self):
        if f"/{memory.SLICE}/" in memory._own_cgroup():
            self.skipTest("these tests already run inside a job")
        probe = self.run_job("40M", "true")
        if probe.returncode in (memory.EXIT_NO_CAP, memory.EXIT_NO_ROOM):
            self.skipTest(probe.stderr)

    def run_job(self, cap: str, *command: str) -> subprocess.CompletedProcess:
        return subprocess.run([*SCRIPT, "--mem", cap, "--wait", "0", "--", *command], capture_output=True, text=True, timeout=60)

    def test_a_job_past_its_cap_ends_as_a_whole(self):
        result = self.run_job("40M", "sh", "-c", f"{sys.executable} -c 'bytearray(80 << 20)'; echo survived")
        self.assertEqual((result.returncode, result.stdout), (-signal.SIGKILL, ""))

    def test_a_job_inside_a_job_stays_under_the_outer_cap(self):
        nested = shlex.join(SCRIPT)
        result = self.run_job("40M", "sh", "-c", f"{nested} --mem 1G -- sh -c 'cat /proc/self/cgroup'; cat /proc/self/cgroup")
        inner, outer = result.stdout.split()
        self.assertEqual(inner, outer)
        self.assertEqual(self.run_job("40M", *SCRIPT, "--mem", "1G", "--", "sh", "-c", "exit 7").returncode, 7)

    def test_a_job_gets_the_usual_signal_handling_and_is_the_first_to_go(self):
        result = self.run_job("40M", "sh", "-c", "yes | head -n 1; cat /proc/self/oom_score_adj")
        self.assertEqual((result.stdout, result.stderr), (f"y\n{memory.OOM_SCORE_ADJ}\n", ""))


if __name__ == "__main__":
    unittest.main()
