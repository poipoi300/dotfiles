"""Render Claude's native agent adapters from shared role briefs and metadata."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
import re
import stat
import sys
import tempfile
import tomllib

STATE_FILE = "claude-adapter-state.json"


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def load_catalog(roles_dir: Path) -> list[dict]:
    catalog = json.loads((roles_dir / "catalog.json").read_text(encoding="utf-8"))
    if catalog.get("schemaVersion") != 1:
        raise ValueError("Unsupported role catalog schema")
    roles = catalog["roles"]
    seen = set()
    brief_names = set()
    for role in roles:
        name = role["name"]
        if not re.fullmatch(r"[A-Za-z0-9-]+", name) or name.casefold() in seen:
            raise ValueError("Invalid or duplicate role name")
        seen.add(name.casefold())
        if role["brief"].casefold() in brief_names:
            raise ValueError("Duplicate role brief filename")
        brief_names.add(role["brief"].casefold())
        brief = roles_dir / role["brief"]
        if brief.parent.resolve() != roles_dir.resolve() or brief.suffix != ".md" or not brief.is_file():
            raise ValueError(f"Missing or invalid brief for {name}")
        if not isinstance(role["description"], str) or not role["description"].strip():
            raise ValueError(f"Missing description for {name}")
        if role["claude"].get("model") != "inherit":
            raise ValueError(f"Role {name} must inherit the selected model")
        metadata = role["claude"]
        if set(metadata) - {"model", "tools", "skills", "effort", "maxTurns"}:
            raise ValueError(f"Unsupported Claude metadata for {name}")
        if "skills" in metadata and (
            not isinstance(metadata["skills"], list)
            or any(not isinstance(skill, str) or not skill.strip() for skill in metadata["skills"])
        ):
            raise ValueError(f"Claude skills must be a list for {name}")
        if "maxTurns" in metadata and (type(metadata["maxTurns"]) is not int or metadata["maxTurns"] < 1):
            raise ValueError(f"Invalid turn limit for {name}")
        tools = metadata.get("tools", [])
        if isinstance(tools, str):
            tools = [tool.strip() for tool in tools.split(",")]
        if not isinstance(tools, list) or "Read" not in tools:
            raise ValueError(f"Role {name} needs Read access to load its brief")
    return roles


def render_adapter(role: dict, roles_dir: Path) -> bytes:
    metadata = {"name": role["name"], "description": role["description"], **role["claude"]}
    header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in metadata.items())
    body = adapter_instructions(roles_dir, role, "sync_claude.py")
    return f"---\n{header}\n---\n\n{body}".encode("utf-8")


def adapter_instructions(roles_dir: Path, role: dict, renderer: str) -> str:
    """The body every native adapter carries: load the shared brief, follow its contracts."""
    brief = (roles_dir / role["brief"]).absolute().as_posix()
    return (
        f"Generated adapter. Maintain the shared role brief and catalog.json; regenerate with {renderer}.\n\n"
        f"Read the shared role brief at `{brief}` before acting. Follow its complete input, access, "
        "execution, and output contracts together with the task and repository instructions. "
        "Use only tools available in this runtime. If the brief cannot be read, report that blocker.\n"
    )


def markdown_agent_name(path: Path) -> str:
    """The `name` a Markdown agent declares in its YAML front matter, else its file name."""
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    end = next((index for index, line in enumerate(lines[1:], 1) if line.rstrip() in ("---", "...")), None)
    if not lines or lines[0].rstrip() != "---" or end is None:
        return path.stem  # no front matter: a leading rule is not one
    for line in lines[1:end]:
        match = re.fullmatch(r"""(["']?)name\1\s*:(?:\s+(.*?))?\s*""", line)
        if not match:
            continue
        value = match.group(2) or ""
        if value.startswith('"'):
            try:
                # A YAML double-quoted scalar; the adapters write JSON strings, a subset of them.
                name = json.JSONDecoder().raw_decode(value)[0]
            except ValueError:
                name = value.strip('"')
        elif quoted := re.match(r"'((?:[^']|'')*)'", value):
            name = quoted.group(1).replace("''", "'")
        else:
            name = re.sub(r"(?:^|\s+)#.*$", "", value)
        return name.strip() or path.stem
    return path.stem


def toml_agent_name(path: Path) -> str:
    """The `name` a TOML agent declares, else its file name."""
    try:
        name = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("name")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        name = None
    return (name.strip() or path.stem) if isinstance(name, str) else path.stem


def agent_files(agents_dir: Path, suffix: str, *, follow_links: bool) -> Iterator[Path]:
    """The files under `agents_dir` named `*suffix` (case-insensitive), in sorted depth-first order.

    Dot files and dot folders are included because every provider loads dot entries (see README.md).
    Linked folders are entered only with `follow_links`; each real folder is read once, so
    directory cycles end instead of looping, and unreadable folders or unstatable, broken, or
    looping links are skipped. Linked files are always listed, since `is_file` follows them."""
    seen: set[tuple[int, int]] = set()
    suffix_lower = suffix.lower()

    def walk(folder: Path) -> Iterator[Path]:
        try:
            status = folder.stat()
            if (status.st_dev, status.st_ino) in seen:
                return
            seen.add((status.st_dev, status.st_ino))
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            path = Path(entry.path)
            try:
                is_dir = entry.is_dir(follow_symlinks=follow_links)
                is_file = not is_dir and entry.name.lower().endswith(suffix_lower) and path.is_file()
            except OSError:
                continue
            if is_dir:
                yield from walk(path)
            elif is_file:
                yield path

    if agents_dir.is_dir():
        yield from walk(agents_dir)


def refuse_shadowing(agents_dir: Path, adapters: dict[Path, str], suffix: str,
                     declared_name: Callable[[Path], str], *, follow_links: bool,
                     ignored: Iterable[Path] = ()) -> None:
    """Refuse when another agent file in the folder declares a role's name.

    Providers resolve agents by declared name, not by file name, so a hand-written agent (or an
    edited or untracked adapter left behind by a renamed brief) would win over the generated one,
    or lose to it, while the check reports the adapters current. Names compare case-insensitively,
    the way the catalog keeps role names unique. Nested folders and dot entries (dot files and dot
    folders) are searched for every provider, as Claude, Codex and Antigravity read them and Grok
    reads top-level dot files; where a provider does not walk subfolders, this only refuses a file
    it would have ignored. `follow_links` says whether the provider's loader enters linked folders
    (see README.md). Paths in `ignored` are unmodified stale adapters queued for removal."""
    roles = {name.casefold(): name for name in adapters.values()}
    skipped = {path.absolute() for path in (*adapters, *ignored)}
    for path in agent_files(agents_dir, suffix, follow_links=follow_links):
        relative = path.relative_to(agents_dir)
        if path.absolute() in skipped:
            continue
        role = roles.get(declared_name(path).casefold())
        if role is not None:
            raise ValueError(f"{relative.as_posix()} also declares the {role} role; rename or remove it "
                             "so the generated adapter is the only agent with that name")


def read_regular_file(path: Path) -> bytes | None:
    """Read `path` only when it is a regular file, without following a final symlink."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            return stream.read()
    except OSError:
        return None
    finally:
        if descriptor != -1:
            os.close(descriptor)


def load_state(state_path: Path) -> dict[str, str]:
    if state_path.is_symlink():
        # A link, dangling or not, would read or write state outside the roles folder.
        raise ValueError(f"Refusing to write a role adapter or its state through a symlink: {state_path.name}")
    if not state_path.exists():
        return {}
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in state.items()):
        raise ValueError(f"Invalid role adapter state: {state_path.name}")
    return state


def stale_adapters(agents_dir: Path, targets: Iterable[Path], previous: dict[str, str], suffix: str) -> dict[Path, str]:
    """Previously generated adapters in `agents_dir` no longer targeted whose bytes still match state."""
    agents_abs = agents_dir.absolute()
    target_keys = {str(path.absolute()) for path in targets}
    stale: dict[Path, str] = {}
    for recorded, expected in sorted(previous.items()):
        if recorded in target_keys:
            continue
        path = Path(recorded)
        if (not path.is_absolute() or path.parent != agents_abs
                or path.name in ("", ".", "..") or path.name.startswith(".") or not path.name.endswith(suffix)):
            continue
        local = agents_dir / path.name
        if str(local.absolute()) != recorded:
            continue
        content = read_regular_file(local)
        if content is not None and digest(content) == expected:
            stale[local] = expected
    return stale


def remove_stale_adapter(path: Path, expected: str) -> bool:
    """Re-verify `path` is still an unmodified regular file matching `expected` before unlinking.

    Returns True when unlinked, False when already absent, and raises ValueError if modified,
    replaced, or unreadable so the file and adapter state stay preserved for recovery."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    content = read_regular_file(path)
    if content is None or digest(content) != expected:
        raise ValueError(f"Refusing to remove a modified or replaced adapter: {path.name}")
    path.unlink(missing_ok=True)
    return True


def replace_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_adapters(agents_dir: Path, targets: dict[Path, dict], outputs: dict[Path, bytes], state_path: Path,
                   label: str, suffix: str, declared_name: Callable[[Path], str], *, follow_links: bool,
                   write: bool, recognized: dict[str, str] | None = None) -> int:
    """Write changed adapters and remove unmodified stale ones recorded in state.

    Validates symlinks, shadowing (excluding stale adapters that will be removed), and overwrite
    safety before changing any file. `recognized` maps file names to extra digests that may be
    replaced (pre-migration files)."""
    for path in (*outputs, state_path):
        if path.is_symlink():
            # A link, dangling or not, would make the write land outside the agents folder.
            raise ValueError(f"Refusing to write a role adapter or its state through a symlink: {path.name}")
    previous = load_state(state_path)
    stale = stale_adapters(agents_dir, outputs, previous, suffix)
    refuse_shadowing(agents_dir, {path: role["name"] for path, role in targets.items()}, suffix, declared_name,
                     follow_links=follow_links, ignored=stale)
    changed = {path: content for path, content in outputs.items() if not path.exists() or path.read_bytes() != content}
    state = {str(path.absolute()): digest(content) for path, content in outputs.items()}
    state_bytes = (json.dumps(state, indent=2) + "\n").encode("utf-8")
    if not changed and not stale:
        # Files identical to the generated output are this generator's; record them if a
        # previous run wrote the adapters but not its state.
        if write and (state_path.read_bytes() if state_path.exists() else None) != state_bytes:
            replace_file(state_path, state_bytes)
        print(f"All {len(outputs)} {label} role adapters are current.")
        return 0
    if not write:
        parts = []
        if changed:
            parts.append(", ".join(path.name for path in changed))
        if stale:
            parts.append("remove " + ", ".join(path.name for path in stale))
        print(f"{label} role adapters need regeneration: " + "; ".join(parts))
        return 1
    for path in changed:
        accepted = {previous.get(str(path.absolute())), (recognized or {}).get(path.name)}
        if path.exists() and digest(path.read_bytes()) not in accepted:
            raise ValueError(f"Refusing to overwrite an unrecognized or edited adapter: {path.name}")
    for path, content in changed.items():
        replace_file(path, content)
    removed = sum(remove_stale_adapter(path, expected) for path, expected in stale.items())
    replace_file(state_path, state_bytes)
    if changed and removed:
        print(f"Regenerated {len(changed)} and removed {removed} stale {label} role adapters.")
    elif changed:
        print(f"Regenerated {len(changed)} {label} role adapters.")
    elif removed:
        print(f"Removed {removed} stale {label} role adapters.")
    else:
        print(f"All {len(outputs)} {label} role adapters are current.")
    return 0


def synchronize(roles_dir: Path, agents_dir: Path, *, write: bool = False) -> int:
    targets = {agents_dir / role["brief"]: role for role in load_catalog(roles_dir)}
    outputs = {path: render_adapter(role, roles_dir) for path, role in targets.items()}
    # Digests of pre-migration hand-written agents that may be replaced; absent on a fresh machine.
    baseline_path = roles_dir / "migration-baseline.json"
    legacy = json.loads(baseline_path.read_text(encoding="utf-8")).get("legacyAgents", {}) if baseline_path.exists() else {}
    # Claude enters linked folders (see README.md).
    return write_adapters(agents_dir, targets, outputs, roles_dir / STATE_FILE, "Claude", ".md", markdown_agent_name,
                          follow_links=True, write=write, recognized=legacy)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agents-dir", type=Path, default=Path.home() / ".claude/agents")
    parser.add_argument("--write", action="store_true", help="Regenerate recognized adapters; otherwise check only")
    args = parser.parse_args()
    try:
        return synchronize(Path(__file__).absolute().parent, args.agents_dir, write=args.write)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Role adapter error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
