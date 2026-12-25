#!/usr/bin/env python3
"""Zero-token host resource and delegated-builder watchdog for orchestration batches.

Two modes:
- `snapshot`: print live host RAM/disk//dev/shm headroom, active delegated builder
  and non-builder (review/research) counts, stale active runs, and threshold
  breaches as compact JSON.
- `watch`: poll on an interval with zero LLM tokens. Either exit with code 2 on
  first breach (`--once-on-breach`, waking a coordinator reactively via background
  task completion) or POST breach alerts to a T3 webhook read from an env var or
  file (never CLI arguments).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

HOOKS_DIR = Path(os.path.abspath(__file__)).parents[3] / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import model_guard  # noqa: E402

DEFAULT_MIN_MEM_GIB = 8.0
DEFAULT_MIN_DISK_GIB = 6.0
DEFAULT_MIN_SHM_GIB = 4.0
MIN_SHM_TOTAL_GIB = 8.0
DEFAULT_STALE_MINUTES = 20.0
DEFAULT_INTERVAL_S = 180.0
DEFAULT_MAX_MINUTES = 240.0
DEFAULT_COOLDOWN_S = 600.0
DEFAULT_WARN_REVIEW_ROUNDS = 4
DEFAULT_BREACH_REVIEW_ROUNDS = 5
DEFAULT_WARN_BUILDER_RUNS = 5
DEFAULT_BREACH_BUILDER_RUNS = 6
DEFAULT_MAX_DIFF_LINES = 5000
DEFAULT_LOOKBACK_HOURS = 24.0
MAX_WORKTREES_SCANNED = 20
GIT_CMD_TIMEOUT_S = 3.0

# Shared classification constants re-exported from model_guard for parity checks.
NON_BUILDER_SLUG_RE = model_guard.NON_BUILDER_SLUG_RE
NON_BUILDER_TITLE_RE = model_guard.NON_BUILDER_TITLE_RE
SHORTSTAT_INS_RE = re.compile(r"(\d+)\s+insertion")
SHORTSTAT_DEL_RE = re.compile(r"(\d+)\s+deletion")


def _sqlite_ro_uri(db_path: Path) -> str:
    return f"{db_path.resolve().as_uri()}?mode=ro"


def host_resources(workspace_path: Path | None = None) -> dict[str, float | None]:
    mem_avail_gib: float | None = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isascii() and parts[1].isdigit():
                    mem_avail_gib = round(int(parts[1]) / (1024.0 * 1024.0), 2)
                break
    except OSError:
        pass

    def free_and_total(path: str) -> tuple[float | None, float | None]:
        try:
            st = os.statvfs(path)
            free = round((st.f_bavail * st.f_frsize) / (1024.0 ** 3), 2)
            total = round((st.f_blocks * st.f_frsize) / (1024.0 ** 3), 2)
            return free, total
        except OSError:
            return None, None

    root_free, _ = free_and_total("/")
    ws_free: float | None = None
    if workspace_path is not None:
        ws_free, _ = free_and_total(str(workspace_path))
    shm_free, shm_total = free_and_total("/dev/shm")
    return {
        "mem_avail_gib": mem_avail_gib,
        "root_free_gib": root_free,
        "workspace_free_gib": ws_free,
        "shm_free_gib": shm_free,
        "shm_total_gib": shm_total,
    }


def _parse_iso_ts(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def active_delegates(
    home: Path,
    *,
    parent_thread: str | None = None,
    stale_minutes: float = DEFAULT_STALE_MINUTES,
    now_ts: float | None = None,
) -> dict[str, object]:
    db_path = home / ".t3/userdata/statev2.sqlite"
    empty = {
        "active_builders": 0,
        "active_reviews": 0,
        "active_total": 0,
        "stale_runs": [],
    }
    if not db_path.is_file():
        return empty
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT t.thread_id, t.title, t.updated_at, "
                "json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(t.payload_json, '$.lineage.parentThreadId'), "
                "COALESCE("
                "  json_extract(t.payload_json, '$.role'),"
                "  json_extract(t.payload_json, '$.delegation.role'),"
                "  json_extract(t.payload_json, '$.lineage.role')"
                "), "
                "r.ordinal, r.status, r.requested_at "
                "FROM orchestration_v2_projection_runs r "
                "JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id "
                "WHERE r.status IN ('running', 'starting', 'preparing', 'queued') "
                "AND r.completed_at IS NULL "
                "AND t.archived_at IS NULL AND t.deleted_at IS NULL "
                "AND NOT EXISTS ("
                "    SELECT 1 FROM orchestration_v2_projection_runs r2 "
                "    WHERE r2.thread_id = r.thread_id AND r2.ordinal > r.ordinal "
                "    AND (r2.completed_at IS NOT NULL "
                "         OR r2.status NOT IN ('running', 'starting', 'preparing', 'queued'))"
                ") "
                "AND (t.thread_id LIKE 'thread:delegated-task:%' "
                "     OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent') "
                "ORDER BY r.ordinal DESC, r.run_id DESC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return empty

    now = time.time() if now_ts is None else now_ts
    by_thread: dict[str, dict[str, object]] = {}
    for tid, title, updated_at, wt, parent_id, payload_role, _ordinal, status, requested_at in rows:
        if not isinstance(tid, str):
            continue
        if parent_thread and parent_id != parent_thread:
            continue
        ts_candidates = [ts for ts in (_parse_iso_ts(updated_at), _parse_iso_ts(requested_at)) if ts is not None]
        latest_ts = max(ts_candidates) if ts_candidates else None
        prev = by_thread.get(tid)
        if prev is not None:
            # First row has the highest ordinal (deterministic status); keep max timestamp across open rows.
            prev_ts = prev["latest_ts"]
            if latest_ts is not None and (not isinstance(prev_ts, float) or latest_ts > prev_ts):
                prev["latest_ts"] = latest_ts
            continue
        by_thread[tid] = {
            "thread_id": tid,
            "title": title if isinstance(title, str) else "",
            "worktree_path": wt.strip() if isinstance(wt, str) and wt.strip() else None,
            "parent_thread_id": parent_id if isinstance(parent_id, str) else None,
            "payload_role": payload_role.strip().lower() if isinstance(payload_role, str) and payload_role.strip() else None,
            "status": status if isinstance(status, str) else "",
            "latest_ts": latest_ts,
        }

    role_store = model_guard._load_delegate_roles(home, now_ts=now)
    builders = 0
    non_builders = 0
    stale_runs: list[dict[str, object]] = []
    for info in by_thread.values():
        wt = info["worktree_path"]
        tid = str(info["thread_id"])
        title = str(info["title"])
        role = model_guard.resolve_thread_role(
            tid,
            title,
            parent_thread=info["parent_thread_id"] if isinstance(info["parent_thread_id"], str) else None,
            payload_role=info["payload_role"],
            worktree_path=wt if isinstance(wt, str) else None,
            role_store=role_store,
            now_ts=now,
        )
        is_non_builder = role != "builder"
        if is_non_builder:
            non_builders += 1
        else:
            builders += 1
        latest_ts = info["latest_ts"]
        if isinstance(latest_ts, float) and stale_minutes > 0:
            age_min = (now - latest_ts) / 60.0
            if age_min >= stale_minutes:
                stale_runs.append({
                    "thread_id": tid,
                    "title": title,
                    "kind": "review_or_research" if is_non_builder else "builder",
                    "status": info["status"],
                    "age_minutes": round(age_min, 1),
                    "worktree_path": wt,
                    "parent_thread_id": info["parent_thread_id"],
                })
    stale_runs.sort(key=lambda item: float(item["age_minutes"]), reverse=True)
    return {
        "active_builders": builders,
        "active_reviews": non_builders,
        "active_total": builders + non_builders,
        "stale_runs": stale_runs,
    }


def _active_worktree_paths(
    home: Path,
    *,
    parent_thread: str | None = None,
    lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
    now_ts: float | None = None,
) -> set[Path]:
    """Return worktree paths referenced by currently open or unsettled recent delegates."""
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return set()
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(t.payload_json, '$.lineage.parentThreadId'), "
                "json_extract(t.payload_json, '$.settledAt'), t.updated_at, "
                "(SELECT r.status FROM orchestration_v2_projection_runs r "
                " WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC, r.run_id DESC LIMIT 1), "
                "(SELECT r.completed_at FROM orchestration_v2_projection_runs r "
                " WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC, r.run_id DESC LIMIT 1) "
                "FROM orchestration_v2_projection_threads t "
                "WHERE t.archived_at IS NULL AND t.deleted_at IS NULL "
                "AND json_extract(t.payload_json, '$.worktreePath') IS NOT NULL "
                "AND (t.thread_id LIKE 'thread:delegated-task:%' "
                "     OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent')"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return set()
    now = time.time() if now_ts is None else now_ts
    lookback_s = max(0.0, lookback_hours * 3600.0)
    paths: set[Path] = set()
    for wt, parent_id, settled_at, updated_at, latest_status, latest_comp in rows:
        if not isinstance(wt, str) or not wt.strip():
            continue
        if parent_thread and parent_id != parent_thread:
            continue
        is_open = latest_status in ("running", "starting", "preparing", "queued") and latest_comp is None
        ts = _parse_iso_ts(updated_at)
        recent = ts is None or (now - ts) <= lookback_s
        settled = isinstance(settled_at, str) and bool(settled_at.strip())
        if is_open or (not settled and recent):
            paths.add(Path(wt.strip()))
    return paths


def _review_loop_key(slug: str, title: str) -> str | None:
    return model_guard.canonical_loop_key(slug, title)


def loop_anomalies(
    home: Path,
    *,
    parent_thread: str | None = None,
    warn_review_rounds: int = DEFAULT_WARN_REVIEW_ROUNDS,
    warn_builder_runs: int = DEFAULT_WARN_BUILDER_RUNS,
    lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
    now_ts: float | None = None,
) -> dict[str, list[dict[str, object]]]:
    """Detect runaway review/adversary loops and high-turn delegated builders in statev2."""
    empty: dict[str, list[dict[str, object]]] = {"review_loops": [], "bloated_builders": []}
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return empty
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT t.thread_id, t.title, t.updated_at, "
                "json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(t.payload_json, '$.lineage.parentThreadId'), "
                "json_extract(t.payload_json, '$.settledAt'), "
                "COALESCE("
                "  json_extract(t.payload_json, '$.role'),"
                "  json_extract(t.payload_json, '$.delegation.role'),"
                "  json_extract(t.payload_json, '$.lineage.role')"
                "), "
                f"r.ordinal, r.status, r.requested_at, r.completed_at, {model_guard.WAKEUP_RUN_SQL} "
                "FROM orchestration_v2_projection_threads t "
                "JOIN orchestration_v2_projection_runs r ON r.thread_id = t.thread_id "
                "WHERE t.archived_at IS NULL AND t.deleted_at IS NULL "
                "AND (t.thread_id LIKE 'thread:delegated-task:%' "
                "     OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent') "
                "ORDER BY r.ordinal DESC, r.run_id DESC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return empty

    now = time.time() if now_ts is None else now_ts
    lookback_s = max(0.0, lookback_hours * 3600.0)
    threads: dict[str, dict[str, object]] = {}
    for tid, title, updated_at, wt, parent_id, settled_at, payload_role, _ordinal, status, req_at, comp_at, wakeup in rows:
        if not isinstance(tid, str):
            continue
        if parent_thread and parent_id != parent_thread:
            continue
        entry = threads.get(tid)
        ts_vals = [ts for ts in (_parse_iso_ts(updated_at), _parse_iso_ts(req_at), _parse_iso_ts(comp_at)) if ts is not None]
        row_ts = max(ts_vals) if ts_vals else None
        if entry is None:
            entry = {
                "thread_id": tid,
                "title": title if isinstance(title, str) else "",
                "worktree_path": wt.strip() if isinstance(wt, str) and wt.strip() else None,
                "parent_thread_id": parent_id if isinstance(parent_id, str) and parent_id.strip() else None,
                "settled": isinstance(settled_at, str) and bool(settled_at.strip()),
                "payload_role": payload_role.strip().lower() if isinstance(payload_role, str) and payload_role.strip() else None,
                "latest_status": status if isinstance(status, str) else "",
                "latest_open": status in ("running", "starting", "preparing", "queued") and comp_at is None,
                "completed_runs": 0,
                "latest_ts": row_ts,
            }
            threads[tid] = entry
        elif row_ts is not None and (not isinstance(entry["latest_ts"], float) or row_ts > entry["latest_ts"]):
            entry["latest_ts"] = row_ts
        if status == "completed" and not wakeup:
            entry["completed_runs"] = int(entry["completed_runs"]) + 1

    role_store = model_guard._load_delegate_roles(home, now_ts=now)
    review_candidates: list[dict[str, object]] = []
    bloated_builders: list[dict[str, object]] = []

    for info in threads.values():
        tid = str(info["thread_id"])
        title = str(info["title"])
        slug = model_guard._extract_slug(tid)
        latest_ts = info["latest_ts"]
        recent = not isinstance(latest_ts, float) or (now - latest_ts) <= lookback_s
        is_open = bool(info["latest_open"]) and (
            not isinstance(latest_ts, float) or (now - latest_ts) <= model_guard.ACTIVE_RUN_MAX_IDLE_SECONDS
        )
        is_active = is_open or (not bool(info["settled"]) and recent)
        role = model_guard.resolve_thread_role(
            tid,
            title,
            parent_thread=info["parent_thread_id"] if isinstance(info["parent_thread_id"], str) else None,
            payload_role=info["payload_role"],
            worktree_path=info["worktree_path"] if isinstance(info["worktree_path"], str) else None,
            role_store=role_store,
            now_ts=now,
        )

        if role in ("research", "design"):
            continue

        if role in ("review", "adversary"):
            # Retain completed-round evidence even when a later retry run on the same thread failed.
            if int(info["completed_runs"]) <= 0 and not is_open:
                continue
            title_key, slug_key = model_guard.review_loop_keys(slug, title)
            if not title_key and not slug_key:
                continue
            review_candidates.append({
                "parent_id": info["parent_thread_id"],
                "lane": role,
                "title_key": title_key,
                "slug_key": slug_key,
                "title": title,
                "slug": slug,
                "is_active": is_active,
                "latest_ts": latest_ts,
            })
            continue

        completed = int(info["completed_runs"])
        if warn_builder_runs > 0 and completed >= warn_builder_runs and (is_active or recent):
            bloated_builders.append({
                "thread_id": tid,
                "slug": slug,
                "title": title,
                "completed_runs": completed,
                "active": is_active,
                "worktree_path": info["worktree_path"],
                "parent_thread_id": info["parent_thread_id"],
            })

    # Group review candidates per (parent_id, lane) using model_guard's shared non-transitive rule.
    scoped_cands: dict[tuple[str | None, str], list[dict[str, object]]] = defaultdict(list)
    for cand in review_candidates:
        scope = (cand["parent_id"] if isinstance(cand["parent_id"], str) else None, str(cand["lane"]))
        scoped_cands[scope].append(cand)

    clusters_by_scope: dict[tuple[str | None, str], list[list[dict[str, object]]]] = {
        scope: model_guard.group_review_candidates(cands)
        for scope, cands in scoped_cands.items()
    }

    review_loops: list[dict[str, object]] = []
    for (parent_id, lane), clusters in clusters_by_scope.items():
        for cluster in clusters:
            numbered: set[int] = set()
            unnumbered = 0
            active = False
            latest_ts: float | None = None
            latest_title = ""
            title_keys: list[str] = []
            slug_keys: list[str] = []
            for cand in cluster:
                if bool(cand["is_active"]):
                    active = True
                ts_val = cand["latest_ts"]
                title = str(cand["title"])
                if isinstance(ts_val, float) and (latest_ts is None or ts_val > latest_ts):
                    latest_ts = ts_val
                    latest_title = title
                elif not latest_title:
                    latest_title = title
                tkey = cand["title_key"]
                skey = cand["slug_key"]
                if isinstance(tkey, str) and tkey:
                    title_keys.append(tkey)
                if isinstance(skey, str) and skey:
                    slug_keys.append(skey)
                rd = model_guard._extract_review_round(str(cand["slug"]), title)
                if rd is not None:
                    numbered.add(rd)
                else:
                    unnumbered += 1
            issue_tkeys = [k for k in title_keys if "#" in k]
            if issue_tkeys:
                key = sorted(issue_tkeys, key=lambda s: (len(s), s))[0]
            elif title_keys:
                key = sorted(title_keys, key=lambda s: (len(s), s))[0]
            elif slug_keys:
                key = sorted(slug_keys, key=lambda s: (len(s), s))[0]
            else:
                continue
            effective_rounds = model_guard.effective_review_rounds(numbered, unnumbered)
            recent = not isinstance(latest_ts, float) or (now - latest_ts) <= lookback_s
            if warn_review_rounds > 0 and effective_rounds >= warn_review_rounds and (active or recent):
                review_loops.append({
                    "loop_key": key,
                    "lane": lane,
                    "rounds": effective_rounds,
                    "completed_or_open_threads": len(cluster),
                    "active": active,
                    "parent_thread_id": parent_id,
                    "latest_title": latest_title,
                })

    review_loops.sort(key=lambda item: (not bool(item["active"]), -int(item["rounds"]), str(item["loop_key"])))
    bloated_builders.sort(key=lambda item: (not bool(item["active"]), -int(item["completed_runs"]), str(item["slug"])))
    return {"review_loops": review_loops, "bloated_builders": bloated_builders}


def _git_stdout(repo: Path, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=GIT_CMD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _is_valid_commit(repo: Path, ref: str) -> bool:
    return _git_stdout(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]) is not None


def _default_base_ref(repo: Path, explicit_base: str | None = None) -> str | None:
    if explicit_base is not None and explicit_base.strip():
        candidate = explicit_base.strip()
        if not _is_valid_commit(repo, candidate):
            raise ValueError(f"Base ref {candidate!r} does not resolve to a commit in {repo}")
        return candidate
    sym = _git_stdout(repo, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"])
    if sym and sym.strip() and _is_valid_commit(repo, sym.strip()):
        return sym.strip()
    remote_heads = _git_stdout(repo, ["for-each-ref", "--format=%(refname)", "refs/remotes/*/HEAD"])
    if remote_heads:
        for refname in [line.strip() for line in remote_heads.splitlines() if line.strip()]:
            resolved = _git_stdout(repo, ["symbolic-ref", "--quiet", "--short", refname])
            if resolved and resolved.strip() and _is_valid_commit(repo, resolved.strip()):
                return resolved.strip()
    for candidate in ("origin/main", "origin/master", "main", "master"):
        if _is_valid_commit(repo, candidate):
            return candidate
    cfg_default = _git_stdout(repo, ["config", "--get", "init.defaultBranch"])
    if cfg_default and cfg_default.strip() and _is_valid_commit(repo, cfg_default.strip()):
        return cfg_default.strip()
    head_branch = _git_stdout(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    if head_branch and head_branch.strip() and _is_valid_commit(repo, head_branch.strip()):
        return head_branch.strip()
    if _is_valid_commit(repo, "HEAD"):
        return "HEAD"
    return None


def _worktree_activity_mtime_ns(wt_path: Path) -> int:
    best = 0
    try:
        best = max(best, wt_path.stat().st_mtime_ns)
    except OSError:
        return 0
    dot_git = wt_path / ".git"
    gitdir: Path | None = None
    try:
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if raw.lower().startswith("gitdir:"):
                target = Path(raw.split(":", 1)[1].strip())
                gitdir = target if target.is_absolute() else (wt_path / target)
        elif dot_git.is_dir():
            gitdir = dot_git
    except OSError:
        gitdir = None
    if gitdir is not None:
        for name in ("index", "HEAD"):
            try:
                best = max(best, (gitdir / name).stat().st_mtime_ns)
            except OSError:
                continue
    return best


def _select_worktrees_to_scan(
    eligible: list[tuple[Path, str]],
    active_resolved: set[Path],
    *,
    max_worktrees: int,
    scan_offset: int,
) -> list[tuple[Path, str]]:
    """Select up to `max_worktrees` worktrees, prioritizing active delegates while reserving rotation slots."""
    if not eligible:
        return []
    prioritized: list[tuple[int, str, Path, str]] = []
    remaining: list[tuple[int, str, Path, str]] = []
    for wt_path, branch in eligible:
        try:
            resolved = wt_path.resolve()
        except OSError:
            resolved = wt_path
        mtime_ns = _worktree_activity_mtime_ns(wt_path)
        item = (-mtime_ns, str(wt_path), wt_path, branch)
        if resolved in active_resolved:
            prioritized.append(item)
        else:
            remaining.append(item)
    prioritized.sort()
    remaining.sort()
    pri_list = [(p, b) for _, _, p, b in prioritized]
    rem_list = [(p, b) for _, _, p, b in remaining]

    budget = len(eligible) if max_worktrees <= 0 else max_worktrees
    if len(eligible) <= budget:
        return pri_list + rem_list

    tick = max(0, scan_offset)
    if budget == 1:
        combined = pri_list + rem_list
        return [combined[tick % len(combined)]]

    # Reserve at least 25% (>=1 slot) for rotating non-active worktrees so active delegates cannot starve them.
    rem_reserve = min(len(rem_list), max(1, budget // 4)) if rem_list else 0
    if len(pri_list) > budget - rem_reserve:
        pri_budget = budget - rem_reserve
        rem_budget = rem_reserve
    else:
        pri_budget = len(pri_list)
        rem_budget = min(len(rem_list), budget - pri_budget)

    selected: list[tuple[Path, str]] = []
    if pri_budget > 0:
        if len(pri_list) <= pri_budget:
            selected.extend(pri_list)
        else:
            p_start = (tick * pri_budget) % len(pri_list)
            p_rot = pri_list[p_start:] + pri_list[:p_start]
            selected.extend(p_rot[:pri_budget])
    if rem_budget > 0:
        if len(rem_list) <= rem_budget:
            selected.extend(rem_list)
        else:
            r_start = (tick * rem_budget) % len(rem_list)
            r_rot = rem_list[r_start:] + rem_list[:r_start]
            selected.extend(r_rot[:rem_budget])
    return selected


def worktree_diff_anomalies(
    workspace_path: Path | None,
    *,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    base_ref: str | None = None,
    active_worktrees: set[Path] | None = None,
    max_worktrees: int = MAX_WORKTREES_SCANNED,
    scan_offset: int = 0,
) -> list[dict[str, object]]:
    """Flag secondary git worktrees whose diff from base exceeds `max_diff_lines`."""
    has_explicit_base = base_ref is not None and bool(base_ref.strip())
    if workspace_path is None or not workspace_path.exists():
        if has_explicit_base:
            raise ValueError(
                f"Base ref {base_ref.strip()!r} requires an existing git workspace via --path"
            )
        return []
    raw = _git_stdout(workspace_path, ["worktree", "list", "--porcelain"])
    if not raw:
        if base_ref is not None and base_ref.strip():
            raise ValueError(f"Base ref {base_ref.strip()!r} cannot be validated outside a git repository")
        return []
    worktrees: list[tuple[Path, str]] = []
    cur_path: Path | None = None
    cur_branch = ""
    for line in raw.splitlines():
        if line.startswith("worktree "):
            if cur_path is not None:
                worktrees.append((cur_path, cur_branch))
            cur_path = Path(line[len("worktree "):].strip())
            cur_branch = ""
        elif line.startswith("branch refs/heads/"):
            cur_branch = line[len("branch refs/heads/"):].strip()
    if cur_path is not None:
        worktrees.append((cur_path, cur_branch))

    # Validate an explicit base ref even when no secondary worktrees exist yet or diff checks are disabled.
    primary_root = worktrees[0][0] if worktrees else workspace_path
    if base_ref is not None and base_ref.strip():
        resolved_base = _default_base_ref(primary_root, explicit_base=base_ref)
    else:
        resolved_base = None

    if max_diff_lines <= 0 or len(worktrees) <= 1:
        return []

    if not resolved_base:
        resolved_base = _default_base_ref(primary_root)
    if not resolved_base:
        return []

    eligible = [(wt_path, branch) for wt_path, branch in worktrees[1:] if wt_path.is_dir()]
    active_resolved: set[Path] = set()
    for p in active_worktrees or ():
        try:
            active_resolved.add(Path(p).resolve())
        except OSError:
            active_resolved.add(Path(p))
    selected = _select_worktrees_to_scan(
        eligible, active_resolved, max_worktrees=max_worktrees, scan_offset=scan_offset,
    )

    anomalies: list[dict[str, object]] = []
    for wt_path, branch in selected:
        merge_base = _git_stdout(wt_path, ["merge-base", "HEAD", resolved_base])
        if not merge_base or not merge_base.strip():
            continue
        stat = _git_stdout(wt_path, ["diff", "--shortstat", merge_base.strip()])
        if not stat:
            continue
        ins_m = SHORTSTAT_INS_RE.search(stat)
        del_m = SHORTSTAT_DEL_RE.search(stat)
        ins = int(ins_m.group(1)) if ins_m else 0
        dels = int(del_m.group(1)) if del_m else 0
        changed = ins + dels
        if changed > max_diff_lines:
            anomalies.append({
                "worktree_path": str(wt_path),
                "branch": branch,
                "insertions": ins,
                "deletions": dels,
                "changed_lines": changed,
            })
    anomalies.sort(key=lambda item: -int(item["changed_lines"]))
    return anomalies


def evaluate_breaches(
    resources: dict[str, float | None],
    *,
    min_mem_gib: float = DEFAULT_MIN_MEM_GIB,
    min_disk_gib: float = DEFAULT_MIN_DISK_GIB,
    min_shm_gib: float = DEFAULT_MIN_SHM_GIB,
    anomalies: dict[str, list[dict[str, object]]] | None = None,
    max_review_rounds: int = DEFAULT_BREACH_REVIEW_ROUNDS,
    max_builder_runs: int = DEFAULT_BREACH_BUILDER_RUNS,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> list[str]:
    breaches: list[str] = []
    mem = resources.get("mem_avail_gib")
    if mem is not None and mem < min_mem_gib:
        breaches.append(f"low_ram:{mem:.2f}GiB<{min_mem_gib:.1f}GiB")
    root_free = resources.get("root_free_gib")
    if root_free is not None and root_free < min_disk_gib:
        breaches.append(f"low_root_disk:{root_free:.2f}GiB<{min_disk_gib:.1f}GiB")
    ws_free = resources.get("workspace_free_gib")
    if ws_free is not None and ws_free < min_disk_gib:
        breaches.append(f"low_workspace_disk:{ws_free:.2f}GiB<{min_disk_gib:.1f}GiB")
    shm_free = resources.get("shm_free_gib")
    shm_total = resources.get("shm_total_gib")
    if shm_free is not None and shm_total is not None and shm_total >= MIN_SHM_TOTAL_GIB and shm_free < min_shm_gib:
        breaches.append(f"low_shm:{shm_free:.2f}GiB<{min_shm_gib:.1f}GiB")
    if anomalies:
        for loop in anomalies.get("review_loops", []):
            rounds = int(loop.get("rounds", 0))
            if loop.get("active") and max_review_rounds > 0 and rounds > max_review_rounds:
                breaches.append(
                    f"review_loop:{loop['loop_key']}:{loop['lane']}:{rounds}r>{max_review_rounds}r"
                )
        for builder in anomalies.get("bloated_builders", []):
            runs = int(builder.get("completed_runs", 0))
            if builder.get("active") and max_builder_runs > 0 and runs >= max_builder_runs:
                breaches.append(f"bloated_builder:{builder['slug']}:{runs}runs>={max_builder_runs}")
        for wt in anomalies.get("large_worktree_diffs", []):
            changed = int(wt.get("changed_lines", 0))
            if max_diff_lines > 0 and changed > max_diff_lines:
                label = str(wt.get("branch") or Path(str(wt["worktree_path"])).name)
                breaches.append(f"large_worktree_diff:{label}:{changed}>{max_diff_lines}")
    return breaches


def take_snapshot(
    home: Path,
    *,
    workspace_path: Path | None = None,
    parent_thread: str | None = None,
    stale_minutes: float = DEFAULT_STALE_MINUTES,
    min_mem_gib: float = DEFAULT_MIN_MEM_GIB,
    min_disk_gib: float = DEFAULT_MIN_DISK_GIB,
    min_shm_gib: float = DEFAULT_MIN_SHM_GIB,
    max_review_rounds: int = DEFAULT_BREACH_REVIEW_ROUNDS,
    max_builder_runs: int = DEFAULT_BREACH_BUILDER_RUNS,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
    base_ref: str | None = None,
    max_worktrees: int = MAX_WORKTREES_SCANNED,
    worktree_scan_offset: int = 0,
) -> dict[str, object]:
    res = host_resources(workspace_path)
    delegates = active_delegates(home, parent_thread=parent_thread, stale_minutes=stale_minutes)
    warn_review = max(1, max_review_rounds - 1) if max_review_rounds > 0 else 0
    warn_builder = max(1, max_builder_runs - 1) if max_builder_runs > 0 else 0
    anomalies = loop_anomalies(
        home,
        parent_thread=parent_thread,
        warn_review_rounds=warn_review,
        warn_builder_runs=warn_builder,
        lookback_hours=lookback_hours,
    )
    active_wts = _active_worktree_paths(home, parent_thread=parent_thread, lookback_hours=lookback_hours)
    anomalies["large_worktree_diffs"] = worktree_diff_anomalies(
        workspace_path,
        max_diff_lines=max_diff_lines,
        base_ref=base_ref,
        active_worktrees=active_wts,
        max_worktrees=max_worktrees,
        scan_offset=worktree_scan_offset,
    )
    breaches = evaluate_breaches(
        res,
        min_mem_gib=min_mem_gib,
        min_disk_gib=min_disk_gib,
        min_shm_gib=min_shm_gib,
        anomalies=anomalies,
        max_review_rounds=max_review_rounds,
        max_builder_runs=max_builder_runs,
        max_diff_lines=max_diff_lines,
    )
    return {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": not breaches,
        "breaches": breaches,
        "host": res,
        "delegates": delegates,
        "anomalies": anomalies,
    }


def validate_webhook_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Webhook URL must not include userinfo credentials")
    if not parsed.hostname:
        raise ValueError("Webhook URL must include a hostname")
    if parsed.scheme == "https":
        return cleaned
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return cleaned
    raise ValueError("Webhook URL must use https:// or localhost http://")


def _load_webhook_url(webhook_env: str | None, webhook_file: Path | None) -> str | None:
    if webhook_env and webhook_file is not None:
        raise ValueError("Pass at most one of --webhook-env or --webhook-file")
    if webhook_env:
        raw = os.environ.get(webhook_env, "").strip()
        if not raw:
            raise ValueError(f"Webhook env var {webhook_env!r} is unset or empty")
        return validate_webhook_url(raw)
    if webhook_file is not None:
        if not webhook_file.is_file():
            raise ValueError(f"Webhook file does not exist: {webhook_file}")
        raw = webhook_file.read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError(f"Webhook file is empty: {webhook_file}")
        return validate_webhook_url(raw)
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"Webhook redirects are not allowed (HTTP {code})")


def post_webhook(url: str, payload: dict[str, object], timeout_s: float = 10.0) -> None:
    validated = validate_webhook_url(url)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        validated,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "agents-orchestration-watch/1"},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=timeout_s) as resp:
        resp.read(1024)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def run_watch(
    home: Path,
    *,
    workspace_path: Path | None = None,
    parent_thread: str | None = None,
    stale_minutes: float = DEFAULT_STALE_MINUTES,
    min_mem_gib: float = DEFAULT_MIN_MEM_GIB,
    min_disk_gib: float = DEFAULT_MIN_DISK_GIB,
    min_shm_gib: float = DEFAULT_MIN_SHM_GIB,
    max_review_rounds: int = DEFAULT_BREACH_REVIEW_ROUNDS,
    max_builder_runs: int = DEFAULT_BREACH_BUILDER_RUNS,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
    base_ref: str | None = None,
    max_worktrees: int = MAX_WORKTREES_SCANNED,
    interval_s: float = DEFAULT_INTERVAL_S,
    max_minutes: float = DEFAULT_MAX_MINUTES,
    cooldown_s: float = DEFAULT_COOLDOWN_S,
    once_on_breach: bool = False,
    webhook_url: str | None = None,
    stop_file: Path | None = None,
    pid: int | None = None,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> int:
    if interval_s <= 0:
        raise ValueError("interval_s must be > 0")
    deadline = monotonic_fn() + max(0.0, max_minutes * 60.0)
    last_alert_at: float | None = None
    scan_offset = 0

    while True:
        if stop_file is not None and stop_file.exists():
            return 0
        if pid is not None and not _pid_alive(pid):
            return 0

        snap = take_snapshot(
            home,
            workspace_path=workspace_path,
            parent_thread=parent_thread,
            stale_minutes=stale_minutes,
            min_mem_gib=min_mem_gib,
            min_disk_gib=min_disk_gib,
            min_shm_gib=min_shm_gib,
            max_review_rounds=max_review_rounds,
            max_builder_runs=max_builder_runs,
            max_diff_lines=max_diff_lines,
            lookback_hours=lookback_hours,
            base_ref=base_ref,
            max_worktrees=max_worktrees,
            worktree_scan_offset=scan_offset,
        )
        scan_offset += 1
        now_m = monotonic_fn()
        if not snap["ok"]:
            should_emit = last_alert_at is None or (now_m - last_alert_at) >= cooldown_s
            if should_emit:
                delivered = True
                if webhook_url:
                    try:
                        post_webhook(webhook_url, {"event": "resource_breach", **snap})
                    except (OSError, ValueError, urllib.error.URLError) as exc:
                        delivered = False
                        print(f"resource_watch webhook failed: {exc}", file=sys.stderr, flush=True)
                if delivered:
                    last_alert_at = now_m
                print(json.dumps(snap), flush=True)
            if once_on_breach:
                return 2

        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return 0
        sleep_fn(min(interval_s, remaining))


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--path", type=Path, help="Target workspace path for mount disk and worktree diff checks")
    parser.add_argument("--base-ref", help="Explicit git base ref for worktree diff checks (inferred if omitted)")
    parser.add_argument("--home", type=Path, default=Path.home(), help="Home directory containing .t3/userdata")
    parser.add_argument("--parent-thread", help="Filter active/stale delegates and loop anomalies to one parentThreadId")
    parser.add_argument("--stale-minutes", type=float, default=DEFAULT_STALE_MINUTES)
    parser.add_argument("--min-mem", type=float, default=DEFAULT_MIN_MEM_GIB)
    parser.add_argument("--min-disk", type=float, default=DEFAULT_MIN_DISK_GIB)
    parser.add_argument("--min-shm", type=float, default=DEFAULT_MIN_SHM_GIB)
    parser.add_argument("--max-review-rounds", type=int, default=DEFAULT_BREACH_REVIEW_ROUNDS,
                        help="Breach active review loops past N rounds (0 disables)")
    parser.add_argument("--max-builder-runs", type=int, default=DEFAULT_BREACH_BUILDER_RUNS,
                        help="Breach active delegated builders at >= N completed runs (0 disables)")
    parser.add_argument("--max-diff-lines", type=int, default=DEFAULT_MAX_DIFF_LINES,
                        help="Breach secondary worktrees with > N changed lines from base (0 disables)")
    parser.add_argument("--lookback-hours", type=float, default=DEFAULT_LOOKBACK_HOURS,
                        help="Window in hours for recent loop/builder anomaly tracking")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot", help="Print one JSON snapshot of host headroom, delegates, and loop anomalies")
    _add_common_args(p_snap)

    p_watch = sub.add_parser("watch", help="Zero-token polling watchdog for RAM, disk, /dev/shm, and runaway loops")
    _add_common_args(p_watch)
    p_watch.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="Poll interval in seconds (> 0)")
    p_watch.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES, help="Auto-stop after N minutes")
    p_watch.add_argument("--cooldown", type=float, default=DEFAULT_COOLDOWN_S, help="Min seconds between alerts")
    p_watch.add_argument("--once-on-breach", action="store_true", help="Exit 2 on first breach (reactive wakeup)")
    p_watch.add_argument("--webhook-env", help="Env var holding a T3 webhook URL (never pass URLs in argv)")
    p_watch.add_argument("--webhook-file", type=Path, help="0600 file holding a T3 webhook URL")
    p_watch.add_argument("--stop-file", type=Path, help="Stop cleanly with exit 0 if this sentinel file exists")
    p_watch.add_argument("--pid", type=int, help="Stop cleanly with exit 0 once this PID exits")

    args = parser.parse_args(argv)
    if args.max_review_rounds < 0 or args.max_builder_runs < 0 or args.max_diff_lines < 0 or args.lookback_hours < 0:
        print("Invalid anomaly threshold: values must be >= 0", file=sys.stderr)
        return 2
    if args.command == "snapshot":
        try:
            snap = take_snapshot(
                args.home,
                workspace_path=args.path,
                parent_thread=args.parent_thread,
                stale_minutes=args.stale_minutes,
                min_mem_gib=args.min_mem,
                min_disk_gib=args.min_disk,
                min_shm_gib=args.min_shm,
                max_review_rounds=args.max_review_rounds,
                max_builder_runs=args.max_builder_runs,
                max_diff_lines=args.max_diff_lines,
                lookback_hours=args.lookback_hours,
                base_ref=args.base_ref,
            )
        except ValueError as exc:
            print(f"Invalid configuration: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(snap, indent=2))
        return 0 if snap["ok"] else 2

    if args.interval <= 0:
        print("Invalid --interval: must be > 0", file=sys.stderr)
        return 2
    if args.pid is not None and args.pid <= 0:
        print("Invalid --pid: must be > 0", file=sys.stderr)
        return 2
    try:
        webhook_url = _load_webhook_url(args.webhook_env, args.webhook_file)
    except (OSError, ValueError) as exc:
        print(f"Invalid webhook configuration: {exc}", file=sys.stderr)
        return 2

    try:
        return run_watch(
            args.home,
            workspace_path=args.path,
            parent_thread=args.parent_thread,
            stale_minutes=args.stale_minutes,
            min_mem_gib=args.min_mem,
            min_disk_gib=args.min_disk,
            min_shm_gib=args.min_shm,
            max_review_rounds=args.max_review_rounds,
            max_builder_runs=args.max_builder_runs,
            max_diff_lines=args.max_diff_lines,
            lookback_hours=args.lookback_hours,
            base_ref=args.base_ref,
            interval_s=args.interval,
            max_minutes=args.max_minutes,
            cooldown_s=max(0.0, args.cooldown),
            once_on_breach=args.once_on_breach,
            webhook_url=webhook_url,
            stop_file=args.stop_file,
            pid=args.pid,
        )
    except ValueError as exc:
        print(f"Invalid configuration: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
