"""Start the /tmp cleaner when /tmp is nearly full; checked before every agent shell command.

/tmp is a tmpfs with a per-user quota, so a runaway test log can fill it within minutes, and
then every agent shell call fails (the harnesses write tool output there). Agents are what
fills /tmp, so their shell calls are the trigger: one statvfs per call, no timer or daemon.
Above the threshold this starts `tmp-pressure-clean.service` (base-cli module) without
waiting; systemd runs one instance at a time and the cleaner logs to the journal.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

TMP = "/tmp"
THRESHOLD_PERCENT = 70  # tmp-pressure-clean's HIGH; it cleans down to 55%
DEBOUNCE_SECONDS = 60
UNIT = "tmp-pressure-clean.service"


def used_percent(path: str = TMP) -> float:
    """Used share of the filesystem as df computes it: used / (used + available to users)."""
    stats = os.statvfs(path)
    used = stats.f_blocks - stats.f_bfree
    total = used + stats.f_bavail
    return 100.0 * used / total if total else 0.0


def check(state_dir: Path, *, path: str = TMP, now: float | None = None,
          start=subprocess.run) -> bool:
    """Start the cleaner if `path` is at least THRESHOLD_PERCENT used. True when started.

    Debounced through a stamp file so a full /tmp that the cleaner cannot fix yet (everything
    in it is fresh) does not start the unit on every shell call. Never raises.
    """
    try:
        if used_percent(path) < THRESHOLD_PERCENT:
            return False
        stamp = state_dir / "tmp-pressure.stamp"
        moment = time.time() if now is None else now
        try:
            if moment - stamp.stat().st_mtime < DEBOUNCE_SECONDS:
                return False
        except FileNotFoundError:
            pass
        state_dir.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        os.utime(stamp, (moment, moment))
        start(["systemctl", "--user", "start", "--no-block", UNIT],
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              timeout=3, check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
