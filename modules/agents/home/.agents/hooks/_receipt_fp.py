"""Git working-tree fingerprinting for receipt_guard (filter/hook/fsmonitor/lazy-fetch/submodule safe)."""

from __future__ import annotations

import hashlib
import os
import re
import select
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import _private_fs

FINGERPRINT_DEADLINE_SECONDS = 3.5
MAX_STATUS_BYTES = 16 * 1024 * 1024
MAX_DIFF_HASH_BYTES = 16 * 1024 * 1024
MAX_GITLINK_STREAM_BYTES = 256 * 1024 * 1024
MAX_CONFIG_READ_BYTES = 1024 * 1024
MAX_WT_FILE_HASH_BYTES = 2 * 1024 * 1024
MAX_UNTRACKED_FILES_HASHED = 200
MAX_TOTAL_UNTRACKED_HASH_BYTES = 8 * 1024 * 1024
MAX_TRACKED_WT_FILES_HASHED = 200
MAX_TOTAL_TRACKED_WT_BYTES = 8 * 1024 * 1024
MAX_NESTED_DEPTH = 4
MAX_IGNORE_CANDIDATES = 512
MAX_SYMLINK_HOPS = 40
MAX_PATH_DEPTH = 64
MAX_GO_WILDCARD_SCAN = 200
MAX_JS_IGNORED_SCAN = 200
EOL_PATHSPEC_BATCH = 500
STREAM_CHUNK_BYTES = 65536

# Unanchored so `[core] [filter "x"]`, `[hook "x"]`, `autocrlf`, and UTF-8 BOM headers trigger config inspection.
GIT_CONFIG_INTEREST_RE = re.compile(rb"(?i)(?:\[\s*(?:filter|hook|include|includeif)\b|\bautocrlf\b)")
NEUTRALIZE_KEY_RE = re.compile(
    rb"^(?:filter\..*\.(?:clean|smudge|process|required)|hook\..*\.(?:command|event))$",
    re.I,
)
REPO_ID_RE = re.compile(r"^[0-9a-f]{24}$")
HEX_OID_RE = re.compile(r"^[0-9a-f]{7,64}$")
FINGERPRINT_RE = re.compile(r"^(?:clean|dirty):[0-9a-f]{7,64}$")
_JS_FILTER_RUNNERS = frozenset({"bun-test", "vitest", "jest"})
_JS_REGEX_META_CHARS = frozenset("*+?()[]|^$\\")
_JS_SKIP_IGNORED_DIRS = frozenset({
    "node_modules/", ".git/", "target/", ".venv/", "venv/", "__pycache__/",
})
_FALSE_CONFIG_VALUES = frozenset({b"", b"false", b"0", b"no", b"off"})


def _is_normalized_abs_path(val: object) -> bool:
    return isinstance(val, Path) and val.is_absolute() and ".." not in val.parts


@dataclass(frozen=True)
class RepoIdentity:
    repo_id: str
    toplevel: Path
    common_dir: Path
    git_dir: Path
    head_sha: str
    tree_oid: str

    def __post_init__(self) -> None:
        if not isinstance(self.repo_id, str) or not REPO_ID_RE.fullmatch(self.repo_id):
            raise ValueError("RepoIdentity.repo_id must be 24 lowercase hex chars")
        for attr in ("toplevel", "common_dir", "git_dir"):
            if not _is_normalized_abs_path(getattr(self, attr)):
                raise ValueError(f"RepoIdentity.{attr} must be a normalized absolute Path")
        for attr in ("head_sha", "tree_oid"):
            val = getattr(self, attr)
            if not isinstance(val, str) or not HEX_OID_RE.fullmatch(val):
                raise ValueError(f"RepoIdentity.{attr} must be a lowercase hex OID")


@dataclass(frozen=True)
class Fingerprint:
    repo_id: str
    toplevel: Path
    head_short: str
    fingerprint: str

    def __post_init__(self) -> None:
        if not isinstance(self.repo_id, str) or not REPO_ID_RE.fullmatch(self.repo_id):
            raise ValueError("Fingerprint.repo_id must be 24 lowercase hex chars")
        if not _is_normalized_abs_path(self.toplevel):
            raise ValueError("Fingerprint.toplevel must be a normalized absolute Path")
        if not isinstance(self.head_short, str) or not HEX_OID_RE.fullmatch(self.head_short):
            raise ValueError("Fingerprint.head_short must be a lowercase hex prefix")
        if not isinstance(self.fingerprint, str) or not FINGERPRINT_RE.fullmatch(self.fingerprint):
            raise ValueError("Fingerprint.fingerprint must match (clean|dirty):<hex>")


def git_env(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_ATTR_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        LC_ALL="C",
    )
    if extra_env:
        env.update(extra_env)
    return env


