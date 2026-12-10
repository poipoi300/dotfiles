#!/usr/bin/env python3
"""Minimal per-item worker check-in helper so batch threads do not vanish silently."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ITEM_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def item_path(directory: Path, item: str) -> Path:
    """Return the validated JSON check-in path for a batch item."""
    if item in {".", ".."} or not ITEM_PATTERN.fullmatch(item):
        raise SystemExit(f"error: invalid item name {item!r} (use letters, digits, '.', '_', '-')")
    return directory / f"{item}.json"


def write_record(path: Path, record: dict[str, object]) -> None:
    """Atomically write a single item check-in JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(record, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
        tmp_path.replace(path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def read_record(path: Path) -> dict[str, object]:
    """Load and lightly validate an existing item check-in file."""
    if not path.is_file():
        raise SystemExit(f"error: check-in file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"error: unreadable check-in file {path}: {exc}") from exc
    updated = data.get("updated_at") if isinstance(data, dict) else None
    if not isinstance(updated, (int, float)) or isinstance(updated, bool):
        raise SystemExit(f"error: malformed check-in file: {path}")
    return data


def pid_dead(pid: object) -> bool:
    """Return True when an integer PID no longer refers to a live process."""
    if pid is None:
        return False
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def cmd_start(args: argparse.Namespace) -> int:
    """Register or reset a worker check-in entry."""
    if args.pid is not None and args.pid <= 0:
        raise SystemExit("error: --pid must be a positive integer")
    now = time.time()
    record: dict[str, object] = {
        "item": args.item,
        "ref": args.ref,
        "pid": args.pid,
        "started_at": now,
        "updated_at": now,
    }
    write_record(item_path(args.dir, args.item), record)
    return 0


def cmd_ping(args: argparse.Namespace) -> int:
    """Refresh an active worker's last-seen timestamp."""
    path = item_path(args.dir, args.item)
    record = read_record(path)
    record["updated_at"] = time.time()
    write_record(path, record)
    return 0


def cmd_done(args: argparse.Namespace) -> int:
    """Record a worker's completion timestamp and one-line summary."""
    path = item_path(args.dir, args.item)
    record = read_record(path)
    now = time.time()
    record["updated_at"] = now
    record["reported_at"] = now
    record["summary"] = " ".join(args.summary.split())
    write_record(path, record)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Print each item's derived liveness line (exit 0 done, 1 running, 2 dead/stale)."""
    if args.stale_min <= 0:
        raise SystemExit("error: --stale-min must be positive")
    if not args.dir.is_dir():
        raise SystemExit(f"error: check-in directory not found: {args.dir}")
    files = sorted(args.dir.glob("*.json"))
    if not files:
        raise SystemExit(f"error: no registered check-ins in {args.dir}")

    now = time.time()
    stale_seconds = args.stale_min * 60.0
    has_running = False
    has_attention = False

    for path in files:
        record = read_record(path)
        item = str(record.get("item", path.stem))
        updated_at = float(record["updated_at"])
        age_min = max(0.0, (now - updated_at) / 60.0)
        ref = str(record.get("ref") or "-")
        summary = str(record.get("summary") or "-")

        if "reported_at" in record:
            label = "reported"
        elif pid_dead(record.get("pid")):
            label = "dead"
            has_attention = True
        elif now - updated_at > stale_seconds:
            label = "stale"
            has_attention = True
        else:
            label = "running"
            has_running = True
        print(f"{label}\t{item}\t{age_min:.1f}m\t{ref}\t{summary}")

    if has_attention:
        return 2
    return 1 if has_running else 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="Register (or reset) a launched worker")
    start.add_argument("dir", type=Path)
    start.add_argument("item")
    start.add_argument("--ref", default="", help="Thread link, id, or external reference")
    start.add_argument("--pid", type=int, default=None, help="Optional local worker PID")
    start.set_defaults(func=cmd_start)

    ping = sub.add_parser("ping", help="Refresh a running worker's heartbeat timestamp")
    ping.add_argument("dir", type=Path)
    ping.add_argument("item")
    ping.set_defaults(func=cmd_ping)

    done = sub.add_parser("done", help="Mark a worker reported with a concise summary")
    done.add_argument("dir", type=Path)
    done.add_argument("item")
    done.add_argument("summary")
    done.set_defaults(func=cmd_done)

    check = sub.add_parser("check", help="Report derived status across all items")
    check.add_argument("dir", type=Path)
    check.add_argument("--stale-min", type=float, default=30.0)
    check.set_defaults(func=cmd_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
