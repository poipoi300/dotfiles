"""Deny a shell command that would throw away uncommitted work in a main checkout.

A main checkout (not a linked worktree) holds the user's own edits and those of other sessions,
and ``git reset --hard``, ``checkout``/``restore`` of the working tree, ``checkout -f``,
``switch --discard-changes`` and ``clean -f`` drop them for good. PreToolUse denies one only when
it would really lose something there, and the reason says how to keep it: stash or commit.
Linked worktrees and throwaway clones are not restricted. Ignored files never count.

Threat model, as ``vcs_guard``, whose shell parsing this reuses: it steers well-meaning agents and
is not a security boundary. Whatever it cannot parse, follow or check in time is allowed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import glob
import os
from pathlib import Path
import subprocess
import time

import fix_route
import vcs_guard

# A hook has a few seconds: every git call of one command shares this.
BUDGET_SECONDS = 2.0
SHOWN_FILES = 5
# Words that can stand in front of a command without changing what it does to the files.
_PREFIXES = {"!", "{", "if", "then", "else", "elif", "do", "while", "until", "time", "command", "env", "proxy"}
_HELP = {"-h", "--help"}
# Restores that write something other than a plain earlier version, ask first, or name paths elsewhere.
_NOT_A_DISCARD = _HELP | {"-p", "--patch", "-m", "--merge", "-2", "--ours", "-3", "--theirs",
                          "--pathspec-from-file"}
_FORCE = {"-f", "--force"}
_DRY_RUN = ("-n", "--dry-run", "--no-dry-run")
_CLEAN_OPTIONS = _HELP | {*_FORCE, *_DRY_RUN, "-d", "-x", "-X", "-i", "--interactive", "-q", "--quiet",
                          "-e", "--exclude"}
_UNMERGED = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
# Restoring a deleted file loses no content.
_ONLY_DELETED = {" D", "D "}


@dataclass(frozen=True)
class Discard:
    """What one git command overwrites.

    ``scope`` is ``all`` (index and working tree), ``head`` (the same for ``paths``, from a commit),
    ``worktree`` (working tree only, from the index) or ``clean`` (untracked files). ``checkout``
    is not yet one of those: its ``operands`` still have to be told apart, which takes git.
    """

    scope: str
    paths: tuple[str, ...] = ()
    force: bool = False
    flags: tuple[str, ...] = ()


def throwaway_roots() -> tuple[Path, ...]:
    """Folders whose checkouts hold nothing anyone would miss."""
    home = Path.home()
    roots = [Path("/tmp"), home / ".cache", home / ".local/state", home / ".t3"]
    session = Path(os.environ.get("TMPDIR", ""))
    # A temp dir that holds the home directory would exempt every checkout in it.
    if session.is_absolute() and not home.is_relative_to(session):
        roots.append(session)
    return tuple(roots)


def guard(payload: dict) -> dict | None:
    """Deny decision for a Bash PreToolUse payload, or None to leave the call alone."""
    try:
        return _guard(payload)
    except Exception:
        return None


def _guard(payload: dict) -> dict | None:
    if payload.get("hook_event_name") not in (None, "PreToolUse") or payload.get("tool_name") not in (None, "Bash"):
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not vcs_guard.may_discard(command):
        return None
    raw_cwd = payload.get("cwd")
    base = Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd else Path.cwd()
    script = vcs_guard.parse_script(command, base)
    if script is None:
        return None
    deadline = time.monotonic() + BUDGET_SECONDS
    saving: list[Path] = []  # where an earlier command of the script stashes or commits
    for cwd, argv in script:
        words = _unwrap(argv)
        if words is None:
            return None
        if cwd is None:
            continue
        found = vcs_guard._git_subcommand(words, cwd)
        if not isinstance(found, tuple):
            continue
        directory, subcommand, rest = found
        if _saves(subcommand, rest, words, cwd):
            saving.append(directory)
            continue
        discard = _parse(subcommand, rest)
        if discard is None:
            continue
        root = _main_checkout(directory, deadline)
        if root is None or any(_main_checkout(saved, deadline) == root for saved in saving):
            continue
        if discard.scope == "checkout":
            discard = _resolve_checkout(discard, directory, deadline)
            if discard is None:
                continue
        decision = _decide(discard, subcommand, directory, root, deadline)
        if decision:
            return decision
    return None


def _unwrap(argv: list[str]) -> list[str] | None:
    """``argv`` without the words in front of the command; None when those hide a directory change.

    ``vcs_guard`` follows a ``cd`` only as a command of its own, so after ``do cd x`` the directory
    of the later commands is unknown.
    """
    words = argv
    while words and words[0] in _PREFIXES:
        words = vcs_guard._normalize(words[1:])
    if words is not argv and words[:1] in (["cd"], ["pushd"], ["popd"]):
        return None
    return words


def _saves(subcommand: str, rest: list[str], words: list[str], cwd: Path) -> bool:
    """True for a stash or commit, after which the script's discards are taken to be safe."""
    if subcommand == "stash":
        return not _HELP & set(rest) and (not rest or rest[0] in ("push", "save") or rest[0].startswith("-"))
    return subcommand == "commit" and isinstance(vcs_guard.parse_commit(words, cwd), vcs_guard.Commit)


