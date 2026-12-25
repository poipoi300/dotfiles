"""Share this machine's memory between the jobs and builders agents start.

`agent-job [--mem 12G] [--wait 30m] COMMAND...` runs one build, test, simulation or other job that
can grow, in its own cgroup with a hard cap, once memory for it is free. Jobs run in
`app-t3code-jobs.slice`, which holds them all to three quarters of memory; past that, systemd-oomd ends
one. If the machine fills up all the same, the kernel ends a job first. What runs, with which cap, is
read from that slice, so there is no record that could go stale.

Agents set caps far above what a job takes: the median one peaks at an eighth of its cap. So the cap is
only a limit, and an eighth of it is what a new job reserves, for its first minute; after that, free
memory shows what it really holds. Replaying a week of real jobs with 40 GiB in use by other things,
reserving whole caps made 83% of them wait, and 42% gave up; an eighth made 17% wait, and memory was
short for 3 minutes instead of 19 without a queue. Predicting each job's peak from history did no better.

`model_guard.py` asks `reserve_builders` whether another builder agent fits.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

GIB = 1024 ** 3
SLICE = "app-t3code-jobs.slice"
RESERVE_GIB = 8.0  # stays free for the desktop and for jobs started without agent-job
USUAL_SHARE_OF_CAP = 1 / 8
RAMP_SECONDS = 60.0  # how long a new job's memory stays promised to it
DEFAULT_CAP_GIB = 4.0
BUILDER_GIB = 4.0  # the agent itself (1 GiB) and a job of its own
BUILDER_RAMP_SECONDS = 180.0
BUILDER_LOCK_SECONDS = 2.0  # it runs in a hook, which has 10 seconds
JOB_LOCK_SECONDS = 20.0  # longer than _enter_scope can take
POLL_SECONDS = 2.0
NOTICE_SECONDS = 60.0
EXIT_NO_ROOM = 75  # EX_TEMPFAIL
EXIT_NO_CAP = 125  # as `timeout` and `env` do for their own failures
OOM_SCORE_ADJ = 1000  # the highest: a job goes before even the largest game, at the desktop's 200 to 300


@dataclass(frozen=True)
class Job:
    pid: int
    age: float  # seconds
    cap_gib: float
    used_gib: float

    @property
    def promised_gib(self) -> float:
        """Memory it is still expected to take, which free memory does not show yet."""
        return max(0.0, self.cap_gib * USUAL_SHARE_OF_CAP - self.used_gib) if self.age < RAMP_SECONDS else 0.0


def slice_folder() -> Path:
    user = os.getuid()
    return Path(f"/sys/fs/cgroup/user.slice/user-{user}.slice/user@{user}.service/app.slice/app-t3code.slice/{SLICE}")


def jobs() -> list[Job]:
    """The jobs that run now, oldest first."""
    found = []
    for folder in slice_folder().glob("agent-job-*.scope"):
        name = re.fullmatch(r"agent-job-(\d+)-(\d+)\.scope", folder.name)
        try:
            cap = int((folder / "memory.max").read_text())
            stat = dict(line.split() for line in (folder / "memory.stat").read_text().splitlines())
            used = int(stat["anon"]) + int(stat["shmem"])  # what the kernel cannot simply drop
        except (OSError, ValueError, KeyError):
            continue  # it just ended
        if name:
            found.append(Job(int(name[1]), time.monotonic() - int(name[2]), cap / GIB, used / GIB))
    return sorted(found, key=lambda job: (-job.age, job.pid))


def available_gib() -> float:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1024 ** 2
    raise OSError("MemAvailable is missing from /proc/meminfo")


def _runtime_folder() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


@contextmanager
def _locked(seconds: float) -> Iterator[None]:
    """One launch at a time, so that two never count on the same memory. TimeoutError if another holds on."""
    deadline = time.monotonic() + seconds
    with (_runtime_folder() / "agent-memory.lock").open("w") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("another launch has not finished") from None
                time.sleep(0.01)
        yield


def _new_builders(now: float) -> list[list[float]]:
    """`[time, count]` of the builder launches that free memory does not show yet."""
    try:
        launches = json.loads((_runtime_folder() / "agent-builders.json").read_text())
        return [[float(at), int(count)] for at, count in launches if 0 <= now - at < BUILDER_RAMP_SECONDS]
    except (OSError, ValueError, TypeError):
        return []


def room_gib(available: float | None = None) -> float:
    """Memory a new job or builder may count on."""
    builders = sum(count for _, count in _new_builders(time.monotonic()))
    return ((available_gib() if available is None else available) - RESERVE_GIB
            - sum(job.promised_gib for job in jobs()) - builders * BUILDER_GIB)


def reserve_builders(count: int, available: float) -> float | None:
    """Keep memory for `count` builders that launch now. Returns the room there is when they don't fit."""
    with _locked(BUILDER_LOCK_SECONDS):
        room = room_gib(available)
        if count * BUILDER_GIB > room:
            return room
        now = time.monotonic()
        path = _runtime_folder() / "agent-builders.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps([*_new_builders(now), [now, count]]))
        os.replace(temporary, path)
        return None


def _own_cgroup() -> str:
    return Path("/proc/self/cgroup").read_text().rpartition("::")[2].strip()


