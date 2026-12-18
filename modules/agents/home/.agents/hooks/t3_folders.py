"""The folder T3 Code opens a thread's pull request from, as far as the files on disk tell.

T3's ``pull_request_create`` takes no folder: T3 opens the PR in the thread's folder or, when that is not a
repository, in the one repository it finds for the thread. This module mirrors that choice from
T3 Code ``T3_SOURCE`` (the nightly 0.1.17-nightly.20261214 build). Re-read these ranges when T3 is
upgraded; nothing offline notices that they changed:

- apps/server/src/mcp/toolkits/pullRequests/handlers.ts:491-521 ``pullRequestCwd``
- apps/server/src/workspace/WorkspaceFolders.ts:180-390 (``folderProbes``, ``readCodeWorkspaceFolders``,
  ``scanFolders``, ``discoverFolders``) and 562-616 (``forTaskFolder``, ``forThread``);
  apps/server/src/workspace/TaskFolders.ts:951-1001 ``allocateRoot``
- apps/server/src/worktreesDirectory.ts:12-23 and apps/server/src/config.ts:166-169 (where task folders live)
- packages/shared/src/schemaJson.ts:23-43 (the lenient JSON of ``t3.json`` and ``.code-workspace``)

T3 also decides from state a hook cannot read: the project's repository identity, folders the user added
to the project, and the worktrees it recorded for a task folder. So ``pr_folder`` names a repository
only when T3 can open the PR from no other one; where T3 would find several, it refuses to open the
PR, so naming one of them blocks nothing T3 would do.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

import fix_route

# os.path rather than pathlib: the containment checks copy T3's path.relative-based isWithinRoot,
# and realpath/relpath keep the same string semantics.

T3_SOURCE = "pingdotgg/t3code@71b792f1ae767ed5f8530877761c60fb8f9478f3"
# A hook has five seconds: git and the folder search share this part, checked between file-system
# calls (one call that hangs, on a dead network mount, still holds the hook until the harness kills
# it). Running out allows the call, as a killed hook does, so the rest is left to the route's git.
BUDGET_SECONDS = 2.0
# Folders a task-folder walk may open before it gives up and leaves the call to T3.
WALK_LIMIT = 5000
# T3's own files are small; a bigger one is left unread, which only makes the guard allow more.
JSON_LIMIT = 256 * 1024

_STRING = r'("(?:[^"\\]|\\.)*")'
_COMMENTS = re.compile(_STRING + r"|//[^\r\n]*|/\*[\s\S]*?\*/")
_TRAILING_COMMAS = re.compile(_STRING + r"|([\[{]\s*,)|,(\s*[}\]])")
# A line of ``git remote -v``; a partial clone appends its filter.
_REMOTE_LINE = re.compile(r"^[^\t]+\t(?P<url>.+) \((?P<direction>fetch|push)\)(?:\s+\[[^\]]+\])?$")


class _Unknown(Exception):
    """The search cannot tell what T3 finds: it ran out of time or folders, or met a link it can't follow."""


def pr_folder(folder: Path) -> Path | None:
    """Where T3 opens the PR of a thread whose folder is ``folder``, or None when it can't be proven.

    The thread's own folder when it is a repository (``pullRequestCwd``); otherwise the only
    repository T3 can find for it. None for none, several, or a search that can't tell."""
    root = os.path.normpath(os.path.abspath(folder))
    if os.path.exists(os.path.join(root, ".git")):
        return Path(root)
    deadline = time.monotonic() + BUDGET_SECONDS
    try:
        # A project inside a repository: T3 runs git there when it knows the repository's identity,
        # which comes from a remote; without one it searches the folder instead.
        if _has_identity(root, deadline):
            return Path(root)
        task_root = _task_folder_root(root)
        found = _checkouts_under(task_root, deadline) if task_root else _discover(root, deadline)
    except _Unknown:
        return None
    return Path(found[0]) if len(found) == 1 else None


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Unknown
    return left


def _has_identity(directory: str, deadline: float) -> bool:
    """Whether ``directory`` is in a repository with a remote T3 takes as its identity.

    ``RepositoryIdentityResolver``'s ``parseRemoteFetchUrls`` and ``isLocalRemoteUrl``: a fetch URL
    that is a local path or ``file:`` names no repository. (T3 prefers a forge URL configured before
    a ``url.*.insteadOf`` rewrite; the guard reads the rewritten one.)"""
    try:
        result = fix_route.git(Path(directory), "remote", "-v", timeout=_remaining(deadline))
    except subprocess.TimeoutExpired:
        raise _Unknown from None
    except OSError:
        return False
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        match = _REMOTE_LINE.match(line)
        if match and match["direction"] == "fetch" and not _is_local_remote(match["url"]):
            return True
    return False