def git_stream(
    args: Sequence[str],
    cwd: Path,
    sink: Callable[[bytes], object],
    *,
    deadline: float,
    max_bytes: int,
    extra_env: Mapping[str, str] | None = None,
    stdin_bytes: bytes | None = None,
) -> int | None:
    """Run git streaming stdout into `sink` (and non-blocking stdin if supplied) under `deadline` and `max_bytes`."""
    if time.monotonic() >= deadline:
        return None
    cmd = [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.attributesfile=/dev/null",
        "-c", "diff.autoRefreshIndex=false",
        "-c", "core.fileMode=true",
        "-c", "core.trustctime=true",
        "-c", "core.checkStat=default",
        "-c", "core.ignoreCase=false",
        "-c", "core.symlinks=true",
        *args,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=git_env(extra_env),
            start_new_session=True,
        )
    except OSError:
        return None
    assert proc.stdout is not None
    total = 0
    in_fd = -1

    def _kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass

    def _close_stdin() -> None:
        nonlocal in_fd
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
            in_fd = -1

    try:
        out_fd = proc.stdout.fileno()
        os.set_blocking(out_fd, False)
        in_view = memoryview(stdin_bytes) if stdin_bytes is not None else memoryview(b"")
        if stdin_bytes is not None:
            assert proc.stdin is not None
            in_fd = proc.stdin.fileno()
            os.set_blocking(in_fd, False)
            if not in_view:
                _close_stdin()
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                _kill_group()
                return None
            wlist = [in_fd] if in_fd >= 0 else []
            ready_r, ready_w, _ = select.select([out_fd], wlist, [], min(rem, 0.2))
            if in_fd >= 0 and in_fd in ready_w:
                try:
                    written = os.write(in_fd, in_view[:STREAM_CHUNK_BYTES])
                    if written > 0:
                        in_view = in_view[written:]
                    if not in_view:
                        _close_stdin()
                except BlockingIOError:
                    pass
                except OSError:
                    _close_stdin()
            if not ready_r:
                if proc.poll() is not None and in_fd < 0:
                    while True:
                        try:
                            tail_chunk = os.read(out_fd, STREAM_CHUNK_BYTES)
                        except BlockingIOError:
                            break
                        if not tail_chunk:
                            break
                        total += len(tail_chunk)
                        if total > max_bytes:
                            _kill_group()
                            return None
                        sink(tail_chunk)
                    break
                continue
            try:
                chunk = os.read(out_fd, STREAM_CHUNK_BYTES)
            except BlockingIOError:
                continue
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                _kill_group()
                return None
            sink(chunk)
        _close_stdin()
        return proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except (OSError, subprocess.SubprocessError):
        _kill_group()
        return None
    except BaseException:
        _kill_group()
        raise
    finally:
        _close_stdin()
        try:
            proc.stdout.close()
        except OSError:
            pass


def git_read_bounded(
    args: Sequence[str],
    cwd: Path,
    *,
    deadline: float,
    max_bytes: int,
    extra_env: Mapping[str, str] | None = None,
    allowed_codes: tuple[int, ...] = (0,),
    stdin_bytes: bytes | None = None,
) -> tuple[int, bytes] | None:
    buf = bytearray()
    rc = git_stream(args, cwd, buf.extend, deadline=deadline, max_bytes=max_bytes, extra_env=extra_env, stdin_bytes=stdin_bytes)
    return (rc, bytes(buf)) if (rc is not None and rc in allowed_codes) else None


def git_config_guard(toplevel: Path, common_dir: Path, git_dir: Path, *, deadline: float) -> tuple[dict[str, str], bool] | None:
    """Return `(filter_and_hook_overrides, autocrlf_active)` for repo/worktree config, or None on error."""
    needs_query = False
    for cfg_path in (common_dir / "config", git_dir / "config.worktree"):
        try:
            os.lstat(cfg_path)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        raw = _private_fs.read_reg_bytes_path(cfg_path, max_bytes=MAX_CONFIG_READ_BYTES, deadline=deadline)
        if raw is None:
            return None
        if GIT_CONFIG_INTEREST_RE.search(raw):
            needs_query = True
            break
    if not needs_query:
        return {}, False
    # List all config entries without regex matching so non-UTF-8 subsection names (e.g. byte 0xff) are never skipped.
    res = git_read_bounded(
        ["config", "-z", "--list"],
        toplevel, deadline=deadline, max_bytes=MAX_CONFIG_READ_BYTES, allowed_codes=(0, 1),
    )
    if res is None:
        return None
    if res[0] == 1:
        return {}, False
    keys_set: set[bytes] = set()
    autocrlf_active = False
    for entry in res[1].split(b"\0"):
        if not entry:
            continue
        key_bytes, sep, val_bytes = entry.partition(b"\n")
        if NEUTRALIZE_KEY_RE.match(key_bytes):
            keys_set.add(key_bytes)
        if key_bytes.lower() == b"core.autocrlf":
            autocrlf_active = (not sep) or (val_bytes.strip().lower() not in _FALSE_CONFIG_VALUES)
    if not keys_set:
        return {}, autocrlf_active
    overrides: dict[str, str] = {"GIT_CONFIG_COUNT": str(len(keys_set))}
    for idx, key_bytes in enumerate(sorted(keys_set)):
        overrides[f"GIT_CONFIG_KEY_{idx}"] = key_bytes.decode("utf-8", errors="surrogateescape")
        overrides[f"GIT_CONFIG_VALUE_{idx}"] = "false" if key_bytes.lower().endswith(b".required") else ""
    return overrides, autocrlf_active