def _enter_scope(cap_gib: float, label: str) -> None:
    """Move this process into a capped scope of its own, which ends as a whole when it passes the cap."""
    properties = (("Description", "s", f"agent-job: {label}"), ("Slice", "s", SLICE), ("PIDs", "au", 1, os.getpid()),
                  ("MemoryMax", "t", int(cap_gib * GIB)), ("MemorySwapMax", "t", 0), ("OOMPolicy", "s", "kill"),
                  ("CollectMode", "s", "inactive-or-failed"))
    subprocess.run(["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                    "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
                    f"agent-job-{os.getpid()}-{int(time.monotonic())}.scope", "fail",
                    str(len(properties)), *(str(word) for row in properties for word in row), "0"],
                   capture_output=True, text=True, timeout=10, check=True)
    deadline = time.monotonic() + 5
    while f"/{SLICE}/" not in _own_cgroup():
        if time.monotonic() > deadline:
            raise OSError("systemd did not start the scope")
        time.sleep(0.002)


def _check_systemd() -> None:
    subprocess.run(["systemctl", "--user", "show", "--property=Version"], capture_output=True, text=True, timeout=10, check=True)


def start(cap_gib: float, label: str, wait_seconds: float) -> bool:
    """Put this process in a scope once memory for it is free; False if none came free in time.

    Jobs don't queue in order: one that asks for more than is free would hold back all the others.
    """
    need = cap_gib * USUAL_SHARE_OF_CAP
    began = time.monotonic()
    noticed = None
    while True:
        with _locked(JOB_LOCK_SECONDS):
            room = room_gib()
            if need <= room:
                _enter_scope(cap_gib, label)  # still locked: the next launch must see this one
                return True
        if noticed is None:
            _check_systemd()  # or it would wait for memory it can never use
        now = time.monotonic()
        if now - began >= wait_seconds:
            return False
        if noticed is None or now - noticed >= NOTICE_SECONDS:
            noticed = now
            print(f"agent-job: waiting for memory (needs {need:.1f} GiB to start, {max(0.0, room):.1f} free for jobs)",
                  file=sys.stderr, flush=True)
        time.sleep(min(POLL_SECONDS, began + wait_seconds - now))


def become(command: list[str]) -> None:
    """Turn this process into the job, so its pid, terminal, signals and exit code are the job's own."""
    for name in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(name, signal.SIG_DFL)  # Python ignores them, and a job would inherit that
    os.execvp(command[0], command)


def parse_size(text: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([MG])i?B?", text.strip(), re.IGNORECASE)
    size = float(match[1]) / (1024 if match[2].upper() == "M" else 1) if match else 0.0
    if size < 1 / 1024:
        raise argparse.ArgumentTypeError(f"{text!r} is not a size such as 12G or 800M")
    return size


def parse_duration(text: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"{text!r} is not a duration such as 90s, 30m or 2h")
    return float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


def status() -> str:
    available = available_gib()
    lines = [f"{room_gib(available):.1f} GiB free for new jobs ({available:.1f} available, {RESERVE_GIB:.0f} kept back, "
             "the rest promised to jobs and builders that just started)"]
    for job in jobs():
        try:
            name = Path(f"/proc/{job.pid}/comm").read_text().strip()
        except OSError:
            name = "?"  # its first process ended before the others
        lines.append(f"  {job.pid}: {name}, for {job.age:.0f}s, holds {job.used_gib:.1f} GiB, cap {job.cap_gib:.1f} GiB")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-job", description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mem", type=parse_size, metavar="SIZE", default=DEFAULT_CAP_GIB,
                        help="hard cap; the whole job is killed (exit 137) above it (default 4G)")
    parser.add_argument("--wait", type=parse_duration, default=1800.0, metavar="TIME",
                        help=f"longest wait for memory, then exit {EXIT_NO_ROOM} without starting (default 30m)")
    parser.add_argument("--status", action="store_true", help="show jobs and free memory, run nothing")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    arguments = parser.parse_args(argv)
    if arguments.status:
        print(status())
        return 0
    command = arguments.command[1:] if arguments.command[:1] == ["--"] else arguments.command
    if not command:
        parser.error("no command given")
    if shutil.which(command[0]) is None:
        print(f"agent-job: {command[0]}: command not found (a shell builtin or pipeline needs `bash -c '...'`)", file=sys.stderr)
        return 127
    if f"/{SLICE}/" in _own_cgroup():
        become(command)  # part of a job already, whose cap covers it
    try:
        if not start(arguments.mem, os.path.basename(command[0]), arguments.wait):
            print(f"agent-job: not started, memory did not come free within {arguments.wait:.0f}s\n{status()}", file=sys.stderr)
            return EXIT_NO_ROOM
    except (OSError, subprocess.SubprocessError) as error:
        reason = (getattr(error, "stderr", None) or str(error)).strip()
        print(f"agent-job: not started, it could not be capped: {reason}", file=sys.stderr)
        return EXIT_NO_CAP
    except KeyboardInterrupt:
        return 130
    try:
        # If memory runs out all the same, the kernel should end a job, not the desktop or an agent.
        Path("/proc/self/oom_score_adj").write_text(str(OOM_SCORE_ADJ))
    except OSError:
        pass  # the cap holds without it
    become(command)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
