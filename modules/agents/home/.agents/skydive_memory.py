"""Skydive launcher wrapper and persistent-memory lifecycle helper under ~/.agents.

Keeps Skydive's client-hosted persistent memory store under `~/.agents/memory/skydive`
(gitignored by `~/.agents/.gitignore`) and exposes a versioned status/export/reset CLI
so external tooling never scrapes internal client state files directly.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from typing import Any, Iterator, Mapping

# abspath, not resolve(): arcus links this file into $HOME, and the shared tree is ~/.agents.
HERE = Path(os.path.abspath(__file__)).parent

SCHEMA_VERSION = 1
STATE_FORMAT = "skydive-v1-state"
EXPORT_VERSION = 1
STATE_FILE_NAME = "state.json"
LOCK_FILE_NAME = "state.lock"
ENV_MEMORY_DIR = "FREEFALL_MEMORY_DIR"
ENV_AGENTS_MEMORY_DIR = "AGENTS_MEMORY_DIR"
ENV_FREEFALL_BIN = "FREEFALL_BIN"
ENV_LAUNCH_GUARD = "_AGENT_SKYDIVE_LAUNCHING"
ACCOUNT_KEY_RE = re.compile(r"^[0-9a-f]{16}$")

U32_MAX = (1 << 32) - 1
U64_MAX = (1 << 64) - 1
I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1

SAFE_TASK_FIELDS = (
    "id",
    "title",
    "request",
    "source",
    "state",
    "hidden",
    "created",
    "activated",
    "changed",
    "deactivated",
    "last_accessed",
    "origin_item_id",
    "submission_id",
    "reason",
)


class SkydiveMemoryError(Exception):
    """Actionable configuration, lock, or storage error for Skydive memory."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_u32(value: Any) -> bool:
    return _is_int(value) and 0 <= value <= U32_MAX


def _is_u64(value: Any) -> bool:
    return _is_int(value) and 0 <= value <= U64_MAX


