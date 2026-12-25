"""Log every tool call these hooks deny, and ask the agent to report a wrong denial upward.

The log answers "what do the guards stop, and how often" without mining transcripts. It holds the
denial text and the tool's name, never the tool's input. Run this file for a summary:
`python3 -I -B ~/.agents/hooks/denials.py [--days 14]`.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import time

LOG_FILE = "denials.jsonl"
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_REASON_CHARS = 400
FRICTION_NOTE = " If this denial is wrong here, say so under `Friction:` in your report, even if you worked around it."


def report(provider: str, payload: dict, output: dict, state: Path) -> dict:
    """Log `output` if it denies the call and append the friction note to its reason."""
    specific = output.get("hookSpecificOutput")
    if isinstance(specific, dict) and specific.get("permissionDecision") == "deny":
        holder, key = specific, "permissionDecisionReason"
    elif output.get("decision") == "deny":
        holder, key = output, "reason"
    else:
        return output
    reason = str(holder.get(key) or "")
    try:
        _append(state, {"at": time.time(), "provider": provider,
                        "session": payload.get("session_id") or payload.get("sessionId") or payload.get("conversationId"),
                        "subagent": bool(payload.get("agent_id") or payload.get("subagentType") or payload.get("subagent_type")),
                        "tool": payload.get("tool_name") or payload.get("toolName")
                        or (payload.get("toolCall") or {}).get("name"),
                        "reason": reason[:MAX_REASON_CHARS]})
    except (OSError, AttributeError):
        pass  # the denial matters more than its record
    holder[key] = reason + FRICTION_NOTE
    return output


def _append(state: Path, row: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    path = state / LOG_FILE
    if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
        os.replace(path, path.with_suffix(".jsonl.1"))
    # One write to an append-only descriptor, so parallel sessions never interleave rows.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        os.write(descriptor, json.dumps(row).encode() + b"\n")
    finally:
        os.close(descriptor)


def rows(state: Path, since: float) -> Iterator[dict]:
    for path in (state / f"{LOG_FILE}.1", state / LOG_FILE):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # cut short by a crash or a full disk
            if row["at"] >= since:
                yield row


def summary(state: Path, since: float) -> str:
    """One line per kind of denial: count, sessions, providers, and an example."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows(state, since):
        groups[re.sub(r"\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\"|\([^)]*\)", "#", row["reason"])[:60]].append(row)
    lines = []
    for _, found in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        providers = ", ".join(f"{name} {count}" for name, count in Counter(row["provider"] for row in found).most_common())
        lines.append(f"{len(found):4}  in {len({row['session'] for row in found})} sessions ({providers}): {found[-1]['reason'][:140]}")
    return "\n".join(lines) or "No denials logged."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Summarise what the shared hooks denied.")
    parser.add_argument("--days", type=float, default=14)
    print(summary(Path(os.path.abspath(__file__)).parent / "state", time.time() - parser.parse_args().days * 86400))