def _is_local_remote(url: str) -> bool:
    """T3's ``isLocalRemoteUrl``."""
    if re.match(r"file:", url, re.IGNORECASE):
        return True
    if re.match(r"[a-z][a-z0-9+.-]*://", url, re.IGNORECASE):
        return False
    if re.match(r"[a-z]:[\\/]", url, re.IGNORECASE):
        return True
    # Git reads ``host:path`` as scp-style only when the colon comes before any slash.
    colon = url.find(":")
    slash = re.search(r"[\\/]", url)
    return colon == -1 or (slash is not None and slash.start() < colon)


def _task_folder_root(root: str) -> str | None:
    """The task folder ``root`` is in: T3 makes each one at ``<worktrees>/<anchor name>/<name>``.

    A task folder's repositories are the worktrees T3 recorded for it (``forTaskFolder``),
    which sit anywhere under its root, not only inside the thread's folder."""
    real = os.path.realpath(root)
    for base in _worktree_directories():
        relative = os.path.relpath(real, os.path.realpath(base))
        parts = relative.split(os.sep)
        if relative != "." and parts[0] != ".." and len(parts) >= 2:
            return os.path.join(os.path.realpath(base), parts[0], parts[1])
    return None


def _worktree_directories() -> list[str]:
    """T3's default ``<home>/worktrees`` and the Settings → Worktrees folder, if one is set."""
    home = os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3")
    directories = [os.path.join(home, "worktrees")]
    settings = _read_json(os.path.join(home, "userdata", "settings.json"))
    setting = settings.get("worktreesDirectory") if isinstance(settings, dict) else None
    # T3 stores the setting trimmed (contracts settings.ts: TrimmedString).
    if isinstance(setting, str) and setting.strip():
        expanded = os.path.expanduser(setting.strip())
        resolved = os.path.normpath(expanded)
        is_filesystem_root = os.path.dirname(resolved) == resolved
        if os.path.isabs(expanded) and not is_filesystem_root:
            directories.append(resolved)
    return directories


def _checkouts_under(root: str, deadline: float) -> list[str]:
    """Every checkout (a folder with ``.git``, a directory or a worktree's file) under ``root``.

    It does not look inside a checkout or ``node_modules``, and does not follow links: T3 links the
    project's plain folders into a task folder, but can also record a link to a repository as its
    worktree (``relink``). A walk that meets such a link, or hits the time or folder limit, raises
    ``_Unknown``: a checkout it cannot count could be T3's."""
    found: list[str] = []
    pending = [root]
    opened = 0
    while pending:
        opened += 1
        if opened > WALK_LIMIT:
            raise _Unknown
        _remaining(deadline)
        try:
            with os.scandir(pending.pop()) as scanned:
                entries = [entry for entry in scanned if entry.name not in (".git", "node_modules")]
            if any(entry.is_symlink() and os.path.lexists(os.path.join(entry.path, ".git")) for entry in entries):
                raise _Unknown
            children = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for child in children:
            if os.path.lexists(os.path.join(child, ".git")):
                found.append(child)
            else:
                pending.append(child)
    return found


def _discover(root: str, deadline: float) -> list[str]:
    """T3's ``discoverFolders``: the scan, less what ``t3.json`` ignores,
    keeping repositories with their own history inside the folder."""
    project_file = _read_json(os.path.join(root, "t3.json"))
    entries = project_file.get("ignoreRepositories") if isinstance(project_file, dict) else None
    ignored = [os.path.normpath(os.path.join(root, entry))
               for entry in (entries if isinstance(entries, list) else []) if isinstance(entry, str)]
    if any(_within(root, entry) for entry in ignored):
        return []
    scanned = _scan(root, deadline)
    real_root = os.path.realpath(root)
    kept = []
    for folder in scanned:
        if any(folder == entry or _within(folder, entry) for entry in ignored) or not _owns_history(folder):
            continue
        real = os.path.realpath(folder)
        if real != real_root and _within(real, real_root):
            kept.append(folder)
    return kept


