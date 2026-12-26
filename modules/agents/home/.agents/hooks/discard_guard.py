"""Deny a shell command that would throw away uncommitted work in a main checkout.

A main checkout (not a linked worktree) holds the user's own edits and those of other sessions,
and ``git reset --hard``, ``checkout``/``restore`` of the working tree, ``checkout -f``,
``switch --discard-changes`` and ``clean -f`` drop them for good. PreToolUse denies one only when
it would really lose something there, and the reason says how to keep it: stash or commit. An
``add``, ``commit`` or ``stash`` earlier in the same script excuses only what it takes.
Linked worktrees and throwaway clones are not restricted. Ignored files never count.

Threat model, as ``vcs_guard``, whose shell parsing this reuses: it steers well-meaning agents and
is not a security boundary. Whatever it cannot parse, follow or check in time is allowed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import shlex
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
_INTENT_TO_ADD = " A"
_STAGES_NOTHING = _HELP | {"-n", "--dry-run", "-p", "--patch", "-i", "--interactive", "-e", "--edit",
                           "-N", "--intent-to-add"}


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
    source: bool = False  # ``restore --source``


@dataclass(frozen=True)
class Save:
    """What an earlier ``git add``, ``commit`` or ``stash`` of the script takes."""

    kind: str
    directory: Path
    paths: tuple[str, ...] = ()  # none named: every path
    untracked: bool = False  # ``add`` without ``-u``; ``stash`` with ``-u`` or ``-a``
    index_only: bool = False  # ``commit`` without ``-a`` or paths; ``stash -S``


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
    saves: list[Save] = []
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
        if subcommand in ("add", "commit", "stash"):
            if subcommand == "stash" and rest[:1] in (["pop"], ["apply"]):
                saves = [save for save in saves if save.kind != "stash"]
            saves.extend(_saves(subcommand, rest, words, directory, cwd))
            continue
        discard = _parse(subcommand, rest)
        if discard is None:
            continue
        root = _main_checkout(directory, deadline)
        if root is None:
            continue
        if discard.scope == "checkout":
            discard = _resolve_checkout(discard, directory, deadline)
            if discard is None:
                continue
        lost = _unsaved(_lost(discard, directory, root, deadline), saves, discard, root, deadline)
        if lost:
            return _deny(lost, subcommand, root)
    return None


def _unwrap(argv: list[str]) -> list[str] | None:
    """``argv`` without the words in front of the command.

    ``[]`` when the command's repository is unknown (``env GIT_DIR=x git``). None when the folder of
    the later commands is too: after ``export GIT_DIR=x``, or ``do cd x``, since ``vcs_guard``
    follows a ``cd`` only as a command of its own.
    """
    if argv[:1] == ["export"] and vcs_guard._env_assigns_git_location(argv[1:]):
        return None
    words = argv
    while words and words[0] in _PREFIXES:
        if vcs_guard._env_assigns_git_location(words[1:]):
            return []
        words = vcs_guard._normalize(words[1:])
    if words is not argv and words[:1] in (["cd"], ["pushd"], ["popd"]):
        return None
    return words


def _saves(subcommand: str, rest: list[str], words: list[str], directory: Path, cwd: Path) -> list[Save]:
    """What a ``git add``, ``commit`` or ``stash`` takes. A pathspec that cannot be read counts as
    every path."""
    if subcommand == "add":
        options, before, after = _options(rest, long_values=("--chmod", "--pathspec-from-file"))
        names = {name for name, _ in options}
        update = bool(names & {"-u", "--update"})
        operands = (*before, *(after or ()))
        if names & _STAGES_NOTHING or not (operands or update or names & {"-A", "--all", "--pathspec-from-file"}):
            return []
        return [Save("add", directory, _known(operands, names), untracked=not update)]
    if subcommand == "commit":
        if not isinstance(vcs_guard.parse_commit(words, cwd), vcs_guard.Commit):
            return []
        long_values = [name for name in vcs_guard._COMMIT_VALUES if name.startswith("--")]
        options, before, after = _options(rest, "mFCct", long_values)
        names = {name for name, _ in options}
        if names & {"-p", "--patch", "--interactive"}:
            return []
        operands = (*before, *(after or ()))
        if operands and names & {"-i", "--include"}:
            return [Save("add", directory, _known(operands, names), untracked=True),
                    Save("commit", directory, index_only=True)]
        index_only = not (operands or names & {"-a", "--all", "--pathspec-from-file"})
        return [Save("commit", directory, _known(operands, names), index_only=index_only)]
    if rest[:1] in (["push"], ["save"]):
        args = rest[1:]
    elif not rest or rest[0].startswith("-"):
        args = rest
    else:
        return []
    options, before, after = _options(args, "m", ("--message", "--pathspec-from-file"))
    names = {name for name, _ in options}
    if names & (_HELP | {"-p", "--patch"}):
        return []
    # ``stash save`` takes a message where ``push`` takes paths.
    operands = () if rest[:1] == ["save"] else (*before, *(after or ()))
    return [Save("stash", directory, _known(operands, names),
                 untracked=bool(names & {"-u", "--include-untracked", "-a", "--all"}),
                 index_only=bool(names & {"-S", "--staged"}))]


def _known(operands: tuple[str, ...], names: set[str]) -> tuple[str, ...]:
    unknown = "--pathspec-from-file" in names or any("$" in operand for operand in operands)
    return () if unknown else operands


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
        return Discard("head" if staged else "worktree", paths, source=bool(names & {"-s", "--source"}))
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


def _status(directory: Path, deadline: float, untracked: str, paths: Iterable[str]) -> list[tuple[str, str]]:
    """``(status, path from the top)`` of the entries the pathspecs match."""
    found = _git(directory, deadline, "status", "--porcelain=v1", "-z", f"--untracked-files={untracked}",
                 "--no-renames", "--ignore-submodules=all", "--", *map(os.path.expanduser, paths))
    if found.returncode != 0:
        return []
    return [(record[:2], record[3:]) for record in found.stdout.split("\0") if record]


def _lost(discard: Discard, directory: Path, root: str, deadline: float) -> list[tuple[str, str]]:
    """``(status, path from the top)`` of everything the command would destroy."""
    if discard.scope == "clean":
        return _cleaned(discard, directory, root, deadline)
    entries = _status(directory, deadline, "no", discard.paths)

    def removed_but_there(state: str, path: str) -> bool:
        """``git rm --cached``: the file on disk, edits and all, is what a commit's version overwrites."""
        return state == "D " and os.path.lexists(os.path.join(root, path))

    if discard.scope == "worktree":
        return [(state, path) for state, path in entries
                if (state[1] not in " D" and state not in _UNMERGED)
                or (discard.source and removed_but_there(state, path))]
    # Checking a commit's version out over a conflicted path resolves it. Bringing back a file that
    # is gone from disk loses nothing.
    skipped = {" D"} | (_UNMERGED if discard.scope == "head" else set())
    return [(state, path) for state, path in entries
            if state not in skipped and (state != "D " or removed_but_there(state, path))]