def repo_identity(cwd: Path, *, deadline: float) -> RepoIdentity | None:
    if not cwd.is_dir():
        return None
    res = git_read_bounded(
        ["rev-parse", "--show-toplevel", "--git-common-dir", "--git-dir", "HEAD", "HEAD^{tree}"],
        cwd, deadline=deadline, max_bytes=STREAM_CHUNK_BYTES,
    )
    if res is None:
        return None
    lines = res[1].decode("utf-8", errors="surrogateescape").rstrip("\n").split("\n")
    if len(lines) != 5:
        return None
    toplevel = Path(lines[0]).resolve()
    common_raw, git_raw = Path(lines[1]), Path(lines[2])
    common_dir = (common_raw if common_raw.is_absolute() else cwd / common_raw).resolve()
    git_dir = (git_raw if git_raw.is_absolute() else cwd / git_raw).resolve()
    repo_id = hashlib.sha256(str(common_dir).encode("utf-8", errors="surrogateescape")).hexdigest()[:24]
    try:
        return RepoIdentity(repo_id, toplevel, common_dir, git_dir, lines[3].strip().lower(), lines[4].strip().lower())
    except ValueError:
        return None


def _stream_git_nul_records(
    args: list[str],
    toplevel: Path,
    on_record: Callable[[bytes], None],
    *,
    deadline: float,
    max_bytes: int = MAX_GITLINK_STREAM_BYTES,
    extra_env: dict[str, str] | None = None,
    stdin_bytes: bytes | None = None,
) -> bool:
    """Stream a NUL-delimited git command in O(64 KiB) memory, invoking `on_record` per record."""
    carry = bytearray()

    def _on_chunk(chunk: bytes) -> None:
        carry.extend(chunk)
        start = 0
        while True:
            nul = carry.find(0, start)
            if nul == -1:
                break
            on_record(bytes(carry[start:nul]))
            start = nul + 1
        if start:
            del carry[:start]

    return (
        git_stream(
            args, toplevel, _on_chunk,
            deadline=deadline, max_bytes=max_bytes, extra_env=extra_env, stdin_bytes=stdin_bytes,
        )
        == 0
    )


def _stream_index_state(
    toplevel: Path,
    *,
    deadline: float,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], bool, bool, set[str]] | None:
    """Stream `git ls-files -z -v --stage` without reading file/blob contents.

    Returns `(gitlinks, has_hidden_index_flags, has_tracked_gitattributes, tracked_parent_dirs)`.
    """
    links: dict[str, str] = {}
    tracked_dirs: set[str] = set()
    has_hidden_flags = False
    has_tracked_gitattributes = False

    def _on_record(entry: bytes) -> None:
        nonlocal has_hidden_flags, has_tracked_gitattributes
        if len(entry) < 3 or entry[1:2] != b" ":
            return
        tag = entry[0:1]
        # `S` = skip-worktree, lowercase (`h`, etc.) = assume-unchanged: git status hides edits to these files.
        if tag == b"S" or tag.islower():
            has_hidden_flags = True
        meta, sep, raw_path = entry[2:].partition(b"\t")
        if not sep:
            return
        rel = raw_path.decode("utf-8", errors="surrogateescape")
        if meta.startswith(b"160000 "):
            parts = meta.split(b" ")
            if len(parts) >= 2:
                links[rel] = parts[1].decode("ascii", errors="ignore")
            return
        if raw_path == b".gitattributes" or raw_path.endswith(b"/.gitattributes"):
            has_tracked_gitattributes = True
        parent, slash, _ = rel.rpartition("/")
        while slash and parent and parent not in tracked_dirs:
            tracked_dirs.add(parent)
            parent, slash, _ = parent.rpartition("/")

    if not _stream_git_nul_records(
        ["ls-files", "-z", "-v", "--stage"],
        toplevel, _on_record, deadline=deadline, extra_env=extra_env,
    ):
        return None
    return links, has_hidden_flags, has_tracked_gitattributes, tracked_dirs


def _has_attr_files(
    ident: RepoIdentity,
    untracked_paths: Sequence[str],
    has_tracked_gitattributes: bool,
    tracked_dirs: set[str],
    *,
    deadline: float,
) -> bool | None:
    """Return True if any repo info/attributes or `.gitattributes` affecting tracked files exists, or None on error."""
    for info_attr in (ident.common_dir / "info" / "attributes", ident.git_dir / "info" / "attributes"):
        try:
            st = os.lstat(info_attr)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > 0:
            return True
    if has_tracked_gitattributes:
        return True
    if any(p == ".gitattributes" or p.endswith("/.gitattributes") for p in untracked_paths):
        return True
    # Only root and ancestor dirs of tracked files can hold a `.gitattributes` affecting tracked content;
    # probing them directly finds gitignored `.gitattributes` without walking ignored trees like `target/`.
    for rel_dir in ("", *tracked_dirs):
        if time.monotonic() >= deadline:
            return None
        attr_path = (ident.toplevel / rel_dir / ".gitattributes") if rel_dir else (ident.toplevel / ".gitattributes")
        try:
            os.lstat(attr_path)
            return True
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
    return False


