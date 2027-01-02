#!/usr/bin/env python3
"""Print what the user wrote in a T3 thread, oldest first, without the agents' messages.

Reads T3's local database read-only. A compaction does not touch it, so this is
the user's own wording and not a summary of it.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

QUERY = """
SELECT created_at, json_extract(payload_json, '$.text')
FROM orchestration_v2_projection_messages
WHERE thread_id = ? AND role = 'user'
  AND json_extract(payload_json, '$.createdBy') = 'user'
  AND created_at >= ?
ORDER BY created_at, message_id
"""
T3_LINK = re.compile(r"\[([^\]]*)\]\((t3-[a-z]+://[^)\s]*)\)")


def state_db() -> Path:
    if state_dir := os.environ.get("T3CODE_STATE_DIR", "").strip():
        return Path(state_dir).expanduser() / "statev2.sqlite"
    t3_home = os.environ.get("T3CODE_HOME", "").strip() or "~/.t3"
    return Path(t3_home).expanduser() / "userdata/statev2.sqlite"


def readable(link: re.Match[str]) -> str:
    """Show a T3 link as its label, or as the quote and the comment the user left on it."""
    label, url = link.groups()
    if not url.startswith("t3-citation:"):
        return f"[{label}]"
    fields = parse_qs(urlsplit(url).query)
    quote = textwrap.shorten(fields.get("text", [label])[0], 160, placeholder=" …")
    return f"> {quote}\n{fields.get('comment', [''])[0]}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", default=os.environ.get("T3CODE_THREAD_ID", ""), help="default: this thread")
    parser.add_argument("--hours", type=float, help="only the last HOURS (default: all)")
    parser.add_argument("--max-chars", type=int, default=2000, help="cut each message here (default: 2000)")
    args = parser.parse_args()
    if not args.thread:
        parser.error("no thread: pass --thread or set T3CODE_THREAD_ID")

    since = ""
    if args.hours is not None:
        since = (datetime.now(timezone.utc) - timedelta(hours=args.hours)).strftime("%Y-%m-%dT%H:%M:%S")
    db = state_db()
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(QUERY, (args.thread, since)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as error:
        print(f"cannot read {db}: {error}", file=sys.stderr)
        return 1

    for created_at, text in rows:
        when = datetime.fromisoformat(created_at).astimezone()
        text = T3_LINK.sub(readable, text or "").strip()
        cut = f" [+{len(text) - args.max_chars} characters]" if len(text) > args.max_chars else ""
        print(f"## {when:%a %d %b %H:%M}\n{text[: args.max_chars]}{cut}\n")
    window = f" in the last {args.hours:g} h" if args.hours is not None else ""
    print(f"({len(rows)} messages from the user{window})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