def _is_i64(value: Any) -> bool:
    return _is_int(value) and I64_MIN <= value <= I64_MAX


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _is_safe_export_scalar(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return True
    if _is_finite_number(value):
        return True
    return isinstance(value, str)


def memory_root(
    agents_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the Skydive persistent memory root directory."""
    environ = os.environ if env is None else env
    explicit = environ.get(ENV_MEMORY_DIR, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    shared_memory = environ.get(ENV_AGENTS_MEMORY_DIR, "").strip()
    if shared_memory:
        return Path(shared_memory).expanduser() / "skydive"
    root = HERE if agents_root is None else agents_root
    return root / "memory" / "skydive"


def _read_machine_provider(agents_root: Path) -> str | None:
    machine_path = agents_root / "machine.json"
    if not machine_path.is_file():
        return None
    try:
        data = json.loads(machine_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SkydiveMemoryError(f"Could not parse {machine_path}: {exc}") from exc
    if not isinstance(data, dict):
        return None
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return None
    for key in ("skydive", "freefall"):
        value = providers.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def find_executable(
    agents_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the Freefall/Skydive binary without exec-looping on our own wrapper."""
    environ = os.environ if env is None else env
    root = HERE if agents_root is None else agents_root
    wrappers: set[Path] = set()
    for name in ("agent-skydive", "skydive-memory"):
        candidate = root / "bin" / name
        if os.path.lexists(candidate):
            wrappers.add(candidate.resolve())

    def _validate(candidate: Path, source: str) -> Path:
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise SkydiveMemoryError(f"Configured Skydive binary ({source}) is not executable: {candidate}")
        if candidate.resolve() in wrappers:
            raise SkydiveMemoryError(f"Configured Skydive binary ({source}) points back to this wrapper: {candidate}")
        return candidate

    env_bin = environ.get(ENV_FREEFALL_BIN, "").strip()
    if env_bin:
        return _validate(Path(env_bin).expanduser(), ENV_FREEFALL_BIN)

    machine_bin = _read_machine_provider(root)
    if machine_bin:
        return _validate(Path(machine_bin).expanduser(), "machine.json")

    path_env = environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "freefall"
        if candidate.is_file() and os.access(candidate, os.X_OK) and candidate.resolve() not in wrappers:
            return candidate

    raise SkydiveMemoryError(
        "Could not find a `freefall` executable on PATH (or via FREEFALL_BIN / ~/.agents/machine.json)."
    )


def _open_root_fd_nofollow(root: Path) -> tuple[int, Path]:
    """Open `root` preserving `..` for kernel resolution and rejecting a symlink at the final component."""
    raw = str(root)
    stripped = raw.rstrip("/") or "/"
    display_root = Path(stripped)
    parent_str, sep, name = stripped.rpartition("/")
    if name and name not in (".", ".."):
        parent_path = (parent_str or "/") if sep else "."
        parent_fd = os.open(parent_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            root_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_fd,
            )
            return root_fd, display_root
        finally:
            os.close(parent_fd)
    return os.open(stripped, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC), display_root


@contextmanager
def _open_account_dirs(root: Path, account: str | None = None) -> Iterator[list[tuple[str, int, Path]]]:
    """Open non-symlink Skydive account directories anchored to `root` via dir_fd + O_NOFOLLOW."""
    if account is not None and not ACCOUNT_KEY_RE.fullmatch(account):
        raise SkydiveMemoryError(
            f"Invalid account key {account!r}: expected 16 lowercase hex characters"
        )
    try:
        root_fd, norm_root = _open_root_fd_nofollow(root)
    except FileNotFoundError:
        yield []
        return
    except NotADirectoryError as exc:
        raise SkydiveMemoryError(f"Skydive memory root is not a directory: {root}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkydiveMemoryError(f"Refusing to follow symlinked Skydive memory root: {root}") from exc
        raise SkydiveMemoryError(f"Could not open Skydive memory root {root}: {exc}") from exc

    opened: list[tuple[str, int, Path]] = []
    try:
        if account is not None:
            names = [account]
        else:
            with os.scandir(root_fd) as entries:
                names = sorted(
                    entry.name
                    for entry in entries
                    if ACCOUNT_KEY_RE.fullmatch(entry.name)
                    and not entry.is_symlink()
                    and entry.is_dir(follow_symlinks=False)
                )
        for name in names:
            try:
                dir_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=root_fd,
                )
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    if account is not None:
                        raise SkydiveMemoryError(
                            f"Refusing to follow symlinked or non-directory account store: {norm_root / name}"
                        ) from exc
                    continue
                raise SkydiveMemoryError(f"Could not open account store {norm_root / name}: {exc}") from exc
            opened.append((name, dir_fd, norm_root / name))
        yield opened
    finally:
        for _, dir_fd, _ in opened:
            os.close(dir_fd)
        os.close(root_fd)


def _reject_symlink_lock(account_fd: int, account_path: Path) -> None:
    lock_path = account_path / LOCK_FILE_NAME
    try:
        st = os.lstat(LOCK_FILE_NAME, dir_fd=account_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise SkydiveMemoryError(f"Refusing to follow symlinked lock file: {lock_path}")
    if not stat.S_ISREG(st.st_mode):
        raise SkydiveMemoryError(f"Refusing to use non-regular lock file: {lock_path}")


def _probe_locked_at(account_fd: int, account_path: Path) -> bool:
    """Observe whether `state.lock` holds a live FLOCK without acquiring any lock."""
    lock_path = account_path / LOCK_FILE_NAME
    try:
        st = os.lstat(LOCK_FILE_NAME, dir_fd=account_fd)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise SkydiveMemoryError(f"Refusing to follow symlinked lock file: {lock_path}")
    if not stat.S_ISREG(st.st_mode):
        raise SkydiveMemoryError(f"Refusing to inspect non-regular lock file: {lock_path}")

    target = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    try:
        lines = Path("/proc/locks").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        parts = line.split()
        if len(parts) >= 6 and parts[1] == "FLOCK" and parts[5] == target:
            return True
    return False


def _acquire_exclusive_lock_at(account_fd: int, account_path: Path) -> int:
    lock_path = account_path / LOCK_FILE_NAME
    try:
        os.fchmod(account_fd, 0o700)
        fd = os.open(
            LOCK_FILE_NAME,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=account_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkydiveMemoryError(f"Refusing to follow symlinked lock file: {lock_path}") from exc
        raise SkydiveMemoryError(f"Could not open lock file {lock_path}: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise SkydiveMemoryError(
            f"Stop Skydive before resetting its memory (active lock: {lock_path})."
        ) from exc
    except OSError:
        os.close(fd)
        raise
    return fd


def _validate_state_schema(data: Any, state_path: Path) -> dict[str, Any]:
    hint = f"(use `skydive-memory reset --account {state_path.parent.name} --all --yes` to delete a corrupt store)"
    if not isinstance(data, dict):
        raise SkydiveMemoryError(f"Corrupt Skydive memory store {state_path}: root must be an object {hint}")
    if not _is_u32(data.get("schema_version")) or data["schema_version"] != SCHEMA_VERSION:
        raise SkydiveMemoryError(f"Unsupported Skydive memory schema in {state_path} {hint}")
    if data.get("format") != STATE_FORMAT:
        raise SkydiveMemoryError(f"Unsupported Skydive memory format in {state_path} {hint}")
    if not _is_finite_number(data.get("updated_at")):
        raise SkydiveMemoryError(f"Invalid 'updated_at' in {state_path} {hint}")
    if not _is_u64(data.get("history_session_number")):
        raise SkydiveMemoryError(f"Invalid 'history_session_number' in {state_path} {hint}")
    if not _is_u32(data.get("retention_days")):
        raise SkydiveMemoryError(f"Invalid 'retention_days' in {state_path} {hint}")

    snapshot = data.get("snapshot")
    if not isinstance(snapshot, dict):
        raise SkydiveMemoryError(f"Missing snapshot object in {state_path} {hint}")
    if not _is_u32(snapshot.get("version")) or snapshot["version"] != SCHEMA_VERSION:
        raise SkydiveMemoryError(f"Unsupported snapshot.version in {state_path} {hint}")
    if not _is_u64(snapshot.get("revision")):
        raise SkydiveMemoryError(f"Invalid snapshot.revision in {state_path} {hint}")
    if "last_update_id" in snapshot and snapshot["last_update_id"] is not None and not isinstance(
        snapshot["last_update_id"], str
    ):
        raise SkydiveMemoryError(f"Invalid snapshot.last_update_id in {state_path} {hint}")
    if not _is_i64(snapshot.get("next_task_id")):
        raise SkydiveMemoryError(f"Invalid snapshot.next_task_id in {state_path} {hint}")
    for key in ("tasks", "files", "items"):
        entries = snapshot.get(key)
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise SkydiveMemoryError(
                f"Invalid snapshot.{key} list in {state_path}: expected array of objects {hint}"
            )
    for task in snapshot["tasks"]:
        if (
            not _is_i64(task.get("id"))
            or not isinstance(task.get("state"), str)
            or not _is_finite_number(task.get("created"))
            or (task.get("last_accessed") is not None and not _is_finite_number(task.get("last_accessed")))
        ):
            raise SkydiveMemoryError(
                f"Invalid task entry in {state_path}: missing required v1 fields (id, state, created) {hint}"
            )
    for entry in snapshot["files"]:
        owner = entry.get("owner_task_id")
        ref_tasks = entry.get("referenced_task_ids", [])
        ref_items = entry.get("referenced_item_ids", [])
        if (
            not isinstance(entry.get("id"), str)
            or (owner is not None and not _is_i64(owner))
            or not _is_u64(entry.get("revision"))
            or not isinstance(entry.get("ciphertext"), str)
            or not isinstance(ref_tasks, list)
            or not all(_is_i64(t) for t in ref_tasks)
            or not isinstance(ref_items, list)
            or not all(isinstance(i, str) for i in ref_items)
        ):
            raise SkydiveMemoryError(
                f"Invalid file entry in {state_path}: missing required v1 fields {hint}"
            )
    for item in snapshot["items"]:
        task_ids = item.get("task_ids", [])
        if (
            not isinstance(item.get("id"), str)
            or not isinstance(item.get("kind"), str)
            or not _is_finite_number(item.get("created"))
            or not _is_finite_number(item.get("expires_at"))
            or not _is_u64(item.get("revision"))
            or not isinstance(task_ids, list)
            or not all(_is_i64(t) for t in task_ids)
        ):
            raise SkydiveMemoryError(
                f"Invalid history item entry in {state_path}: missing required v1 fields {hint}"
            )
    if "applied_updates" in data:
        applied = data["applied_updates"]
        if not isinstance(applied, list) or not all(
            isinstance(u, dict)
            and isinstance(u.get("update_id"), str)
            and _is_u64(u.get("revision"))
            for u in applied
        ):
            raise SkydiveMemoryError(f"Invalid applied_updates in {state_path} {hint}")
    return data


def _load_state_at(account_fd: int, account_path: Path) -> tuple[dict[str, Any], int] | None:
    state_path = account_path / STATE_FILE_NAME
    try:
        fd = os.open(
            STATE_FILE_NAME,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=account_fd,
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkydiveMemoryError(f"Refusing to follow symlinked state file: {state_path}") from exc
        raise SkydiveMemoryError(f"Could not open {state_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SkydiveMemoryError(f"Refusing to read non-regular state file: {state_path}")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            data = json.load(stream)
    except (OSError, ValueError) as exc:
        raise SkydiveMemoryError(f"Could not read {state_path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    return _validate_state_schema(data, state_path), st.st_size


def _reject_symlink_state(account_fd: int, account_path: Path) -> bool:
    """Return True if state.json exists as a regular file, False if absent; raise on symlink."""
    state_path = account_path / STATE_FILE_NAME
    try:
        st = os.lstat(STATE_FILE_NAME, dir_fd=account_fd)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise SkydiveMemoryError(f"Refusing to modify symlinked state file: {state_path}")
    if not stat.S_ISREG(st.st_mode):
        raise SkydiveMemoryError(f"Refusing to modify non-regular state file: {state_path}")
    return True


def _has_temp_snapshots(account_fd: int) -> bool:
    with os.scandir(account_fd) as entries:
        for entry in entries:
            if (
                entry.name.startswith(".state.")
                and entry.name.endswith(".tmp")
                and not entry.is_symlink()
                and entry.is_file(follow_symlinks=False)
            ):
                return True
    return False


def _serialize_state(data: dict[str, Any], state_path: Path) -> bytes:
    try:
        return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise SkydiveMemoryError(f"Could not serialize {state_path} as UTF-8 JSON: {exc}") from exc


def _write_state_bytes_atomic_at(account_fd: int, account_path: Path, payload: bytes) -> None:
    _reject_symlink_state(account_fd, account_path)
    os.fchmod(account_fd, 0o700)
    tmp_name = f".state.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=account_fd,
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, STATE_FILE_NAME, src_dir_fd=account_fd, dst_dir_fd=account_fd)
        os.fsync(account_fd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=account_fd)
        except FileNotFoundError:
            pass
        raise


def summarize_store(root: Path, account: str | None = None) -> dict[str, Any]:
    """Return a non-secret status summary for all (or one) account store."""
    accounts: list[dict[str, Any]] = []
    with _open_account_dirs(root, account) as dirs:
        for name, account_fd, account_path in dirs:
            loaded = _load_state_at(account_fd, account_path)
            if loaded is None:
                continue
            state, size_bytes = loaded
            snap = state["snapshot"]
            files = snap["files"]
            tasks = snap["tasks"]
            items = snap["items"]
            permanent_files = sum(1 for f in files if f.get("owner_task_id") is None)
            task_files = len(files) - permanent_files
            active_tasks = sum(1 for t in tasks if t.get("state") != "done")
            plaintext_items = sum(1 for i in items if i.get("kind") == "user_text")
            accounts.append(
                {
                    "account_key": name,
                    "state_path": str(account_path / STATE_FILE_NAME),
                    "locked": _probe_locked_at(account_fd, account_path),
                    "schema_version": state["schema_version"],
                    "format": state["format"],
                    "revision": snap["revision"],
                    "history_session_number": state["history_session_number"],
                    "updated_at": state["updated_at"],
                    "permanent_files": permanent_files,
                    "task_files": task_files,
                    "tasks": len(tasks),
                    "active_tasks": active_tasks,
                    "plaintext_items": plaintext_items,
                    "sealed_items": len(items) - plaintext_items,
                    "size_bytes": size_bytes,
                }
            )
    return {
        "memory_root": str(root),
        "exists": root.is_dir(),
        "opaque_files_sealed_by": "openai-skydive",
        "accounts": accounts,
    }


def export_store(root: Path, account: str | None = None) -> dict[str, Any]:
    """Export allowlisted plaintext tasks/user utterances and opaque file inventory without ciphertexts."""
    exported_accounts: list[dict[str, Any]] = []
    with _open_account_dirs(root, account) as dirs:
        for name, account_fd, account_path in dirs:
            _reject_symlink_lock(account_fd, account_path)
            loaded = _load_state_at(account_fd, account_path)
            if loaded is None:
                continue
            state, _ = loaded
            snap = state["snapshot"]

            tasks = [
                {
                    key: task[key]
                    for key in SAFE_TASK_FIELDS
                    if key in task and _is_safe_export_scalar(task[key])
                }
                for task in snap["tasks"]
            ]
            user_items = []
            for item in snap["items"]:
                if item.get("kind") != "user_text":
                    continue
                text = item.get("text", "")
                if not isinstance(text, str):
                    text = ""
                item_id = item.get("id")
                raw_task_ids = item.get("task_ids")
                task_ids = [tid for tid in raw_task_ids if _is_int(tid)] if isinstance(raw_task_ids, list) else []
                user_items.append(
                    {
                        "id": item_id if isinstance(item_id, str) else None,
                        "kind": "user_text",
                        "task_ids": task_ids,
                        "created": item.get("created") if _is_finite_number(item.get("created")) else None,
                        "expires_at": item.get("expires_at") if _is_finite_number(item.get("expires_at")) else None,
                        "revision": item.get("revision") if _is_int(item.get("revision")) else None,
                        "text": text,
                    }
                )
            files = []
            for f in snap["files"]:
                cipher = f.get("ciphertext", "")
                cipher_bytes = len(cipher.encode("utf-8")) if isinstance(cipher, str) else 0
                file_id = f.get("id")
                raw_ref_tasks = f.get("referenced_task_ids")
                ref_tasks = [t for t in raw_ref_tasks if _is_int(t)] if isinstance(raw_ref_tasks, list) else []
                raw_ref_items = f.get("referenced_item_ids")
                ref_items = (
                    [i for i in raw_ref_items if isinstance(i, str)] if isinstance(raw_ref_items, list) else []
                )
                files.append(
                    {
                        "id": file_id if isinstance(file_id, str) else None,
                        "owner_task_id": f.get("owner_task_id") if _is_int(f.get("owner_task_id")) else None,
                        "scope": "permanent" if f.get("owner_task_id") is None else "task",
                        "revision": f.get("revision") if _is_int(f.get("revision")) else None,
                        "referenced_task_ids": ref_tasks,
                        "referenced_item_ids": ref_items,
                        "ciphertext_bytes": cipher_bytes,
                    }
                )
            exported_accounts.append(
                {
                    "account_key": name,
                    "revision": snap["revision"],
                    "history_session_number": state["history_session_number"],
                    "retention_days": state["retention_days"],
                    "updated_at": state["updated_at"],
                    "tasks": tasks,
                    "user_items": user_items,
                    "files": files,
                }
            )
    return {
        "export_version": EXPORT_VERSION,
        "source": "skydive-v1",
        "opaque_files_sealed_by": "openai-skydive",
        "memory_root": str(root),
        "accounts": exported_accounts,
    }


def reset_store(
    root: Path,
    account: str | None = None,
    *,
    wipe_all: bool = False,
) -> list[str]:
    """Clear shared permanent memory, completed tasks, and history items (or wipe all state)."""
    touched: list[str] = []
    with _open_account_dirs(root, account) as dirs:
        locked: list[tuple[str, int, Path, int, bytes | None]] = []
        try:
            # Phase 1: lock, validate, and pre-serialize every selected store before mutating any file.
            for name, account_fd, account_path in dirs:
                has_state = _reject_symlink_state(account_fd, account_path)
                has_temps = wipe_all and _has_temp_snapshots(account_fd)
                if not has_state and not has_temps:
                    continue
                lock_fd = _acquire_exclusive_lock_at(account_fd, account_path)
                try:
                    has_state = _reject_symlink_state(account_fd, account_path)
                    has_temps = wipe_all and _has_temp_snapshots(account_fd)
                    if not has_state and not has_temps:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        os.close(lock_fd)
                        continue
                    if wipe_all:
                        if has_state and account is None:
                            _load_state_at(account_fd, account_path)
                        locked.append((name, account_fd, account_path, lock_fd, None))
                        continue

                    loaded = _load_state_at(account_fd, account_path)
                    if loaded is None:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        os.close(lock_fd)
                        continue
                    state, _ = loaded
                    snap = state["snapshot"]
                    kept_tasks = [t for t in snap["tasks"] if t.get("state") != "done"]
                    kept_task_ids = {t["id"] for t in kept_tasks}
                    kept_files = []
                    for entry in snap["files"]:
                        owner_id = entry.get("owner_task_id")
                        if _is_i64(owner_id) and owner_id in kept_task_ids:
                            cleaned = dict(entry)
                            cleaned.pop("referenced_item_ids", None)
                            if isinstance(cleaned.get("referenced_task_ids"), list):
                                cleaned["referenced_task_ids"] = [
                                    tid for tid in cleaned["referenced_task_ids"] if tid in kept_task_ids
                                ]
                            kept_files.append(cleaned)
                    # Preserve monotonic next_task_id so task IDs are never recycled, clamping to i64::MAX.
                    next_task_id = snap["next_task_id"]
                    if kept_tasks:
                        max_kept_id = max(t["id"] for t in kept_tasks)
                        bumped = min(max_kept_id + 1, I64_MAX)
                        next_task_id = max(next_task_id, bumped)
                        max_file_rev = max((f["revision"] for f in kept_files), default=0)
                        snap["revision"] = max(snap["revision"], max_file_rev)
                    else:
                        snap["revision"] = 0
                    snap.pop("last_update_id", None)
                    snap["next_task_id"] = next_task_id
                    snap["tasks"] = kept_tasks
                    snap["files"] = kept_files
                    snap["items"] = []
                    state.pop("applied_updates", None)
                    state["updated_at"] = time.time()
                    state_path = account_path / STATE_FILE_NAME
                    _validate_state_schema(state, state_path)
                    payload = _serialize_state(state, state_path)
                    locked.append((name, account_fd, account_path, lock_fd, payload))
                except BaseException:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(lock_fd)
                    raise

            # Phase 2: commit every prepared deletion or atomic state replacement.
            for name, account_fd, account_path, _, payload in locked:
                if wipe_all:
                    if _reject_symlink_state(account_fd, account_path):
                        os.unlink(STATE_FILE_NAME, dir_fd=account_fd)
                    with os.scandir(account_fd) as entries:
                        for entry in entries:
                            if (
                                entry.name.startswith(".state.")
                                and entry.name.endswith(".tmp")
                                and not entry.is_symlink()
                                and entry.is_file(follow_symlinks=False)
                            ):
                                try:
                                    os.unlink(entry.name, dir_fd=account_fd)
                                except FileNotFoundError:
                                    pass
                    os.fsync(account_fd)
                else:
                    assert payload is not None
                    _write_state_bytes_atomic_at(account_fd, account_path, payload)
                touched.append(name)
        finally:
            for _, _, _, lock_fd, _ in locked:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
    return touched


def cmd_launch(extra_args: list[str]) -> int:
    if os.environ.get(ENV_LAUNCH_GUARD):
        raise SkydiveMemoryError(
            "Recursive Skydive launcher invocation detected; check FREEFALL_BIN and PATH."
        )
    exe = find_executable()
    root = memory_root()
    env = dict(os.environ)
    # Pass resolved memory root without creating it here so Freefall can honor --no-memory
    # or a CLI --memory-dir override before touching the filesystem.
    env[ENV_MEMORY_DIR] = str(root)
    env[ENV_LAUNCH_GUARD] = "1"
    os.execve(str(exe), [str(exe), *extra_args], env)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "launch":
        try:
            return cmd_launch(args[1:])
        except SkydiveMemoryError as exc:
            print(f"skydive-memory: {exc}", file=sys.stderr)
            return 1

    parser = argparse.ArgumentParser(
        prog="skydive-memory",
        description="Inspect, export, or reset Skydive's client-hosted persistent memory under ~/.agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("path", help="Print the resolved Skydive memory directory.")

    p_status = sub.add_parser("status", help="Show stored Skydive memory revisions and item counts.")
    p_status.add_argument("--account", help="Filter to a single account hash key.")
    p_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    p_export = sub.add_parser(
        "export",
        help="Export plaintext tasks, user utterances, and opaque file inventory as JSON.",
    )
    p_export.add_argument("--account", help="Filter to a single account hash key.")

    p_reset = sub.add_parser(
        "reset",
        help="Clear permanent memory, completed tasks, and session history (or --all to delete state files).",
    )
    p_reset.add_argument("--account", help="Reset a single account hash key.")
    p_reset.add_argument("--all", action="store_true", dest="wipe_all", help="Delete state.json completely.")
    p_reset.add_argument("--yes", action="store_true", help="Confirm destructive reset.")

    parsed = parser.parse_args(args)
    root = memory_root()

    try:
        if parsed.command == "path":
            print(root)
            return 0
        if parsed.command == "status":
            summary = summarize_store(root, parsed.account)
            if parsed.json:
                print(json.dumps(summary, indent=2))
            else:
                print(f"Memory root: {summary['memory_root']}")
                if not summary["accounts"]:
                    print("No Skydive memory stores recorded yet.")
                for entry in summary["accounts"]:
                    lock_note = " [ACTIVE LOCK]" if entry["locked"] else ""
                    print(
                        f"- {entry['account_key']}{lock_note}: rev={entry['revision']} "
                        f"sessions={entry['history_session_number']} "
                        f"permanent_files={entry['permanent_files']} "
                        f"tasks={entry['tasks']} (active={entry['active_tasks']}) "
                        f"user_items={entry['plaintext_items']} sealed_items={entry['sealed_items']}"
                    )
            return 0
        if parsed.command == "export":
            print(json.dumps(export_store(root, parsed.account), indent=2, ensure_ascii=False))
            return 0
        if parsed.command == "reset":
            if not parsed.yes:
                print("Refusing to reset Skydive memory without --yes.", file=sys.stderr)
                return 2
            touched = reset_store(root, parsed.account, wipe_all=parsed.wipe_all)
            if touched:
                mode = "deleted" if parsed.wipe_all else "reset"
                print(f"{mode.capitalize()} Skydive memory for: {', '.join(touched)}")
            else:
                print("No matching Skydive memory stores to reset.")
            return 0
    except SkydiveMemoryError as exc:
        print(f"skydive-memory: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
