"""Bounded per-repo receipt JSON store, JSONL log, pending markers, and retention pruning."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterable, Sequence, Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import _private_fs
from _receipt_cmd import (
    DISALLOWED_CONTROL_RE,
    ENV_HASH_RE,
    KNOWN_RUNNERS,
    MAX_CANONICAL_CMD_CHARS,
    MAX_SEGMENTS,
    ParsedSegment,
    as_finite_non_negative,
    is_clean_single_line,
    is_safe_rel_path,
    reparse_canonical_cmd,
)
from _receipt_fp import FINGERPRINT_RE, HEX_OID_RE, REPO_ID_RE

RECEIPT_VERSION = 1
PENDING_VERSION = 1
RECEIPTS_SUBDIR = "test-receipts"
PENDING_SUBDIR = ".pending"
PRUNE_STAMP_NAME = ".prune.stamp"
PRUNE_LOCK_NAME = ".prune.lock"
DEFAULT_TTL_SECONDS = 24 * 3600
RETENTION_SECONDS = 7 * 86400
PRUNE_INTERVAL_SECONDS = 3600
PENDING_TTL_SECONDS = 3600
MAX_FUTURE_SKEW_SECONDS = 60
MAX_VALID_AT_SECONDS = 4_102_444_800.0  # 2100-01-01T00:00:00Z
STALE_TMP_SECONDS = 300
MAX_LOG_ENTRIES = 500
MAX_LOG_BYTES = 256 * 1024
MAX_RECEIPTS_PER_REPO = 500
MAX_RECEIPT_FILE_BYTES = 65536
MAX_PENDING_FILE_BYTES = 65536
MAX_SUMMARY_CHARS = 200
MAX_HEAD_CHARS = 64
LOCK_BUDGET_SECONDS = 0.5
PRUNE_LOCK_BUDGET_SECONDS = 0.05

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
KEY_RE = re.compile(r"^[0-9a-f]{32}$")
RECEIPT_ALLOWED_KEYS = frozenset({
    "version",
    "at",
    "head",
    "fingerprint",
    "rel_cwd",
    "runner",
    "canonical_cmd",
    "canonical_cmd_hash",
    "command",
    "env_hash",
    "exit_code",
    "summary",
})
PENDING_SEG_KEYS = frozenset({
    "repo_id",
    "cwd",
    "rel_cwd",
    "runner",
    "canonical_cmd",
    "env_hash",
    "fp",
    "path_args",
    "ttl_disabled",
})


@dataclass(frozen=True)
class PendingSegment:
    segment: ParsedSegment
    repo_id: str
    rel_cwd: str
    fp: str
    ttl_disabled: bool

    def __post_init__(self) -> None:
        if not isinstance(self.segment, ParsedSegment):
            raise ValueError("PendingSegment.segment must be a ParsedSegment")
        if not isinstance(self.repo_id, str) or not REPO_ID_RE.fullmatch(self.repo_id):
            raise ValueError("PendingSegment.repo_id must be 24 lowercase hex chars")
        if not isinstance(self.rel_cwd, str) or not (
            self.rel_cwd == "."
            or (is_clean_single_line(self.rel_cwd) and is_safe_rel_path(self.rel_cwd))
        ):
            raise ValueError("PendingSegment.rel_cwd must be '.' or a clean safe relative path")
        if not isinstance(self.fp, str) or not FINGERPRINT_RE.fullmatch(self.fp):
            raise ValueError("PendingSegment.fp must match (clean|dirty):<hex>")
        if not isinstance(self.ttl_disabled, bool):
            raise ValueError("PendingSegment.ttl_disabled must be a bool")


def sanitize_single_line(text: object, max_chars: int) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = "".join(
        ch if (ch.isprintable() and not DISALLOWED_CONTROL_RE.match(ch)) else " "
        for ch in text
    )
    return " ".join(cleaned.split())[:max_chars]


def canonical_cmd_hash(cmd: str) -> str | None:
    """Return SHA-256 hex digest of a valid UTF-8 command string, or None on lone surrogates."""
    if not isinstance(cmd, str):
        return None
    try:
        encoded = cmd.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None
    return hashlib.sha256(encoded).hexdigest()


def _strict_hash_key(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        if not isinstance(part, str):
            raise TypeError("hash key parts must be str")
        try:
            encoded = part.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError("hash key parts must be valid UTF-8") from exc
        h.update(encoded)
        h.update(b"\0")
    return h.hexdigest()[:32]


def receipt_key(fingerprint: str, rel_cwd: str, canonical_cmd: str, env_hash: str) -> str:
    return _strict_hash_key(fingerprint, rel_cwd, canonical_cmd, env_hash)


def pending_key(tool_use_id: str, *, session_id: str = "") -> str:
    if not isinstance(tool_use_id, str) or not tool_use_id.strip():
        raise ValueError("tool_use_id must be a non-empty string")
    if not isinstance(session_id, str):
        raise ValueError("session_id must be a str")
    return _strict_hash_key("pending-v2", session_id.strip(), tool_use_id.strip())


def _valid_rel_cwd(rel_cwd: object) -> bool:
    if not isinstance(rel_cwd, str) or not is_clean_single_line(rel_cwd, max_chars=4096):
        return False
    if rel_cwd == ".":
        return True
    if "\\" in rel_cwd or "//" in rel_cwd or rel_cwd.startswith("./") or rel_cwd.endswith("/"):
        return False
    return is_safe_rel_path(rel_cwd) and PurePosixPath(rel_cwd).as_posix() == rel_cwd


def _valid_repo_id(repo_id: object) -> bool:
    return isinstance(repo_id, str) and bool(REPO_ID_RE.fullmatch(repo_id))


def _valid_key(key: object) -> bool:
    return isinstance(key, str) and bool(KEY_RE.fullmatch(key))


def _valid_head(head: object) -> bool:
    if not isinstance(head, str):
        return False
    return head == "" or (is_clean_single_line(head, max_chars=MAX_HEAD_CHARS) and bool(HEX_OID_RE.fullmatch(head)))


def _canonical_matches_runner(runner: str, cmd: str) -> bool:
    rechecked = reparse_canonical_cmd(cmd)
    return rechecked is not None and rechecked.runner == runner and rechecked.canonical_cmd == cmd


def parse_pending_segments(data: object) -> list[PendingSegment] | None:
    """Validate a `.pending` PreToolUse snapshot and build typed `PendingSegment` records."""
    if not isinstance(data, dict) or set(data.keys()) != {"version", "segments"}:
        return None
    version = data.get("version")
    if type(version) is not int or version != PENDING_VERSION:
        return None
    raw_segs = data.get("segments")
    if not isinstance(raw_segs, list) or not (1 <= len(raw_segs) <= MAX_SEGMENTS):
        return None
    parsed: list[PendingSegment] = []
    for seg in raw_segs:
        if not isinstance(seg, dict) or set(seg.keys()) != PENDING_SEG_KEYS:
            return None
        repo_id = seg["repo_id"]
        cwd_str = seg["cwd"]
        rel_cwd = seg["rel_cwd"]
        fp_val = seg["fp"]
        path_args = seg["path_args"]
        ttl_disabled = seg["ttl_disabled"]
        if not _valid_repo_id(repo_id) or not _valid_rel_cwd(rel_cwd):
            return None
        if not is_clean_single_line(cwd_str, max_chars=4096):
            return None
        if not isinstance(fp_val, str) or not FINGERPRINT_RE.fullmatch(fp_val):
            return None
        if not isinstance(ttl_disabled, bool) or not isinstance(path_args, list):
            return None
        try:
            segment = ParsedSegment(
                runner=seg["runner"],
                canonical_cmd=seg["canonical_cmd"],
                cwd=Path(cwd_str),
                env_hash=seg["env_hash"],
                path_args=tuple(path_args),
            )
        except (TypeError, ValueError):
            return None
        parsed.append(PendingSegment(segment=segment, repo_id=repo_id, rel_cwd=rel_cwd, fp=fp_val, ttl_disabled=ttl_disabled))
    return parsed


def validate_pending_dict(data: object) -> dict | None:
    """Validate a `.pending` PreToolUse snapshot dict and return its canonical serializable dict, or None."""
    entries = parse_pending_segments(data)
    if entries is None:
        return None
    return {
        "version": PENDING_VERSION,
        "segments": [
            {
                "repo_id": entry.repo_id,
                "cwd": str(entry.segment.cwd),
                "rel_cwd": entry.rel_cwd,
                "runner": entry.segment.runner,
                "canonical_cmd": entry.segment.canonical_cmd,
                "env_hash": entry.segment.env_hash,
                "fp": entry.fp,
                "path_args": list(entry.segment.path_args),
                "ttl_disabled": entry.ttl_disabled,
            }
            for entry in entries
        ],
    }


def validate_receipt_dict(
    data: object,
    *,
    now: float | None = None,
    ttl: float | None = None,
    expected_fingerprint: str | None = None,
    expected_rel_cwd: str | None = None,
    expected_canonical_cmd: str | None = None,
    expected_env_hash: str | None = None,
) -> dict | None:
    """Validate receipt JSON schema and optional expected matchers; return dict or None."""
    if not isinstance(data, dict) or not set(data.keys()).issubset(RECEIPT_ALLOWED_KEYS):
        return None
    if (now is None) != (ttl is None):
        return None
    version, exit_code = data.get("version"), data.get("exit_code")
    if type(version) is not int or version != RECEIPT_VERSION:
        return None
    if type(exit_code) is not int or exit_code != 0:
        return None
    at_f = as_finite_non_negative(data.get("at"), max_val=MAX_VALID_AT_SECONDS)
    if at_f is None:
        return None
    if now is not None and ttl is not None:
        now_f = as_finite_non_negative(now)
        ttl_f = as_finite_non_negative(ttl)
        if now_f is None or ttl_f is None:
            return None
        if now_f - at_f > ttl_f or at_f > now_f + MAX_FUTURE_SKEW_SECONDS:
            return None
    for req, cap in (
        ("fingerprint", 128),
        ("rel_cwd", 4096),
        ("canonical_cmd", MAX_CANONICAL_CMD_CHARS),
        ("env_hash", 64),
        ("runner", 64),
        ("command", MAX_CANONICAL_CMD_CHARS),
    ):
        if not is_clean_single_line(data.get(req), max_chars=cap):
            return None
    if not _valid_rel_cwd(data["rel_cwd"]):
        return None
    if data["runner"] not in KNOWN_RUNNERS:
        return None
    if not FINGERPRINT_RE.fullmatch(data["fingerprint"]):
        return None
    if not ENV_HASH_RE.fullmatch(data["env_hash"]):
        return None
    if data["command"] != data["canonical_cmd"]:
        return None
    if "head" in data and not _valid_head(data["head"]):
        return None
    if "summary" in data and not is_clean_single_line(data["summary"], max_chars=MAX_SUMMARY_CHARS, allow_empty=True):
        return None

    rec_canon = data["canonical_cmd"]
    computed_hash = canonical_cmd_hash(rec_canon)
    if computed_hash is None:
        return None
    has_rec_hash = "canonical_cmd_hash" in data
    rec_hash = data.get("canonical_cmd_hash")
    if has_rec_hash:
        if not isinstance(rec_hash, str) or not SHA256_HEX_RE.fullmatch(rec_hash) or rec_hash != computed_hash:
            return None
    if not _canonical_matches_runner(data["runner"], rec_canon):
        return None

    if expected_fingerprint is not None and data["fingerprint"] != expected_fingerprint:
        return None
    if expected_rel_cwd is not None and data["rel_cwd"] != expected_rel_cwd:
        return None
    if expected_env_hash is not None and data["env_hash"] != expected_env_hash:
        return None
    if expected_canonical_cmd is not None:
        exp_hash = canonical_cmd_hash(expected_canonical_cmd)
        if exp_hash is None or rec_canon != expected_canonical_cmd:
            return None
        if has_rec_hash and rec_hash != exp_hash:
            return None
    return data


def bounded_receipt(receipt: dict) -> dict:
    """Validate receipt fields, attach `canonical_cmd_hash`, and enforce `validate_receipt_dict` and byte caps."""
    if not isinstance(receipt, dict):
        raise ValueError("receipt must be a dict")
    canon = receipt.get("canonical_cmd")
    if not is_clean_single_line(canon, max_chars=MAX_CANONICAL_CMD_CHARS):
        raise ValueError("canonical_cmd must be a bounded clean single-line string")
    assert isinstance(canon, str)
    canon_hash = canonical_cmd_hash(canon)
    if canon_hash is None:
        raise ValueError("canonical_cmd must be valid UTF-8")
    if "canonical_cmd_hash" in receipt and receipt["canonical_cmd_hash"] != canon_hash:
        raise ValueError("canonical_cmd_hash does not match canonical_cmd")

    out = dict(receipt)
    out["canonical_cmd_hash"] = canon_hash
    out.setdefault("head", "")
    out.setdefault("summary", "")
    if validate_receipt_dict(out) is None:
        raise ValueError("receipt failed schema validation")
    encoded_len = len(json.dumps(out, ensure_ascii=True).encode("utf-8")) + 1
    if encoded_len > MAX_RECEIPT_FILE_BYTES:
        raise ValueError("serialized receipt exceeds MAX_RECEIPT_FILE_BYTES")
    return out


def read_receipt(
    dir_fd: int,
    repo_id: str,
    key: str,
    now: float,
    ttl: float,
    *,
    expected_fingerprint: str | None = None,
    expected_rel_cwd: str | None = None,
    expected_canonical_cmd: str | None = None,
    expected_env_hash: str | None = None,
) -> dict | None:
    if not _valid_repo_id(repo_id) or not _valid_key(key):
        return None
    repo_fd = _private_fs.open_subdir(dir_fd, repo_id, create=False, tighten=False)
    if repo_fd is None:
        return None
    try:
        raw = _private_fs.read_reg_text(repo_fd, f"{key}.json", max_bytes=MAX_RECEIPT_FILE_BYTES)
    finally:
        os.close(repo_fd)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return validate_receipt_dict(
        data,
        now=now,
        ttl=ttl,
        expected_fingerprint=expected_fingerprint,
        expected_rel_cwd=expected_rel_cwd,
        expected_canonical_cmd=expected_canonical_cmd,
        expected_env_hash=expected_env_hash,
    )


def save_pending(dir_fd: int, key: str, data: dict) -> bool:
    """Validate and persist a short-lived PreToolUse snapshot marker so PostToolUse detects mid-run edits."""
    if not _valid_key(key):
        raise ValueError("pending key must be 32 lowercase hex chars")
    validated = validate_pending_dict(data)
    if validated is None:
        raise ValueError("pending marker failed schema validation")
    payload = json.dumps(validated, ensure_ascii=True) + "\n"
    if len(payload.encode("utf-8")) > MAX_PENDING_FILE_BYTES:
        raise ValueError("pending marker exceeds MAX_PENDING_FILE_BYTES")
    pend_fd = _private_fs.open_subdir(dir_fd, PENDING_SUBDIR, create=True)
    if pend_fd is None:
        return False
    try:
        return _private_fs.write_atomic_text(pend_fd, f"{key}.json", payload)
    finally:
        os.close(pend_fd)


def consume_pending(dir_fd: int, key: str) -> list[PendingSegment] | None:
    """Read, validate, and unlink a PreToolUse pending marker, returning typed `PendingSegment` records."""
    if not _valid_key(key):
        return None
    pend_fd = _private_fs.open_subdir(dir_fd, PENDING_SUBDIR, create=False, tighten=False)
    if pend_fd is None:
        return None
    name = f"{key}.json"
    try:
        raw = _private_fs.read_reg_text(pend_fd, name, max_bytes=MAX_PENDING_FILE_BYTES)
        _private_fs.safe_unlink(pend_fd, name)
        if raw is None:
            return None
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        return parse_pending_segments(obj)
    finally:
        os.close(pend_fd)


def _read_clean_jsonl(
    dir_fd: int,
    log_name: str,
    *,
    drop_identities: set[tuple[str, str, str, str]] | None = None,
) -> tuple[list[str], bool]:
    """Read and validate existing JSONL log lines, dropping corrupt/non-UTF-8/oversized/invalidated records."""
    existing = _private_fs.read_reg_bytes(dir_fd, log_name, max_bytes=MAX_LOG_BYTES * 2)
    if not existing:
        return [], False
    kept: list[str] = []
    changed = False
    for raw_bytes_ln in existing.splitlines():
        if not raw_bytes_ln.strip():
            continue
        try:
            raw_ln = raw_bytes_ln.decode("utf-8", errors="strict")
            parsed = json.loads(raw_ln)
        except (UnicodeDecodeError, ValueError, RecursionError):
            changed = True
            continue
        if validate_receipt_dict(parsed) is None:
            changed = True
            continue
        if drop_identities:
            cmd_hash = parsed.get("canonical_cmd_hash") or canonical_cmd_hash(parsed["canonical_cmd"])
            if cmd_hash is None or (parsed["fingerprint"], parsed["rel_cwd"], cmd_hash, parsed["env_hash"]) in drop_identities:
                changed = True
                continue
        encoded = json.dumps(parsed, ensure_ascii=True)
        if len(encoded.encode("utf-8")) + 1 > MAX_RECEIPT_FILE_BYTES:
            changed = True
            continue
        kept.append(encoded)
    return kept, changed


def invalidate_receipts(
    dir_fd: int,
    repo_id: str,
    keys: Iterable[str],
    *,
    deadline: float,
    invalidated_identities: AbstractSet[tuple[str, str, str, str]] | None = None,
) -> None:
    """Remove cached receipt JSONs atomically (even if the log lock is contended), then drop matching JSONL lines."""
    if not _valid_repo_id(repo_id):
        return
    valid_keys = [k for k in keys if _valid_key(k)]
    if not valid_keys and not invalidated_identities:
        return
    # Per-key JSON unlinks are atomic and do not need the repo log lock, so stale passes never survive lock contention.
    if valid_keys:
        repo_fd = _private_fs.open_subdir(dir_fd, repo_id, create=False, tighten=False)
        if repo_fd is not None:
            try:
                for key in valid_keys:
                    _private_fs.safe_unlink(repo_fd, f"{key}.json")
            finally:
                os.close(repo_fd)
    if not invalidated_identities:
        return
    lock_deadline = min(deadline, time.monotonic() + LOCK_BUDGET_SECONDS)
    with _private_fs.locked_dir_file(dir_fd, f"{repo_id}.lock", deadline=lock_deadline) as acquired:
        if not acquired:
            return
        log_name = f"{repo_id}.jsonl"
        kept, changed = _read_clean_jsonl(dir_fd, log_name, drop_identities=invalidated_identities)
        if changed:
            trimmed = trim_jsonl_lines(kept)
            _private_fs.write_atomic_text(dir_fd, log_name, "\n".join(trimmed) + ("\n" if trimmed else ""))


def trim_jsonl_lines(lines: Sequence[str]) -> list[str]:
    kept: list[str] = []
    total = 0
    for line in reversed(lines[-MAX_LOG_ENTRIES:]):
        encoded = len(line.encode("utf-8")) + 1
        if total + encoded > MAX_LOG_BYTES:
            break
        kept.append(line)
        total += encoded
    kept.reverse()
    return kept


def _prune_repo_dir(dir_fd: int, entry_name: str, now: float, cutoff: float, *, deadline: float) -> bool:
    """Prune expired receipts, expired `.pending/` markers, stale `.tmp` files, and cap repo entries to `MAX_RECEIPTS_PER_REPO`."""
    repo_fd = _private_fs.open_subdir(dir_fd, entry_name, create=False, tighten=False)
    if repo_fd is None:
        return True
    try:
        kept: list[tuple[float, str]] = []
        for fname in os.listdir(repo_fd):
            if time.monotonic() >= deadline:
                return False
            try:
                fst = os.lstat(fname, dir_fd=repo_fd)
            except OSError:
                continue
            if not stat.S_ISREG(fst.st_mode):
                continue
            is_pending = entry_name == PENDING_SUBDIR
            if fname.endswith(".tmp") and fst.st_mtime < now - STALE_TMP_SECONDS:
                _private_fs.safe_unlink(repo_fd, fname)
            elif fname.endswith(".json"):
                expire = (now - PENDING_TTL_SECONDS) if is_pending else cutoff
                if fst.st_mtime < expire:
                    _private_fs.safe_unlink(repo_fd, fname)
                else:
                    kept.append((fst.st_mtime, fname))
        if len(kept) > MAX_RECEIPTS_PER_REPO:
            kept.sort()
            for _, old_name in kept[: len(kept) - MAX_RECEIPTS_PER_REPO]:
                _private_fs.safe_unlink(repo_fd, old_name)
    except OSError:
        return True
    finally:
        os.close(repo_fd)
    return True


def maybe_prune_old(dir_fd: int, now: float, retention: float, *, deadline: float) -> None:
    """Prune expired receipts, logs, pending markers, and stale temp files; stamp only upon completion."""
    if time.monotonic() >= deadline:
        return

    def _should_skip_prune() -> bool:
        try:
            st = os.lstat(PRUNE_STAMP_NAME, dir_fd=dir_fd)
            return stat.S_ISREG(st.st_mode) and now - st.st_mtime < PRUNE_INTERVAL_SECONDS
        except FileNotFoundError:
            return False
        except OSError:
            return True

    if _should_skip_prune():
        return

    lock_deadline = min(deadline, time.monotonic() + PRUNE_LOCK_BUDGET_SECONDS)
    with _private_fs.locked_dir_file(dir_fd, PRUNE_LOCK_NAME, deadline=lock_deadline) as acquired:
        if not acquired or _should_skip_prune():
            return

        cutoff = now - retention
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError:
            return
        for entry_name in names:
            if time.monotonic() >= deadline:
                return
            if entry_name in (PRUNE_STAMP_NAME, PRUNE_LOCK_NAME):
                continue
            try:
                est = os.lstat(entry_name, dir_fd=dir_fd)
            except OSError:
                continue
            if stat.S_ISDIR(est.st_mode):
                if not _prune_repo_dir(dir_fd, entry_name, now, cutoff, deadline=deadline):
                    return
                if entry_name != PENDING_SUBDIR and est.st_mtime < cutoff:
                    try:
                        os.rmdir(entry_name, dir_fd=dir_fd)
                    except OSError:
                        pass
            elif stat.S_ISREG(est.st_mode):
                if (entry_name.endswith(".tmp") and est.st_mtime < now - STALE_TMP_SECONDS) or (
                    entry_name.endswith(".jsonl") and est.st_mtime < cutoff
                ):
                    _private_fs.safe_unlink(dir_fd, entry_name)

        if time.monotonic() < deadline:
            _private_fs.write_atomic_text(dir_fd, PRUNE_STAMP_NAME, f"{int(now)}\n")


def write_repo_receipts_and_log(
    dir_fd: int,
    repo_id: str,
    receipts: Iterable[tuple[str, dict]],
    now: float,
    retention: float,
    *,
    deadline: float,
) -> None:
    """Validate repo_id/keys/receipts, acquire repo lock, persist receipt JSONs and JSONL log, then run retention pruning."""
    if not _valid_repo_id(repo_id):
        raise ValueError("repo_id must be 24 lowercase hex chars")
    validated: list[tuple[str, dict]] = []
    for key, receipt in receipts:
        if not _valid_key(key):
            continue
        try:
            validated.append((key, bounded_receipt(receipt)))
        except ValueError:
            continue
    if not validated:
        return
    lock_deadline = min(deadline, time.monotonic() + LOCK_BUDGET_SECONDS)
    with _private_fs.locked_dir_file(dir_fd, f"{repo_id}.lock", deadline=lock_deadline) as acquired:
        if not acquired:
            return
        repo_fd = _private_fs.open_subdir(dir_fd, repo_id, create=True)
        if repo_fd is None:
            return
        written_entries: list[dict] = []
        try:
            for key, bounded in validated:
                if _private_fs.write_atomic_text(repo_fd, f"{key}.json", json.dumps(bounded, ensure_ascii=True) + "\n"):
                    written_entries.append(bounded)
        finally:
            os.close(repo_fd)
        if not written_entries:
            return
        log_name = f"{repo_id}.jsonl"
        clean_lines, _ = _read_clean_jsonl(dir_fd, log_name)
        clean_lines.extend(json.dumps(b, ensure_ascii=True) for b in written_entries)
        trimmed = trim_jsonl_lines(clean_lines)
        _private_fs.write_atomic_text(dir_fd, log_name, "\n".join(trimmed) + ("\n" if trimmed else ""))
    maybe_prune_old(dir_fd, now, retention, deadline=deadline)
