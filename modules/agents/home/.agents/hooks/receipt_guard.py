"""Deterministic test/check receipt log and PreToolUse deduplication guard.

Records verified passing allowlisted read-only test/check commands (explicit exit 0, Antigravity
transcript exit_code 0 / `Command exited with code 0.`, or for Claude a completed uninterrupted
Bash dict with no failure signature) per git repository and blocks redundant exact-match reruns
on the same unmodified working tree within TTL across agents and clean linked worktrees.

PreToolUse persists a `.pending/` snapshot keyed by `(session_id, tool_use_id)` holding the exact
pre-run parsed segments and working-tree fingerprints so PostToolUse tolerates post-`cd` cwd shifts
and RTK rewrites, detects mid-run edits, ignores indeterminate completion payloads without wiping
existing passes, and invalidates cached receipts on both pre-run and post-run fingerprints whenever
a run explicitly fails (including Claude `PostToolUseFailure`).
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

import _private_fs
from _receipt_cmd import (
    FORCE_RERUN_VAR,
    INT_STR_RE,
    MAX_CANONICAL_CMD_CHARS,
    TRUTHY_VALUES,
    TTL_ENV_VAR,
    ParsedSegment,
    parse_test_command,
    parse_ttl_str,
)
from _receipt_fp import (
    FINGERPRINT_DEADLINE_SECONDS,
    Fingerprint,
    RepoIdentity,
    has_ignored_paths,
    relative_cwd,
    repo_identity,
    workspace_fingerprint,
)
from _receipt_store import (
    DEFAULT_TTL_SECONDS,
    LOCK_BUDGET_SECONDS,
    MAX_SUMMARY_CHARS,
    PENDING_VERSION,
    RECEIPTS_SUBDIR,
    RECEIPT_VERSION,
    RETENTION_SECONDS,
    PendingSegment,
    canonical_cmd_hash,
    consume_pending,
    invalidate_receipts,
    pending_key,
    read_receipt,
    receipt_key,
    sanitize_single_line,
    save_pending,
    write_repo_receipts_and_log,
)

CompletionStatus = Literal["passed", "failed", "unknown"]

OUTPUT_HEAD_BYTES = 8192
OUTPUT_TAIL_BYTES = 65536
TRANSCRIPT_TAIL_BYTES = 256 * 1024

# Must stay equal to `native._RECEIPT_RESPONSE_KEYS` and `native._RECEIPT_ERROR_KEYS` (checked by test).
RESPONSE_KEYS = ("tool_response", "toolResponse", "tool_result", "toolResult", "result", "response", "output")
ERROR_KEYS = ("error", "is_error", "isError")
EXIT_CODE_KEYS = ("exitCode", "exit_code", "exitStatus", "exit_status", "returncode", "return_code")
INDETERMINATE_RESPONSE_FLAGS = (
    "interrupted", "timedOut", "timed_out",
    "background", "taskId", "backgroundTaskId", "backgroundOutputPath",
    "backgroundedByUser", "returnCodeInterpretation",
)
BACKGROUND_MARKERS = ("Tool is running as a background task", "Running in background", "started in the background")

EXPLICIT_ZERO_EXIT_RE = re.compile(r"^Command exited with code 0\.?$", re.IGNORECASE)
# Bounded separator quantifiers prevent quadratic whitespace backtracking on large outputs.
NONZERO_EXIT_RE = re.compile(
    r"(?im)(?:^|\b)(?:command[ \t]+exited[ \t]+with[ \t]+code|exit(?:ed)?[ \t]+(?:with[ \t]+)?(?:code|status)|return[ \t]*code)"
    r"(?:[ \t]{0,8}[:=][ \t]{0,8}|[ \t]{1,8})[1-9]\d*\b"
)
CLAUDE_FAILURE_RE = re.compile(
    r"(?im)(?:test result:\s*FAILED|\b[1-9]\d*\s+(?:failed|errors?)\b|\bFound\s+[1-9]\d*\s+errors?\b"
    r"|\berror\s+TS\d+:|\berror\[E\d+\]:|^Diff\s+in\s+|\bWould\s+reformat:|^vet:\s+"
    r"|^FAIL(?:\s|$|\t)|^FAILED(?:\s|$)|\bERRORS?\s+during\s+collection\b)"
)
# Word-boundary anchors on digit patterns prevent quadratic backtracking on long digit strings.
# Anchor Go `PASS`/`ok` and unittest `OK` case-sensitively so ordinary lines containing `"pass"` never match.
SUMMARY_LINE_RE = re.compile(
    r"(?:(?i:test result:\s*ok|\b\d+\s+passed\b|\bRan\s+\d+\s+tests?\b"
    r"|All checks passed|Success:\s+no issues|\b0 errors\b)"
    r"|^OK(?:\s|\(|$)|^PASS(?:\s|$)|^ok[ \t]+\S+[ \t]+(?:\d|\(cached\)))"
)


def _ttl_seconds(env: Mapping[str, str]) -> float:
    parsed = parse_ttl_str(env.get(TTL_ENV_VAR, ""))
    return float(DEFAULT_TTL_SECONDS) if parsed is None else parsed


def _ttl_disabled(ttl: float, segments: Sequence[ParsedSegment]) -> bool:
    return ttl <= 0 or any(seg.ttl_override is not None and seg.ttl_override <= 0 for seg in segments)


def _is_force_env(env: Mapping[str, str]) -> bool:
    return env.get(FORCE_RERUN_VAR, "").strip().lower() in TRUTHY_VALUES


# --- PostToolUse 3-way completion classification (passed / failed / unknown) ---


def _response_text_parts(response: object) -> tuple[str, ...]:
    if isinstance(response, str):
        return (response,) if response else ()
    if isinstance(response, dict):
        return tuple(v for k in ("stdout", "stderr", "output", "text", "content") if isinstance(v := response.get(k), str) and v)
    return ()


def _first_non_empty_line(parts: tuple[str, ...]) -> str:
    """Return the first non-empty line within OUTPUT_HEAD_BYTES without copying multi-MiB single lines."""
    for text in parts:
        head = text[:OUTPUT_HEAD_BYTES]
        pos, length = 0, len(head)
        while pos < length:
            nl = head.find("\n", pos)
            line = head[pos : (length if nl == -1 else nl)].strip()
            if line:
                return line
            if nl == -1:
                break
            pos = nl + 1
    return ""


def _is_summary_line(line: str) -> bool:
    if SUMMARY_LINE_RE.search(line):
        return True
    low = line.lower()
    return "summary" in low and "passed" in low


def _summarize_output(parts: tuple[str, ...]) -> str:
    """Extract only recognized pass-summary lines (never relays arbitrary untrusted stdout fallback)."""
    matched: list[str] = []
    for text in reversed(parts):
        for raw_line in reversed(text[-OUTPUT_TAIL_BYTES:].splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            if _is_summary_line(line):
                matched.append(line)
                if len(matched) == 2:
                    break
        if len(matched) == 2:
            break
    if not matched:
        return ""
    matched.reverse()
    return sanitize_single_line(" | ".join(matched), MAX_SUMMARY_CHARS)


def _has_background_marker(parts: tuple[str, ...]) -> bool:
    return any(marker in part[:OUTPUT_HEAD_BYTES] for part in parts for marker in BACKGROUND_MARKERS)


def _parse_exit_code(val: object) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str) and INT_STR_RE.fullmatch(val.strip()):
        return int(val.strip())
    return None


def _select_response(payload: dict) -> object | None:
    fallback = None
    for key in RESPONSE_KEYS:
        val = payload.get(key)
        if val is None:
            continue
        if isinstance(val, dict) and any(val.get(k) is not None for k in EXIT_CODE_KEYS):
            return val
        if fallback is None:
            fallback = val
    return fallback


def _classify_antigravity_transcript(payload: dict, *, deadline: float | None = None) -> tuple[CompletionStatus, str]:
    """Read Antigravity's transcript JSONL tail for the step's exit code when PostToolUse omits `tool_response`."""
    raw_path = payload.get("transcript_path")
    # native.canonical("antigravity", ...) maps hook `stepIdx` -> `step_idx`; transcript entries use `step_index`.
    step_idx = payload.get("step_idx")
    if not isinstance(raw_path, str) or not raw_path.startswith("/") or type(step_idx) is not int or step_idx < 0:
        return "unknown", ""
    tail = _private_fs.read_reg_tail_bytes_path(Path(raw_path), max_bytes=TRANSCRIPT_TAIL_BYTES, deadline=deadline)
    if not tail:
        return "unknown", ""
    for raw_line in reversed(tail.splitlines()):
        if not raw_line:
            continue
        try:
            entry = json.loads(raw_line.decode("utf-8", errors="strict"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict) or entry.get("step_index") != step_idx:
            continue
        status = entry.get("status")
        if status in ("ERROR", "FAILED"):
            return "failed", ""
        exit_code = entry.get("exit_code")
        content = entry.get("content")
        parts = (content,) if isinstance(content, str) and content else ()
        if type(exit_code) is int:
            if exit_code != 0:
                return "failed", ""
            if status == "DONE" and not _has_background_marker(parts):
                return "passed", _summarize_output(parts)
            return "unknown", ""
        # Fallback for transcripts without a structured `exit_code` field: inspect the first header lines of `content`.
        if status == "DONE" and parts and not _has_background_marker(parts):
            header_lines = [ln.strip() for ln in parts[0][:OUTPUT_HEAD_BYTES].splitlines()[:5] if ln.strip()]
            for hline in header_lines:
                if EXPLICIT_ZERO_EXIT_RE.fullmatch(hline):
                    return "passed", _summarize_output(parts)
                if NONZERO_EXIT_RE.search(hline):
                    return "failed", ""
        return "unknown", ""
    return "unknown", ""


def classify_completion(
    payload: dict,
    *,
    provider: str | None = None,
    deadline: float | None = None,
) -> tuple[CompletionStatus, str]:
    """Classify a PostToolUse Bash payload as `'passed'`, `'failed'`, or `'unknown'`.

    Only `'passed'` records a receipt, only `'failed'` invalidates cached passes, and `'unknown'`
    (missing response, backgrounded/interrupted run, or unrecognized provider shape) neither records
    nor wipes existing receipts.
    """
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return "failed", ""
    if any(payload.get(k) for k in ERROR_KEYS):
        return "failed", ""
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict) and tool_input.get("run_in_background"):
        return "unknown", ""

    response = _select_response(payload)
    if response is None:
        if provider == "antigravity":
            return _classify_antigravity_transcript(payload, deadline=deadline)
        return "unknown", ""

    parts = _response_text_parts(response)
    if isinstance(response, dict):
        if any(response.get(k) for k in ERROR_KEYS):
            return "failed", ""
        found_code = False
        explicit_zero = False
        for code_key in EXIT_CODE_KEYS:
            if response.get(code_key) is not None:
                found_code = True
                if _parse_exit_code(response[code_key]) != 0:
                    return "failed", ""
                explicit_zero = True
        if any(response.get(flag) for flag in INDETERMINATE_RESPONSE_FLAGS) or _has_background_marker(parts):
            return "unknown", ""
        if explicit_zero:
            return "passed", _summarize_output(parts)
        if not found_code and provider == "claude" and response.get("interrupted") is False and response.get("isImage") is not True:
            # Claude PostToolUse omits exitCode on exit-0 Bash; scan head+tail slices per field without copying full stdout.
            for part in parts:
                slices = (part,) if len(part) <= OUTPUT_HEAD_BYTES + OUTPUT_TAIL_BYTES else (part[:OUTPUT_HEAD_BYTES], part[-OUTPUT_TAIL_BYTES:])
                for chunk in slices:
                    if NONZERO_EXIT_RE.search(chunk) or CLAUDE_FAILURE_RE.search(chunk):
                        return "failed", ""
            return "passed", _summarize_output(parts)
        return "unknown", ""

    if isinstance(response, str):
        if _has_background_marker(parts):
            return "unknown", ""
        first_line = _first_non_empty_line(parts)
        if provider == "antigravity" and EXPLICIT_ZERO_EXIT_RE.fullmatch(first_line):
            return "passed", _summarize_output(parts)
        if NONZERO_EXIT_RE.search(first_line):
            return "failed", ""
        return "unknown", ""

    return "unknown", ""


# --- Public hook entrypoints ---


def _extract_command_and_cwd(payload: dict) -> tuple[str, Path, str, str, bool] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cmd, raw_cwd = tool_input.get("command"), payload.get("cwd")
    if not isinstance(cmd, str) or not cmd.strip() or not isinstance(raw_cwd, str) or not raw_cwd.strip():
        return None
    raw_id = payload.get("tool_use_id")
    tool_use_id = raw_id.strip() if isinstance(raw_id, str) else ""
    session_id = next(
        (v.strip() for k in ("session_id", "sessionId") if isinstance(v := payload.get(k), str) and v.strip()),
        "",
    )
    is_bg = bool(tool_input.get("run_in_background"))
    return cmd, Path(raw_cwd), tool_use_id, session_id, is_bg


def _format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"


def _format_deny(matches: list[tuple[ParsedSegment, dict]], log_paths: list[Path], now: float) -> str:
    lines = ["Test/check already passed on this exact unmodified tree; redundant re-run blocked."]
    for seg, rec in matches:
        age = _format_age(now - float(rec["at"]))
        head = sanitize_single_line(rec.get("head", ""), 16)
        summary = sanitize_single_line(rec.get("summary", ""), MAX_SUMMARY_CHARS)
        disp_cmd = sanitize_single_line(seg.canonical_cmd, MAX_CANONICAL_CMD_CHARS)
        detail = f" (untrusted output: {json.dumps(summary, ensure_ascii=True)})" if summary else ""
        lines.append(f"- `{disp_cmd}` PASSED {age} ago on `{head}`{detail}")
    unique_logs = list(dict.fromkeys(log_paths))
    logs_text = ", ".join(f"`{p}`" for p in unique_logs)
    lines.append(f"Cite the recorded receipt or inspect {logs_text} instead of re-running.")
    lines.append(f"If you need to verify flakiness or an external change, prefix `{FORCE_RERUN_VAR}=1`.")
    return "\n".join(lines)


def _resolve_segment_identities(
    segments: list[ParsedSegment],
    *,
    deadline: float,
) -> list[tuple[ParsedSegment, RepoIdentity, str]] | None:
    """Resolve only `(repo_identity, rel_cwd)` per segment without fingerprinting the working tree."""
    ident_cache: dict[Path, RepoIdentity | None] = {}
    resolved: list[tuple[ParsedSegment, RepoIdentity, str]] = []
    for seg in segments:
        if seg.cwd not in ident_cache:
            ident_cache[seg.cwd] = repo_identity(seg.cwd, deadline=deadline)
        ident = ident_cache[seg.cwd]
        if ident is None:
            return None
        rel_cwd = relative_cwd(seg.cwd, ident.toplevel)
        if rel_cwd is None:
            return None
        resolved.append((seg, ident, rel_cwd))
    return resolved


def _resolve_segments(
    segments: list[ParsedSegment],
    *,
    deadline: float,
) -> list[tuple[ParsedSegment, RepoIdentity, Fingerprint, str]] | None:
    base = _resolve_segment_identities(segments, deadline=deadline)
    if base is None:
        return None
    fp_cache: dict[Path, Fingerprint | None] = {}
    resolved: list[tuple[ParsedSegment, RepoIdentity, Fingerprint, str]] = []
    for seg, ident, rel_cwd in base:
        ignored = has_ignored_paths(ident.toplevel, seg.cwd, seg.path_args, runner=seg.runner, deadline=deadline)
        if ignored is not False:
            return None
        if ident.toplevel not in fp_cache:
            fp_cache[ident.toplevel] = workspace_fingerprint(seg.cwd, identity=ident, deadline=deadline)
        fp = fp_cache[ident.toplevel]
        if fp is None:
            return None
        resolved.append((seg, ident, fp, rel_cwd))
    return resolved


def _consume_tool_pending(state_dir: Path, tool_use_id: str, session_id: str) -> list[PendingSegment] | None:
    if not tool_use_id:
        return None
    dir_fd = _private_fs.open_private_dir(state_dir, RECEIPTS_SUBDIR, create=False)
    if dir_fd is None:
        return None
    try:
        return consume_pending(dir_fd, pending_key(tool_use_id, session_id=session_id))
    finally:
        os.close(dir_fd)


def _invalidate_failed(
    state_dir: Path,
    entries: list[tuple[ParsedSegment, str, str, str | None]],
    *,
    deadline: float,
) -> None:
    """Invalidate cached receipts on both pre-run and (when available) post-run fingerprints."""
    dir_fd = _private_fs.open_private_dir(state_dir, RECEIPTS_SUBDIR, create=False)
    if dir_fd is None:
        return
    try:
        # Reserve time for lock acquisition and log rewrite even if post-run fingerprinting hits a slow/large tree.
        post_fp_deadline = max(time.monotonic(), deadline - (LOCK_BUDGET_SECONDS + 0.1))
        fp_cache: dict[Path, Fingerprint | None] = {}
        keys_by_repo: dict[str, list[str]] = {}
        idents_by_repo: dict[str, set[tuple[str, str, str, str]]] = {}
        for seg, repo_id, rel_cwd, pre_fp in entries:
            fps: list[str] = [pre_fp] if pre_fp is not None else []
            if seg.cwd not in fp_cache:
                fp_cache[seg.cwd] = workspace_fingerprint(seg.cwd, deadline=post_fp_deadline)
            post_fp = fp_cache[seg.cwd]
            if post_fp is not None and post_fp.repo_id == repo_id and post_fp.fingerprint not in fps:
                fps.append(post_fp.fingerprint)
            if not fps:
                continue
            cmd_hash = canonical_cmd_hash(seg.canonical_cmd)
            if cmd_hash is None:
                continue
            repo_keys = keys_by_repo.setdefault(repo_id, [])
            repo_idents = idents_by_repo.setdefault(repo_id, set())
            for fp_str in fps:
                repo_keys.append(receipt_key(fp_str, rel_cwd, seg.canonical_cmd, seg.env_hash))
                repo_idents.add((fp_str, rel_cwd, cmd_hash, seg.env_hash))
        for repo_id, keys in keys_by_repo.items():
            invalidate_receipts(
                dir_fd,
                repo_id,
                list(dict.fromkeys(keys)),
                deadline=deadline,
                invalidated_identities=idents_by_repo.get(repo_id),
            )
    finally:
        os.close(dir_fd)


def _guard_impl(
    payload: dict, state_dir: Path, *, now: float | None = None, proc_env: Mapping[str, str] | None = None
) -> str | None:
    env = dict(os.environ) if proc_env is None else proc_env
    extracted = _extract_command_and_cwd(payload)
    if extracted is None:
        return None
    cmd, cwd, tool_use_id, session_id, is_bg = extracted
    if is_bg:
        return None
    segments = parse_test_command(cmd, cwd, proc_env=env)
    if not segments:
        return None

    ttl = _ttl_seconds(env)
    ttl_off = _ttl_disabled(ttl, segments)
    force = _is_force_env(env) or any(seg.force_rerun for seg in segments)
    now_ts = time.time() if now is None else now
    deadline = time.monotonic() + FINGERPRINT_DEADLINE_SECONDS
    resolved = _resolve_segments(segments, deadline=deadline)
    if resolved is None:
        return None

    # When TTL is disabled, avoid creating a new receipt store dir, but still write `.pending/` if a
    # store already exists so a failing `AGENTS_TEST_RECEIPT_TTL=0` run invalidates stale passes.
    dir_fd = _private_fs.open_private_dir(state_dir, RECEIPTS_SUBDIR, create=not ttl_off)
    if dir_fd is None:
        return None
    try:
        if not force and not ttl_off:
            matches: list[tuple[ParsedSegment, dict]] = []
            all_hit = True
            for seg, ident, fp, rel_cwd in resolved:
                seg_ttl = seg.ttl_override if seg.ttl_override is not None else ttl
                key = receipt_key(fp.fingerprint, rel_cwd, seg.canonical_cmd, seg.env_hash)
                rec = read_receipt(
                    dir_fd, ident.repo_id, key, now_ts, seg_ttl,
                    expected_fingerprint=fp.fingerprint, expected_rel_cwd=rel_cwd,
                    expected_canonical_cmd=seg.canonical_cmd, expected_env_hash=seg.env_hash,
                )
                if rec is None:
                    all_hit = False
                    break
                matches.append((seg, rec))
            if all_hit:
                log_paths = [state_dir / RECEIPTS_SUBDIR / f"{ident.repo_id}.jsonl" for _, ident, _, _ in resolved]
                return _format_deny(matches, log_paths, now_ts)

        # Persist exact pre-run segments & fingerprints keyed by `(session_id, tool_use_id)` so PostToolUse
        # survives post-`cd` cwd shifts and RTK rewrites while verifying no mid-run edits occurred.
        if tool_use_id:
            pending_payload = {
                "version": PENDING_VERSION,
                "segments": [
                    {
                        "repo_id": ident.repo_id,
                        "cwd": str(seg.cwd),
                        "rel_cwd": rel_cwd,
                        "runner": seg.runner,
                        "canonical_cmd": seg.canonical_cmd,
                        "env_hash": seg.env_hash,
                        "fp": fp.fingerprint,
                        "path_args": list(seg.path_args),
                        "ttl_disabled": ttl_off,
                    }
                    for seg, ident, fp, rel_cwd in resolved
                ],
            }
            save_pending(dir_fd, pending_key(tool_use_id, session_id=session_id), pending_payload)
        return None
    finally:
        os.close(dir_fd)


def guard(
    payload: dict, state_dir: Path, *, now: float | None = None, proc_env: Mapping[str, str] | None = None
) -> str | None:
    """Return a PreToolUse denial reason if all command segments already passed on this tree.

    When allowing an allowlisted run to execute, also records a `.pending/` snapshot keyed by
    `(session_id, tool_use_id)` so PostToolUse can detect mid-run edits, survive post-`cd` cwd
    shifts or RTK rewrites, and invalidate stale passes on failure.
    """
    try:
        return _guard_impl(payload, state_dir, now=now, proc_env=proc_env)
    except Exception:
        return None


def _record_impl(
    payload: dict,
    state_dir: Path,
    *,
    provider: str | None = None,
    now: float | None = None,
    proc_env: Mapping[str, str] | None = None,
) -> None:
    extracted = _extract_command_and_cwd(payload)
    if extracted is None:
        return
    cmd, cwd, tool_use_id, session_id, is_bg = extracted
    if is_bg:
        return
    env = dict(os.environ) if proc_env is None else proc_env
    now_ts = time.time() if now is None else now
    deadline = time.monotonic() + FINGERPRINT_DEADLINE_SECONDS

    # Consume any PreToolUse snapshot first so post-`cd` cwd shifts and RTK rewrites keep the exact pre-run segments.
    pend_entries = _consume_tool_pending(state_dir, tool_use_id, session_id) if tool_use_id else None
    status, summary = classify_completion(payload, provider=provider, deadline=deadline)

    if status == "unknown":
        return

    if status == "failed":
        if pend_entries is not None:
            entries = [(p.segment, p.repo_id, p.rel_cwd, p.fp) for p in pend_entries]
            _invalidate_failed(state_dir, entries, deadline=deadline)
            return
        segments = parse_test_command(cmd, cwd, proc_env=env)
        if not segments:
            return
        identities = _resolve_segment_identities(segments, deadline=deadline)
        if identities is not None:
            _invalidate_failed(
                state_dir,
                [(seg, ident.repo_id, rel_cwd, None) for seg, ident, rel_cwd in identities],
                deadline=deadline,
            )
        return

    # Passing run: fail closed without a validated PreToolUse snapshot or when TTL is disabled.
    ttl = _ttl_seconds(env)
    if pend_entries is None or ttl <= 0:
        return
    if any(p.ttl_disabled for p in pend_entries):
        return
    segments = [p.segment for p in pend_entries]
    resolved = _resolve_segments(segments, deadline=deadline)
    if resolved is None:
        return

    dir_fd = _private_fs.open_private_dir(state_dir, RECEIPTS_SUBDIR, create=True)
    if dir_fd is None:
        return
    try:
        by_repo: dict[str, list[tuple[str, dict]]] = {}
        for (seg, ident, fp, rel_cwd), pre in zip(resolved, pend_entries, strict=True):
            # Fail closed on any repo, cwd, or fingerprint drift between PreToolUse and PostToolUse.
            if ident.repo_id != pre.repo_id or rel_cwd != pre.rel_cwd or fp.fingerprint != pre.fp:
                continue
            key = receipt_key(fp.fingerprint, rel_cwd, seg.canonical_cmd, seg.env_hash)
            by_repo.setdefault(ident.repo_id, []).append((key, {
                "version": RECEIPT_VERSION,
                "at": now_ts,
                "head": fp.head_short,
                "fingerprint": fp.fingerprint,
                "rel_cwd": rel_cwd,
                "runner": seg.runner,
                "canonical_cmd": seg.canonical_cmd,
                "command": seg.canonical_cmd,
                "env_hash": seg.env_hash,
                "exit_code": 0,
                "summary": summary,
            }))
        retention = max(float(RETENTION_SECONDS), ttl)
        for repo_id, receipts in by_repo.items():
            write_repo_receipts_and_log(dir_fd, repo_id, receipts, now_ts, retention, deadline=deadline)
    finally:
        os.close(dir_fd)


def record(
    payload: dict,
    state_dir: Path,
    *,
    provider: str | None = None,
    now: float | None = None,
    proc_env: Mapping[str, str] | None = None,
) -> None:
    """Record a verified passing run into the per-repo receipt store, or invalidate cached receipts on explicit failure.

    Indeterminate/unknown completion payloads consume any pending marker without writing or wiping
    existing receipts.
    """
    try:
        _record_impl(payload, state_dir, provider=provider, now=now, proc_env=proc_env)
    except Exception:
        return


__all__ = [
    "ERROR_KEYS",
    "ParsedSegment",
    "RESPONSE_KEYS",
    "classify_completion",
    "guard",
    "parse_test_command",
    "record",
    "workspace_fingerprint",
]