def _options(args: list[str], short_values: str = "",
             long_values: Iterable[str] = ()) -> tuple[list[tuple[str, str | None]], list[str], list[str] | None]:
    """``(options, operands before --, operands after it or None)``; short bundles come apart."""
    options: list[tuple[str, str | None]] = []
    operands: list[str] = []
    words = iter(args)
    for word in words:
        if word == "--":
            return options, operands, list(words)
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            if not equals:
                value = next(words, None) if name in long_values else None
            options.append((name, value))
        elif word.startswith("-") and len(word) > 1:
            for position, letter in enumerate(word[1:], start=1):
                if letter in short_values:
                    options.append((f"-{letter}", word[position + 1:] or next(words, None)))
                    break
                options.append((f"-{letter}", None))
        else:
            operands.append(word)
    return options, operands, None


def _parse(subcommand: str, rest: list[str]) -> Discard | None:
    """What ``git <subcommand> <rest>`` overwrites, or None when it keeps every uncommitted change."""
    if subcommand == "reset":
        names = {name for name, _ in _options(rest)[0]}
        return Discard("all") if "--hard" in names and not names & _HELP else None
    if subcommand == "switch":
        names = {name for name, _ in _options(rest, "cC", ("--create", "--force-create", "--orphan", "--conflict"))[0]}
        return Discard("all") if names & (_FORCE | {"--discard-changes"}) and not names & _HELP else None
    if subcommand == "checkout":
        return _parse_checkout(rest)
    if subcommand == "restore":
        options, before, after = _options(rest, "sU", ("--source", "--conflict", "--pathspec-from-file"))
        names = {name for name, _ in options}
        paths = (*before, *(after or ()))
        staged = bool(names & {"-S", "--staged"})
        worktree = bool(names & {"-W", "--worktree"})
        if not paths or names & _NOT_A_DISCARD or (staged and not worktree):
            return None
        return Discard("head" if staged else "worktree", paths)
    if subcommand == "clean":
        return _parse_clean(rest)
    return None


def _parse_checkout(rest: list[str]) -> Discard | None:
    options, before, after = _options(rest, "bB", ("--orphan", "--conflict", "--pathspec-from-file"))
    names = {name for name, _ in options}
    if names & _NOT_A_DISCARD:
        return None
    force = bool(names & _FORCE)
    switching = Discard("all") if force else None
    if after is not None:
        # ``checkout [<commit>] -- <paths>``; with nothing after ``--`` it only switches.
        return Discard("head" if before else "worktree", tuple(after)) if after else switching
    if not before or names & {"-b", "-B", "--orphan"}:
        return switching
    return Discard("checkout", tuple(before), force)