def _cleaned(discard: Discard, directory: Path, root: str, deadline: float) -> list[tuple[str, str]]:
    """The untracked files ``git clean`` would delete, as its own dry run names them."""
    paths = [os.path.expanduser(path) for path in discard.paths]
    listed = _git(directory, deadline, "clean", *discard.flags, "-n", "--", *paths)
    prefix = "Would remove "
    entries = {line.removeprefix(prefix) for line in listed.stdout.splitlines() if line.startswith(prefix)}
    if listed.returncode != 0 or not entries:
        return []
    # The dry run also names directories that hold no file: nothing to lose, and nothing to stash.
    found = _git(directory, deadline, "ls-files", "-z", "--others", "--exclude-standard", "--", *paths)
    folders = tuple(entry for entry in entries if entry.endswith("/"))
    files = [name for name in found.stdout.split("\0") if name and (name in entries or name.startswith(folders))]
    # git quotes a name with unusual characters, which then matches nothing: take those as printed.
    files += [entry for entry in entries if entry.startswith('"')]
    below = os.path.relpath(os.path.realpath(directory), root)
    return [("??", os.path.normpath(os.path.join(below, name)) + ("/" if name.endswith("/") else ""))
            for name in sorted(files)]


def _unsaved(lost: list[tuple[str, str]], saves: list[Save], discard: Discard, root: str,
             deadline: float) -> list[tuple[str, str]]:
    """``lost`` less what the script's earlier commands take."""
    staged: set[str] = set()
    for save in saves:
        if not lost or _main_checkout(save.directory, deadline) != root:
            continue
        named = {path for _, path in _status(save.directory, deadline, "all", save.paths)} if save.paths else None
        within = [(state, path) for state, path in lost if named is None or path in named]
        if save.kind == "add":
            staged.update(path for state, path in within if save.untracked or state != "??")
            continue
        taken = {(state, path) for state, path in within if _takes(save, state, path, path in staged)}
        lost = [entry for entry in lost if entry not in taken]
    # ``clean`` leaves what the index holds.
    if discard.scope == "clean":
        return [(state, path) for state, path in lost if path not in staged]
    return lost


def _takes(save: Save, state: str, path: str, added: bool) -> bool:
    """Whether a commit or stash that names ``path`` keeps its changes."""
    staged_alone = state[1] == " " and state != "??"
    if save.kind == "commit":
        if save.index_only:
            return added or staged_alone
        return added or state != "??"
    # ``stash`` skips nested repositories, and fails on a conflicted or intent-to-add file.
    if path.endswith("/") or (not added and (state in _UNMERGED or state == _INTENT_TO_ADD)):
        return False
    if save.index_only:
        return added or staged_alone
    # A path removed from the index is one ``stash push -- <path>`` finds only with ``-u``.
    if state == "??" or (state == "D " and save.paths):
        return added or save.untracked
    return True


def _deny(lost: list[tuple[str, str]], subcommand: str, root: str) -> dict:
    names = ", ".join(path if path.isprintable() else repr(path) for _, path in lost[:SHOWN_FILES])
    if len(lost) > SHOWN_FILES:
        names += f" and {len(lost) - SHOWN_FILES} more"
    states = {state for state, _ in lost}
    untracked = "-u " if "??" in states else ""
    # A path removed from the index is one only a whole stash is sure to take.
    paths = "" if "D " in states else " -- <paths>"
    reason = (f"discard: this git {subcommand} would throw away uncommitted work in the main checkout {root}: "
              f"{names}. It may be the user's or another session's. Keep it recoverable, then rerun: "
              f'git -C {shlex.quote(root)} stash push {untracked}-m "<why>"{paths}, or commit it first. '
              "Linked worktrees and throwaway clones are not restricted.")
    if states & (_UNMERGED | {_INTENT_TO_ADD}):
        reason += " git stash refuses conflicted and intent-to-add files: git add those first."
    if states & _UNMERGED:
        reason += " Or back out with git merge --abort (or rebase --abort), which keeps unrelated changes."
    if any(path.endswith("/") for _, path in lost):
        reason += " git stash leaves nested repositories: move them aside, or clean without the second -f."
    return vcs_guard._deny(reason)
