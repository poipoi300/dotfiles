"""Start rust-cache-gc on home disk pressure; checked before agent tool calls.

Mirrors `tmp_guard.py`: one statvfs call, debounced via a stamp file, skips
silently on hosts without `rust-cache-gc.service`, and starts the systemd user
unit asynchronously with `--no-block` so agents incur zero overhead and never
need to manually clean Rust caches.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

GIB = 1024**3
FREE_THRESHOLD_GIB = 120.0
USED_THRESHOLD_PERCENT = 85.0
DEBOUNCE_SECONDS = 300
UNIT = "rust-cache-gc.service"


def disk_pressure(path: str | Path) -> tuple[float, float]:
    """Return `(used_percent, free_gib)` using df's user-available formula."""
    stats = os.statvfs(path)
    used = stats.f_blocks - stats.f_bfree
    total = used + stats.f_bavail
    used_pct = 100.0 * used / total if total else 0.0
    free_gib = (stats.f_bavail * stats.f_frsize) / GIB
    return used_pct, free_gib


def unit_installed(home: Path | None = None) -> bool:
    root = Path.home() if home is None else home
    return (root / ".config" / "systemd" / "user" / UNIT).is_file()


def check(
    state_dir: Path,
    *,
    home: Path | None = None,
    now: float | None = None,
    start=subprocess.run,
) -> bool:
    """Start `rust-cache-gc.service` when home filesystem headroom is tight.

    Returns True when the unit start was triggered. Never raises.
    """
    try:
        root = Path.home() if home is None else home
        if not unit_installed(root):
            return False
        used_pct, free_gib = disk_pressure(root)
        if used_pct < USED_THRESHOLD_PERCENT and free_gib >= FREE_THRESHOLD_GIB:
            return False
        stamp = state_dir / "rust-cache-pressure.stamp"
        moment = time.time() if now is None else now
        try:
            if moment - stamp.stat().st_mtime < DEBOUNCE_SECONDS:
                return False
        except FileNotFoundError:
            pass
        state_dir.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        os.utime(stamp, (moment, moment))
        start(
            ["systemctl", "--user", "start", "--no-block", UNIT],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False