def _resolve_checkout(discard: Discard, directory: Path, deadline: float) -> Discard | None:
    """``git checkout a b``: ``a`` is a commit (or a branch only origin has) or the first path."""
    first = discard.paths[0]
    revision = first == "-" or any(
        _git(directory, deadline, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").returncode == 0
        for name in (first, f"refs/remotes/origin/{first}"))
    paths = discard.paths[1:] if revision else discard.paths
    if paths:
        return Discard("head" if revision else "worktree", paths)
    return Discard("all") if discard.force else None


def _parse_clean(rest: list[str]) -> Discard | None:
    options, before, after = _options(rest, "e", ("--exclude",))
    names = [name for name, _ in options]
    dry = [name for name in names if name in _DRY_RUN]
    force = sum(name in _FORCE for name in names)
    # ``-X`` removes ignored files alone.
    if (not force or set(names) - _CLEAN_OPTIONS or set(names) & (_HELP | {"-X", "-i", "--interactive"})
            or (dry and dry[-1] != "--no-dry-run")):
        return None
    # Without ``-x`` the dry run lists no ignored file.
    flags = ["-f"] * force + (["-d"] if "-d" in names else [])
    flags += [word for name, value in options if name in ("-e", "--exclude") and value for word in ("-e", value)]
    return Discard("clean", (*before, *(after or ())), flags=tuple(flags))


def _git(directory: Path, deadline: float, *args: str) -> subprocess.CompletedProcess[str]:
    """Read-only git that takes no lock, runs no repository hook program and speaks English."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("git", BUDGET_SECONDS)
    return fix_route.run(["env", "LC_ALL=C", "git", "-C", os.fspath(directory), "--no-optional-locks",
                          "-c", "core.fsmonitor=false", "-c", "core.quotePath=false", *args], timeout=left)


def _main_checkout(directory: Path, deadline: float) -> str | None:
    """The top of the main checkout holding ``directory``, when its uncommitted work matters."""
    found = _git(directory, deadline, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir",
                 "--show-toplevel")
    lines = found.stdout.splitlines()
    if found.returncode != 0 or len(lines) != 3:
        return None
    git_dir, common_dir, top = (os.path.realpath(line) for line in lines)
    # A linked worktree keeps its git dir under the main checkout's ``.git/worktrees``, and so does
    # a submodule checked out inside one.
    if git_dir != common_dir or "/.git/worktrees/" in git_dir:
        return None
    if any(Path(top).is_relative_to(os.path.realpath(root)) for root in throwaway_roots()):
        return None
    return top


def _pathspecs(paths: Iterable[str], directory: Path) -> list[str]:
    """The paths as the shell would hand them to git."""
    expanded: list[str] = []
    for path in map(os.path.expanduser, paths):
        matches = glob.glob(path, root_dir=directory) if any(mark in path for mark in "*?[") else []
        expanded.extend(matches or [path])
    return expanded


def _lost(discard: Discard, directory: Path, deadline: float) -> list[tuple[str, str]]:
    """``(status, path)`` of everything the command would destroy."""
    paths = _pathspecs(discard.paths, directory)
    if discard.scope == "clean":
        listed = _git(directory, deadline, "clean", *discard.flags, "-n", "--", *paths)
        prefix = "Would remove "
        return [("??", line.removeprefix(prefix)) for line in listed.stdout.splitlines()
                if listed.returncode == 0 and line.startswith(prefix)]
    status = _git(directory, deadline, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--no-renames",
                  "--ignore-submodules=all", "--", *paths)
    if status.returncode != 0:
        return []
    entries = [(record[:2], record[3:]) for record in status.stdout.split("\0") if record]
    if discard.scope == "worktree":
        return [(state, path) for state, path in entries if state[1] not in " D" and state not in _UNMERGED]
    # Checking a commit's version out over a conflicted path resolves it.
    skipped = _ONLY_DELETED | (_UNMERGED if discard.scope == "head" else set())
    return [(state, path) for state, path in entries if state not in skipped]


def _decide(discard: Discard, subcommand: str, directory: Path, root: str, deadline: float) -> dict | None:
    lost = _lost(discard, directory, deadline)
    if not lost:
        return None
    names = ", ".join(path if path.isprintable() else repr(path) for _, path in lost[:SHOWN_FILES])
    if len(lost) > SHOWN_FILES:
        names += f" and {len(lost) - SHOWN_FILES} more"
    # ``clean`` lists paths from the folder it runs in; ``status`` from the top.
    where, untracked = (directory, "-u ") if discard.scope == "clean" else (root, "")
    reason = (f"discard: this git {subcommand} would throw away uncommitted work in the main checkout {root}: "
              f"{names}. It may be the user's or another session's. Keep it recoverable, then rerun: "
              f'git -C {where} stash push {untracked}-m "<why>" -- <paths>, or commit it first. '
              "Linked worktrees and throwaway clones are not restricted.")
    if any(state in _UNMERGED for state, _ in lost):
        reason += (" git stash refuses unresolved conflicts: git add those files first, or back out with "
                   "git merge --abort (or rebase --abort), which keeps unrelated changes.")
    return vcs_guard._deny(reason)
