"""Symlink-safe private state I/O (O_NOFOLLOW, O_NONBLOCK, owner checks, atomic writes, flock)."""

from __future__ import annotations

import fcntl
import os
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
REG_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
LOCK_FLAGS = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
TMP_WRITE_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
READ_CHUNK_BYTES = 65536


def open_subdir(parent_fd: int, name: str, *, create: bool, tighten: bool = True) -> int | None:
    """Open a direct child directory by fd without following symlinks, verifying current-user ownership.

    When `create` is True, creates the directory with mode 0700 if absent. When `tighten` is True
    (the default), strips group/other permission bits via `os.fchmod(fd, 0o700)`.
    """
    if not name or "/" in name or name in (".", ".."):
        return None
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError:
            return None
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            return None
        if tighten and stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(fd, 0o700)
        return fd
    except OSError:
        os.close(fd)
        return None


def open_private_dir(root: Path, *subdirs: str, create: bool) -> int | None:
    """Walk `root / subdirs...` opening each component with O_NOFOLLOW and owner checks."""
    try:
        if create:
            root.mkdir(parents=True, exist_ok=True)
        root_fd = os.open(root, DIR_FLAGS)
    except OSError:
        return None
    try:
        info = os.fstat(root_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            os.close(root_fd)
            return None
    except OSError:
        os.close(root_fd)
        return None

    cur_fd = root_fd
    for part in subdirs:
        next_fd = open_subdir(cur_fd, part, create=create)
        os.close(cur_fd)
        if next_fd is None:
            return None
        cur_fd = next_fd
    return cur_fd


def _stream_fd_bounded(
    fd: int,
    sink: Callable[[bytes], object],
    *,
    max_bytes: int,
    deadline: float | None = None,
) -> int | None:
    total = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            return None
        try:
            chunk = os.read(fd, min(READ_CHUNK_BYTES, max_bytes - total + 1))
        except OSError:
            return None
        if not chunk:
            return total
        total += len(chunk)
        if total > max_bytes:
            return None
        sink(chunk)


def stream_reg_bytes_path(
    path: Path,
    sink: Callable[[bytes], object],
    *,
    max_bytes: int,
    deadline: float | None = None,
) -> tuple[int, int] | None:
    """Stream a regular file by path with O_NOFOLLOW|O_NONBLOCK, size cap, and optional deadline.

    Returns `(bytes_read, st_mode)` or `None`.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return None
    try:
        fd = os.open(path, REG_READ_FLAGS)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        nbytes = _stream_fd_bounded(fd, sink, max_bytes=max_bytes, deadline=deadline)
        return (nbytes, info.st_mode) if nbytes is not None else None
    except OSError:
        return None
    finally:
        os.close(fd)


def read_reg_bytes_path(path: Path, *, max_bytes: int, deadline: float | None = None) -> bytes | None:
    """Read raw bytes from a regular file by path with O_NOFOLLOW|O_NONBLOCK, size cap, and optional deadline."""
    buf = bytearray()
    res = stream_reg_bytes_path(path, buf.extend, max_bytes=max_bytes, deadline=deadline)
    return bytes(buf) if res is not None else None


def read_reg_tail_bytes_path(
    path: Path,
    *,
    max_bytes: int,
    require_owner: bool = True,
    deadline: float | None = None,
) -> bytes | None:
    """Read up to the last `max_bytes` of a regular file (O_NOFOLLOW|O_NONBLOCK), dropping a leading partial line."""
    if not path.is_absolute() or ".." in path.parts or max_bytes <= 0:
        return None
    if deadline is not None and time.monotonic() >= deadline:
        return None
    try:
        fd = os.open(path, REG_READ_FLAGS)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if require_owner and info.st_uid != os.getuid():
            return None
        seeked = info.st_size > max_bytes
        if seeked:
            os.lseek(fd, info.st_size - max_bytes, os.SEEK_SET)
        cap = max_bytes + READ_CHUNK_BYTES
        buf = bytearray()
        total = 0
        while total < cap:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            chunk = os.read(fd, min(READ_CHUNK_BYTES, cap - total))
            if not chunk:
                break
            buf.extend(chunk)
            total += len(chunk)
        data = bytes(buf[-max_bytes:]) if len(buf) > max_bytes else bytes(buf)
        if seeked or len(buf) > max_bytes:
            nl = data.find(b"\n")
            data = data[nl + 1 :] if nl != -1 else b""
        return data
    except OSError:
        return None
    finally:
        os.close(fd)


def read_reg_bytes(dir_fd: int, name: str, *, max_bytes: int) -> bytes | None:
    """Read raw bytes from a regular, current-user-owned file inside `dir_fd` without following symlinks or blocking."""
    if not name or "/" in name:
        return None
    try:
        fd = os.open(name, REG_READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > max_bytes:
            return None
        buf = bytearray()
        if _stream_fd_bounded(fd, buf.extend, max_bytes=max_bytes) is None:
            return None
        return bytes(buf)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_reg_text(dir_fd: int, name: str, *, max_bytes: int) -> str | None:
    """Read a regular, current-user-owned UTF-8 file inside `dir_fd` without following symlinks or blocking on FIFOs."""
    raw = read_reg_bytes(dir_fd, name, max_bytes=max_bytes)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def write_atomic_text(dir_fd: int, name: str, content: str) -> bool:
    """Atomically write `content` to `name` inside `dir_fd` (0600, fsync, O_NOFOLLOW temp, refusing symlink targets)."""
    if not name or "/" in name:
        return False
    try:
        st = os.lstat(name, dir_fd=dir_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False

    tmp_name = f".{name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        fd = os.open(tmp_name, TMP_WRITE_FLAGS, 0o600, dir_fd=dir_fd)
    except OSError:
        return False
    replaced = False
    try:
        os.fchmod(fd, 0o600)
        data = content.encode("utf-8")
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                return False
            view = view[n:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not replaced:
            safe_unlink(dir_fd, tmp_name)


def safe_unlink(dir_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


@contextmanager
def locked_dir_file(dir_fd: int, lock_name: str, *, deadline: float) -> Iterator[bool]:
    """Try to acquire a non-blocking exclusive flock on a user-owned lockfile inside `dir_fd`.

    Yields `True` when the lock was acquired before `deadline`, or `False` if contended or invalid.
    """
    if not lock_name or "/" in lock_name:
        yield False
        return
    lock_fd = -1
    acquired = False
    try:
        lock_fd = os.open(lock_name, LOCK_FLAGS, 0o600, dir_fd=dir_fd)
        info = os.fstat(lock_fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.fchmod(lock_fd, 0o600)
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
    except OSError:
        acquired = False
    try:
        yield acquired
    finally:
        if acquired and lock_fd >= 0:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        if lock_fd >= 0:
            try:
                os.close(lock_fd)
            except OSError:
                pass