def _conversion_raw_hash_paths(
    ident: RepoIdentity,
    index_links: Mapping[str, str],
    untracked_paths: Sequence[str],
    has_tracked_gitattributes: bool,
    tracked_dirs: set[str],
    autocrlf_active: bool,
    *,
    deadline: float,
    extra_env: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Identify tracked files whose raw working-tree bytes may differ from HEAD/index despite a clean `git status`.

    Runs zero blob/file reads when no attributes or `core.autocrlf` are configured. When conversion is
    configured, inspects attributes via `git check-attr` and runs `git ls-files --eol` only on files
    subject to text/EOL conversion.
    """
    has_attrs = _has_attr_files(
        ident, untracked_paths, has_tracked_gitattributes, tracked_dirs, deadline=deadline
    )
    if has_attrs is None:
        return None
    if not has_attrs and not autocrlf_active:
        return []

    raw_hash_paths: list[str] = []
    explicit_text_paths: set[str] = set()
    eol_check_paths: list[str] = []
    all_tracked_count = 0

    if has_attrs:
        tracked_res = git_read_bounded(
            ["ls-files", "-z"],
            ident.toplevel, deadline=deadline, max_bytes=MAX_STATUS_BYTES, extra_env=extra_env,
        )
        if tracked_res is None:
            return None
        tracked_paths = list(dict.fromkeys(
            p.decode("utf-8", errors="surrogateescape")
            for p in tracked_res[1].split(b"\0")
            if p
        ))
        tracked_paths = [p for p in tracked_paths if p not in index_links]
        all_tracked_count = len(tracked_paths)
        if not tracked_paths:
            return []

        # Stream 3-field NUL triplets (`path\0attr\0value\0`) for 5 attributes per tracked path.
        stdin_payload = b"\0".join(p.encode("utf-8", errors="surrogateescape") for p in tracked_paths) + b"\0"
        cur_path: str | None = None
        cur_attrs: dict[bytes, bytes] = {}
        triplet: list[bytes] = []

        def _flush_path(path_str: str, attrs: dict[bytes, bytes]) -> None:
            filt = attrs.get(b"filter", b"unspecified")
            ident_val = attrs.get(b"ident", b"unspecified")
            wte = attrs.get(b"working-tree-encoding", b"unspecified")
            if (
                filt not in (b"unspecified", b"unset")
                or ident_val == b"set"
                or wte not in (b"unspecified", b"unset")
            ):
                raw_hash_paths.append(path_str)
                return
            text_val = attrs.get(b"text", b"unspecified")
            eol_val = attrs.get(b"eol", b"unspecified")
            if text_val == b"set" or eol_val not in (b"unspecified", b"unset"):
                explicit_text_paths.add(path_str)
                eol_check_paths.append(path_str)
            elif text_val == b"auto" or (autocrlf_active and text_val != b"unset"):
                eol_check_paths.append(path_str)

        def _on_field(field: bytes) -> None:
            nonlocal cur_path
            triplet.append(field)
            if len(triplet) < 3:
                return
            p_bytes, attr_name, attr_val = triplet
            triplet.clear()
            p_str = p_bytes.decode("utf-8", errors="surrogateescape")
            if cur_path is not None and p_str != cur_path:
                _flush_path(cur_path, cur_attrs)
                cur_attrs.clear()
            cur_path = p_str
            cur_attrs[attr_name] = attr_val

        if not _stream_git_nul_records(
            ["check-attr", "-z", "--stdin", "filter", "ident", "working-tree-encoding", "text", "eol"],
            ident.toplevel, _on_field, deadline=deadline, extra_env=extra_env, stdin_bytes=stdin_payload,
        ):
            return None
        if cur_path is not None:
            _flush_path(cur_path, cur_attrs)
        if not eol_check_paths:
            return raw_hash_paths

    def _on_eol_record(entry: bytes) -> None:
        eol_info, sep, raw_path = entry.partition(b"\t")
        if not sep:
            return
        eol_parts = eol_info.split()
        if len(eol_parts) < 2 or not eol_parts[0].startswith(b"i/") or not eol_parts[1].startswith(b"w/"):
            return
        i_eol, w_eol = eol_parts[0][2:], eol_parts[1][2:]
        p_str = raw_path.decode("utf-8", errors="surrogateescape")
        if p_str in index_links:
            return
        # Catch both explicit i/w EOL mismatches and lone-CR `-text` files normalized under `text`/`eol` attributes.
        if i_eol != w_eol or (p_str in explicit_text_paths and (i_eol == b"-text" or w_eol == b"-text")):
            raw_hash_paths.append(p_str)

    if not has_attrs or len(eol_check_paths) == all_tracked_count:
        if not _stream_git_nul_records(
            ["ls-files", "-z", "--eol"],
            ident.toplevel, _on_eol_record, deadline=deadline, extra_env=extra_env,
        ):
            return None
    else:
        for start in range(0, len(eol_check_paths), EOL_PATHSPEC_BATCH):
            batch = eol_check_paths[start : start + EOL_PATHSPEC_BATCH]
            if not _stream_git_nul_records(
                ["--literal-pathspecs", "ls-files", "-z", "--eol", "--", *batch],
                ident.toplevel, _on_eol_record, deadline=deadline, extra_env=extra_env,
            ):
                return None

    return raw_hash_paths


def _stream_head_gitlinks(
    toplevel: Path,
    *,
    deadline: float,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str] | None:
    """Stream `git ls-tree -r -z HEAD`, keeping only mode 160000 gitlinks."""
    links: dict[str, str] = {}

    def _on_record(entry: bytes) -> None:
        if entry.startswith(b"160000 "):
            meta, sep, raw_path = entry.partition(b"\t")
            parts = meta.split(b" ")
            if sep and len(parts) >= 3 and parts[1] == b"commit":
                links[raw_path.decode("utf-8", errors="surrogateescape")] = parts[2].decode("ascii", errors="ignore")

    if not _stream_git_nul_records(
        ["ls-tree", "-r", "-z", "HEAD"],
        toplevel, _on_record, deadline=deadline, extra_env=extra_env,
    ):
        return None
    return links


def _fingerprint_nested_or_empty_dir(
    path: Path,
    *,
    deadline: float,
    depth: int,
    seen_dirs: frozenset[Path],
    identity: RepoIdentity | None = None,
) -> tuple[str, RepoIdentity | None, Fingerprint | None] | None:
    """Inspect a directory: recurse into a nested git repo (failing open on symlinked `.git`/depth/cycle) or verify empty."""
    dot_git = path / ".git"
    if dot_git.is_symlink():
        return None
    if dot_git.exists():
        if depth >= MAX_NESTED_DEPTH or time.monotonic() >= deadline:
            return None
        resolved = path.resolve()
        if resolved in seen_dirs:
            return None
        sub_ident = identity if identity is not None else repo_identity(path, deadline=deadline)
        if sub_ident is None:
            return None
        sub_fp = workspace_fingerprint(
            path, identity=sub_ident, deadline=deadline, _depth=depth + 1, _seen_dirs=seen_dirs | {resolved}
        )
        if sub_fp is None:
            return None
        return "gitdir", sub_ident, sub_fp
    try:
        if any(path.iterdir()):
            return None
    except OSError:
        return None
    return "emptydir", None, None


def fingerprint_submodules(
    toplevel: Path,
    index_links: Mapping[str, str],
    *,
    deadline: float,
    depth: int,
    seen_dirs: frozenset[Path] = frozenset(),
    extra_env: Mapping[str, str] | None = None,
) -> tuple[list[tuple[str, str, str]], bool] | None:
    """Fingerprint tracked gitlinks independently against HEAD and their working trees."""
    head_links = _stream_head_gitlinks(toplevel, deadline=deadline, extra_env=extra_env)
    if head_links is None:
        return None
    all_links = sorted(set(index_links) | set(head_links))
    if not all_links:
        return [], False

    records: list[tuple[str, str, str]] = []
    any_dirty = False
    for rel in all_links:
        if time.monotonic() >= deadline or depth >= MAX_NESTED_DEPTH:
            return None
        if rel not in index_links:
            # Staged submodule removal (gitlink present in HEAD, deleted from index).
            any_dirty = True
            records.append((rel, f"deleted:{head_links[rel]}", "deleted"))
            continue
        idx_oid = index_links[rel]
        head_oid = head_links.get(rel, "")
        sub_dir = toplevel / rel
        try:
            sub_st = os.lstat(sub_dir)
        except FileNotFoundError:
            any_dirty = True
            records.append((rel, idx_oid, "uninitialized"))
            continue
        except OSError:
            return None
        if stat.S_ISLNK(sub_st.st_mode) or not stat.S_ISDIR(sub_st.st_mode):
            return None
        nested = _fingerprint_nested_or_empty_dir(sub_dir, deadline=deadline, depth=depth, seen_dirs=seen_dirs)
        if nested is None:
            return None
        kind, sub_ident, sub_fp = nested
        if kind == "gitdir":
            assert sub_ident is not None and sub_fp is not None
            if idx_oid != head_oid or sub_ident.head_sha != head_oid or not sub_fp.fingerprint.startswith("clean:"):
                any_dirty = True
            records.append((rel, f"{idx_oid}:{sub_ident.head_sha}", sub_fp.fingerprint))
            continue
        any_dirty = True
        records.append((rel, idx_oid, "uninitialized"))
    return records, any_dirty


def _hash_reg_file(path: Path, digest: hashlib._Hash, *, max_bytes: int, deadline: float) -> int | None:
    """Hash a regular file (mode + raw content bytes) with O_NOFOLLOW|O_NONBLOCK. Returns bytes read or None."""
    local_hash = hashlib.sha256()
    res = _private_fs.stream_reg_bytes_path(path, local_hash.update, max_bytes=max_bytes, deadline=deadline)
    if res is None:
        return None
    nbytes, st_mode = res
    digest.update(f"\0mode\0{st_mode}\0content\0".encode())
    digest.update(local_hash.digest())
    return nbytes


def _hash_wt_entries(
    toplevel: Path,
    paths: list[str],
    digest: hashlib._Hash,
    *,
    tag: bytes,
    max_files: int,
    max_total_bytes: int,
    deadline: float,
    depth: int,
    seen_dirs: frozenset[Path],
    allow_missing: bool,
    skip_dirs: frozenset[str] = frozenset(),
) -> bool:
    """Hash working-tree paths (regular files, symlinks, nested git repos, empty dirs) under strict caps."""
    total_bytes, files_hashed = 0, 0
    for rel in sorted(set(paths)):
        if time.monotonic() >= deadline:
            return False
        p = toplevel / rel.rstrip("/")
        digest.update(tag)
        digest.update(rel.encode("utf-8", errors="surrogateescape"))
        try:
            lst = os.lstat(p)
        except FileNotFoundError:
            if allow_missing:
                digest.update(b":deleted")
                continue
            return False
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode):
            try:
                target = os.readlink(p)
            except OSError:
                return False
            digest.update(f":lnk:{target}".encode("utf-8", errors="surrogateescape"))
        elif stat.S_ISDIR(lst.st_mode):
            if rel.rstrip("/") in skip_dirs:
                # Tracked gitlinks are fingerprinted independently in `fingerprint_submodules`.
                digest.update(b":gitlink")
                continue
            nested = _fingerprint_nested_or_empty_dir(p, deadline=deadline, depth=depth, seen_dirs=seen_dirs)
            if nested is None:
                return False
            kind, _, sub_fp = nested
            if kind == "gitdir":
                assert sub_fp is not None
                digest.update(f":gitdir:{sub_fp.fingerprint}".encode("utf-8", errors="surrogateescape"))
            else:
                digest.update(f":emptydir:{lst.st_mode}".encode())
        elif stat.S_ISREG(lst.st_mode):
            rem = min(MAX_WT_FILE_HASH_BYTES, max_total_bytes - total_bytes)
            if files_hashed >= max_files or lst.st_size > rem:
                return False
            nbytes = _hash_reg_file(p, digest, max_bytes=rem, deadline=deadline)
            if nbytes is None:
                return False
            files_hashed += 1
            total_bytes += nbytes
        else:
            digest.update(f":other:{lst.st_mode}".encode())
    return True


def _parse_status_paths(st_stdout: bytes) -> tuple[list[str], list[str]]:
    untracked: list[str] = []
    tracked: list[str] = []
    entries, i = st_stdout.split(b"\0"), 0
    while i < len(entries):
        rec = entries[i]
        if rec.startswith(b"?? "):
            untracked.append(rec[3:].decode("utf-8", errors="surrogateescape"))
        elif rec:
            tracked.append(rec[3:].decode("utf-8", errors="surrogateescape"))
            if len(rec) >= 2 and (rec[0:1] in (b"R", b"C") or rec[1:2] in (b"R", b"C")):
                i += 1
        i += 1
    return tracked, untracked


def _add_candidate(rel_str: str, candidates: list[str], seen: set[str]) -> bool:
    if not rel_str or rel_str == ".":
        return True
    if rel_str in seen:
        return True
    if len(candidates) >= MAX_IGNORE_CANDIDATES:
        return False
    seen.add(rel_str)
    candidates.append(rel_str)
    return True


def _walk_path_with_symlink_hops(
    top_resolved: Path,
    start_dir: Path,
    rel_parts: list[str],
    candidates: list[str],
    seen: set[str],
    *,
    deadline: float,
) -> bool:
    """Resolve `start_dir / rel_parts` component-by-component like POSIX, recording every hop inside `top_resolved`."""
    try:
        start_dir.relative_to(top_resolved)
    except ValueError:
        return False
    remaining = list(rel_parts)
    if len(remaining) > MAX_PATH_DEPTH:
        return False
    top_parts = [p for p in top_resolved.as_posix().split("/") if p]
    cur = start_dir
    hops = 0
    missing = False
    while remaining:
        if time.monotonic() >= deadline:
            return False
        part = remaining.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            try:
                cur_rel = cur.relative_to(top_resolved)
            except ValueError:
                return False
            if not _add_candidate(cur_rel.as_posix(), candidates, seen):
                return False
            continue
        cur = cur / part
        try:
            cur_rel = cur.relative_to(top_resolved)
        except ValueError:
            return False
        if not _add_candidate(cur_rel.as_posix(), candidates, seen):
            return False
        if missing:
            continue
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            missing = True
            continue
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > MAX_SYMLINK_HOPS:
                return False
            try:
                raw_target = os.readlink(cur)
            except OSError:
                return False
            # Resolve symlink targets step-by-step (never collapsing `symlink/..` lexically via normpath).
            if raw_target.startswith("/"):
                target_parts = [p for p in raw_target.split("/") if p]
                if target_parts[: len(top_parts)] != top_parts:
                    return False
                cur = top_resolved
                new_parts = target_parts[len(top_parts) :] + remaining
            else:
                cur = cur.parent
                new_parts = [p for p in raw_target.split("/") if p] + remaining
            if len(new_parts) > MAX_PATH_DEPTH:
                return False
            remaining = new_parts
    return True


def _expand_go_wildcard_roots(top_resolved: Path, cwd_resolved: Path, raw: str) -> list[tuple[Path, list[str]]] | None:
    """Expand Go `...` wildcards (trailing or mid-path like `./a/.../b` or `./ge.../sub`) into base roots."""
    prefix = raw.split("...", 1)[0]
    if prefix.endswith("/") or not prefix or prefix == ".":
        base_str = prefix.rstrip("/")
        parts = [p for p in base_str.split("/") if p and p != "."]
        return [(cwd_resolved, parts)]
    parts = [p for p in prefix.split("/") if p and p != "."]
    if not parts:
        return [(cwd_resolved, [])]
    parent_parts, stem = parts[:-1], parts[-1]
    parent = cwd_resolved.joinpath(*parent_parts) if parent_parts else cwd_resolved
    try:
        parent.relative_to(top_resolved)
    except ValueError:
        return None
    out: list[tuple[Path, list[str]]] = [(cwd_resolved, parts)]
    if parent.is_dir():
        try:
            scanned = 0
            with os.scandir(parent) as it:
                for entry in it:
                    scanned += 1
                    if scanned > MAX_GO_WILDCARD_SCAN:
                        return None
                    if entry.name.startswith(stem):
                        out.append((cwd_resolved, [*parent_parts, entry.name]))
        except OSError:
            return None
    return out


def _dot_wildcard_contains(pattern: str, text: str) -> bool:
    """Linear-time O(len(pattern) * len(text)) substring match where `.` matches any character."""
    plen, tlen = len(pattern), len(text)
    if plen == 0 or plen > tlen:
        return False
    for start in range(tlen - plen + 1):
        if all(pch == "." or pch == text[start + offset] for offset, pch in enumerate(pattern)):
            return True
    return False


def _js_filter_matches_path(filters: list[str], rel_path: str) -> bool:
    low_path = rel_path.lower()
    for raw_filt in filters:
        filt = raw_filt
        while filt.startswith("./"):
            filt = filt[2:]
        if not filt or any(ch in _JS_REGEX_META_CHARS for ch in filt):
            return True
        low_filt = filt.lower()
        if low_filt in low_path:
            return True
        if "." in low_filt and _dot_wildcard_contains(low_filt, low_path):
            return True
    return False


def _has_ignored_js_filter_match(toplevel: Path, filters: list[str], *, deadline: float) -> bool | None:
    """Return True if any gitignored file (outside standard dep/build dirs) matches a JS runner filter."""
    res = git_read_bounded(
        ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
        toplevel, deadline=deadline, max_bytes=MAX_STATUS_BYTES,
    )
    if res is None:
        return None
    scanned = 0
    for raw_entry in res[1].split(b"\0"):
        if not raw_entry:
            continue
        if time.monotonic() >= deadline:
            return None
        entry = raw_entry.decode("utf-8", errors="surrogateescape")
        if _js_filter_matches_path(filters, entry):
            return True
        if not entry.endswith("/") or entry in _JS_SKIP_IGNORED_DIRS:
            continue
        dir_path = toplevel / entry.rstrip("/")
        if dir_path.is_symlink() or not dir_path.is_dir():
            continue
        stack = [dir_path]
        while stack:
            if time.monotonic() >= deadline:
                return None
            cur_dir = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for item in it:
                        scanned += 1
                        if scanned > MAX_JS_IGNORED_SCAN:
                            return None
                        item_path = Path(item.path)
                        rel_str = item_path.relative_to(toplevel).as_posix()
                        if _js_filter_matches_path(filters, rel_str):
                            return True
                        if item.is_dir(follow_symlinks=False):
                            stack.append(item_path)
            except OSError:
                return None
    return False


def has_ignored_paths(
    toplevel: Path,
    cwd: Path,
    path_args: tuple[str, ...],
    *,
    runner: str = "",
    deadline: float,
) -> bool | None:
    """Return True if `cwd` or any named path/wildcard/filter argument targets a gitignored path."""
    candidates: list[str] = []
    seen: set[str] = set()
    rel_cwd = relative_cwd(cwd, toplevel)
    if rel_cwd is None:
        return None
    top_resolved = toplevel.resolve()
    cwd_resolved = cwd.resolve()
    if rel_cwd != ".":
        if not _walk_path_with_symlink_hops(
            top_resolved, top_resolved, [p for p in rel_cwd.split("/") if p], candidates, seen, deadline=deadline
        ):
            return None

    go_wildcard_roots: list[str] = []
    js_filters: list[str] = []
    for raw in path_args:
        if time.monotonic() >= deadline:
            return None
        # Strip pytest node id (`path/to/test.py::TestCase::test_fn`) only for pytest.
        cleaned = raw.split("::", 1)[0] if runner == "pytest" else raw
        if runner in ("go-test", "go-vet") and "..." in cleaned:
            if cleaned == "...":
                go_wildcard_roots.append(".")
                continue
            roots = _expand_go_wildcard_roots(top_resolved, cwd_resolved, cleaned)
            if roots is None:
                return None
            for start_dir, parts in roots:
                if not _walk_path_with_symlink_hops(top_resolved, start_dir, parts, candidates, seen, deadline=deadline):
                    return None
                root_path = start_dir.joinpath(*parts) if parts else start_dir
                try:
                    rel_root = root_path.relative_to(top_resolved).as_posix()
                except ValueError:
                    return None
                go_wildcard_roots.append(rel_root or ".")
            continue
        if runner in _JS_FILTER_RUNNERS:
            js_filters.append(cleaned)
        parts = [p for p in cleaned.split("/") if p]
        if not _walk_path_with_symlink_hops(top_resolved, cwd_resolved, parts, candidates, seen, deadline=deadline):
            return None

    if candidates:
        stdin_payload = b"\0".join(p.encode("utf-8", errors="surrogateescape") for p in candidates) + b"\0"
        res = git_read_bounded(
            ["check-ignore", "-z", "--stdin"],
            toplevel,
            deadline=deadline,
            max_bytes=STREAM_CHUNK_BYTES,
            allowed_codes=(0, 1),
            stdin_bytes=stdin_payload,
        )
        if res is None:
            return None
        if res[0] == 0:
            return True

    if go_wildcard_roots:
        # Check for ignored packages under Go `...` wildcard roots (e.g. `./a/.../b` hitting `a/gen/b`).
        unique_roots = list(dict.fromkeys(go_wildcard_roots))
        cmd = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"]
        if "." not in unique_roots:
            cmd = ["--literal-pathspecs", *cmd, "--", *unique_roots]
        res = git_read_bounded(cmd, toplevel, deadline=deadline, max_bytes=STREAM_CHUNK_BYTES)
        if res is None:
            return None
        if res[1]:
            return True

    if js_filters:
        js_match = _has_ignored_js_filter_match(toplevel, js_filters, deadline=deadline)
        if js_match is not False:
            return js_match

    return False


def workspace_fingerprint(
    cwd: Path,
    *,
    identity: RepoIdentity | None = None,
    deadline: float | None = None,
    _depth: int = 0,
    _seen_dirs: frozenset[Path] = frozenset(),
) -> Fingerprint | None:
    """Compute a content fingerprint for a git repo (`clean:<tree-oid>` or `dirty:<sha256-prefix>`), or None.

    A clean tree with clean submodules and no hidden conversion mismatches yields `clean:<tree-oid>` so
    linked worktrees share receipts. Any dirty diff, raw tracked/untracked working-tree byte change,
    submodule delta, or conversion-attribute mismatch yields `dirty:<32-hex>`.
    """
    eff_deadline = (time.monotonic() + FINGERPRINT_DEADLINE_SECONDS) if deadline is None else deadline
    if time.monotonic() >= eff_deadline:
        return None
    ident = identity if identity is not None else repo_identity(cwd, deadline=eff_deadline)
    if ident is None:
        return None
    seen = _seen_dirs | {ident.toplevel}
    cfg = git_config_guard(ident.toplevel, ident.common_dir, ident.git_dir, deadline=eff_deadline)
    if cfg is None:
        return None
    filter_overrides, autocrlf_active = cfg
    # --ignore-submodules=all prevents parent git status from invoking un-neutralized submodule filters.
    st_res = git_read_bounded(
        ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=all"],
        ident.toplevel, deadline=eff_deadline, max_bytes=MAX_STATUS_BYTES, extra_env=filter_overrides,
    )
    if st_res is None:
        return None
    st_stdout = st_res[1]
    tracked, untracked = _parse_status_paths(st_stdout)

    idx_state = _stream_index_state(ident.toplevel, deadline=eff_deadline, extra_env=filter_overrides)
    if idx_state is None:
        return None
    index_links, has_hidden_flags, has_tracked_gitattributes, tracked_dirs = idx_state
    if has_hidden_flags:
        return None

    sub_res = fingerprint_submodules(
        ident.toplevel, index_links, deadline=eff_deadline, depth=_depth, seen_dirs=seen, extra_env=filter_overrides
    )
    if sub_res is None:
        return None
    sub_records, any_sub_dirty = sub_res

    conversion_raw_paths = _conversion_raw_hash_paths(
        ident, index_links, untracked, has_tracked_gitattributes, tracked_dirs, autocrlf_active,
        deadline=eff_deadline, extra_env=filter_overrides,
    )
    if conversion_raw_paths is None:
        return None

    if not st_stdout and not any_sub_dirty and not conversion_raw_paths:
        return Fingerprint(ident.repo_id, ident.toplevel, ident.head_sha[:10], f"clean:{ident.tree_oid}")

    h = hashlib.sha256()
    h.update(ident.tree_oid.encode("ascii", errors="ignore"))
    h.update(b"\0status\0")
    h.update(st_stdout)
    for rel, sub_oids, sub_fp_str in sub_records:
        h.update(f"\0gitlink\0{rel}:{sub_oids}:{sub_fp_str}".encode("utf-8", errors="surrogateescape"))

    sub_paths = frozenset(rel.rstrip("/") for rel, _, _ in sub_records)
    if tracked:
        h.update(b"\0diff\0")
        rc = git_stream(
            ["diff", "HEAD", "--ignore-submodules=all", "--no-ext-diff", "--no-textconv", "--binary"],
            ident.toplevel, h.update, deadline=eff_deadline, max_bytes=MAX_DIFF_HASH_BYTES, extra_env=filter_overrides,
        )
        if rc != 0:
            return None
        h.update(b"\0cached\0")
        rc_cached = git_stream(
            ["diff", "--cached", "HEAD", "--ignore-submodules=all", "--no-ext-diff", "--no-textconv", "--binary"],
            ident.toplevel, h.update, deadline=eff_deadline, max_bytes=MAX_DIFF_HASH_BYTES, extra_env=filter_overrides,
        )
        if rc_cached != 0:
            return None
    tracked_wt_paths = [*tracked, *conversion_raw_paths]
    if tracked_wt_paths:
        if not _hash_wt_entries(
            ident.toplevel, tracked_wt_paths, h,
            tag=b"\0tracked-wt\0",
            max_files=MAX_TRACKED_WT_FILES_HASHED,
            max_total_bytes=MAX_TOTAL_TRACKED_WT_BYTES,
            deadline=eff_deadline, depth=_depth, seen_dirs=seen,
            allow_missing=True, skip_dirs=sub_paths,
        ):
            return None
    if untracked:
        if not _hash_wt_entries(
            ident.toplevel, untracked, h,
            tag=b"\0untracked\0",
            max_files=MAX_UNTRACKED_FILES_HASHED,
            max_total_bytes=MAX_TOTAL_UNTRACKED_HASH_BYTES,
            deadline=eff_deadline, depth=_depth, seen_dirs=seen,
            allow_missing=False,
        ):
            return None
    return Fingerprint(ident.repo_id, ident.toplevel, ident.head_sha[:10], f"dirty:{h.hexdigest()[:32]}")


def relative_cwd(cwd: Path, toplevel: Path) -> str | None:
    try:
        rel = cwd.resolve().relative_to(toplevel.resolve())
    except ValueError:
        return None
    return "." if str(rel) in ("", ".") else rel.as_posix()