def _scan(root: str, deadline: float) -> list[str]:
    """The repositories of T3's ``scanFolders``, in its order."""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    listed: list[str] = []
    for name in names:
        if name.endswith(".code-workspace"):
            # The first workspace file that reads is used. T3 reads one too big for the guard, so the
            # guard stops there rather than take the next file's folders.
            if _too_big(os.path.join(root, name)):
                break
            folders = _code_workspace_folders(root, name)
            if folders is not None:
                listed = folders
                break
    # A worktree or submodule keeps .git as a file and is skipped; a plain child is looked into once.
    skip_deps = "mix.exs" in names
    children: list[str] = []
    for name in names:
        if name.startswith(".") or name == "node_modules" or (skip_deps and name == "deps"):
            continue
        _remaining(deadline)
        child = os.path.join(root, name)
        if _owns_history(child):
            children.append(child)
        elif not os.path.exists(os.path.join(child, ".git")):
            for nested in _child_folders(child):
                _remaining(deadline)
                if _owns_history(nested):
                    children.append(nested)
    submodules = _submodule_paths(root, deadline)
    real_root = os.path.realpath(root)
    seen: set[str] = set()
    kept = []
    for folder in [*listed, *children]:
        real = os.path.realpath(folder)
        # The folder itself and its parents are never its repositories, however a link names them.
        if real in seen or _within(real_root, real):
            continue
        seen.add(real)
        if os.path.relpath(folder, root).replace(os.sep, "/") in submodules:
            continue
        if os.path.exists(os.path.join(folder, ".git")):
            kept.append(folder)
    return kept


def _code_workspace_folders(root: str, name: str) -> list[str] | None:
    """The folders a ``.code-workspace`` file lists, or None when it does not read as one."""
    document = _read_json(os.path.join(root, name))
    folders = document.get("folders") if isinstance(document, dict) else None
    if not isinstance(folders, list) or not all(
            isinstance(folder, dict) and all(isinstance(folder.get(key, ""), str) for key in ("path", "name"))
            for folder in folders):
        return None
    paths = [os.path.normpath(os.path.join(root, folder["path"])) for folder in folders if folder.get("path")]
    return [path for path in paths if path == path.strip()]


def _child_folders(folder: str) -> list[str]:
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return [os.path.join(folder, name) for name in sorted(names)
            if not name.startswith(".") and name != "node_modules"]


def _owns_history(folder: str) -> bool:
    """A repository of its own: its ``.git`` is a directory (a link to one counts, as in T3's stat)."""
    return os.path.isdir(os.path.join(folder, ".git"))


def _submodule_paths(root: str, deadline: float) -> set[str]:
    """The paths ``.gitmodules`` declares, read by git itself."""
    gitmodules = os.path.join(root, ".gitmodules")
    if not os.path.isfile(gitmodules):
        return set()
    try:
        result = fix_route.git(Path(root), "config", "--file", gitmodules, "--null",
                               "--get-regexp", r"^submodule\..*\.path$", timeout=_remaining(deadline))
    except subprocess.TimeoutExpired:
        raise _Unknown from None
    except OSError:
        return set()
    paths = set()
    for record in result.stdout.split("\0"):
        _key, _newline, value = record.partition("\n")
        if value.rstrip("/"):
            paths.add(value.rstrip("/"))
    return paths


def _within(candidate: str, root: str) -> bool:
    """T3's ``isWithinRoot``: ``candidate`` is ``root`` or inside it."""
    relative = os.path.relpath(candidate, root)
    return relative == "." or (relative != ".." and not relative.startswith(".." + os.sep))


def _read_json(path: str) -> object:
    """A regular file read as T3 reads lenient JSON (comments, trailing commas), or None."""
    try:
        if not os.path.isfile(path) or _too_big(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        return _lenient_json(text)
    except (OSError, ValueError):
        return None


def _too_big(path: str) -> bool:
    try:
        return os.path.getsize(path) > JSON_LIMIT
    except OSError:
        return False


def _lenient_json(text: str) -> object:
    """T3's lenient JSON: drop a BOM, comments, and commas that trail an item."""
    if text.startswith("\ufeff"):
        text = text[1:]
    text = _COMMENTS.sub(lambda match: match[0] if match[1] else " ", text)
    text = _TRAILING_COMMAS.sub(lambda match: match[0] if match[1] or match[2] else match[3], text)
    return json.loads(text, parse_constant=_reject_constant)


def _reject_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")
