"""Shared native hook behavior. Provider payloads stay at the boundary."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path


def rewrite_shell(payload: dict) -> dict:
    if payload.get("tool_name") != "Bash":
        return {}
    original = payload.get("tool_input")
    if not isinstance(original, dict) or not isinstance(original.get("command"), str):
        return {}
    command = original["command"]
    # Native RTK owns command parsing; the adapter only avoids a second pass
    # for commands that already carry the shared instruction's prefix.
    if re.match(r"^\s*rtk(?:\s|$)", command):
        return {}
    try:
        result = subprocess.run(
            ["rtk", "rewrite", command], check=False, capture_output=True, text=True, encoding="utf-8", timeout=3,
        )
    except OSError:
        # rtk is not installed: leave the command alone instead of reporting a hook failure on every call.
        return {}
    rewritten = result.stdout.strip()
    # RTK returns 3 for a handled rewrite with its default permission verdict.
    # Codex still evaluates the rewritten shell command's permissions.
    if result.returncode not in (0, 3) or not rewritten or rewritten == command:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "updatedInput": {**original, "command": rewritten}}}


_GROK_EVENT_KEYS = {
    "PostToolUse": ("PostToolUse", "post_tool_use", "postToolUse", "afterFileEdit"),
    "Stop": ("Stop", "stop"),
    "SessionStart": ("SessionStart", "session_start", "sessionStart"),
}


def _grok_claude_hooks_enabled(directory: Path, home: Path) -> bool:
    """Whether Grok's Claude compatibility hook scan is enabled (default True; project beats home)."""
    import tomllib
    for path in (directory / ".grok" / "config.toml", home / ".grok" / "config.toml"):
        try:
            config = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        compat = config.get("compat")
        claude = compat.get("claude") if isinstance(compat, dict) else None
        if isinstance(claude, dict) and isinstance(claude.get("hooks"), bool):
            return claude["hooks"]
    return True


def _project_hook_paths(provider: str, directory: Path, home: Path) -> list[Path]:
    if provider == "claude":
        return [directory / ".claude/settings.json", directory / ".claude/settings.local.json"]
    if provider == "codex":
        return [directory / ".codex/hooks.json", directory / ".codex/config.toml"]
    if provider == "antigravity":
        return [directory / f"{root}/hooks.json" for root in (".agents", ".agent", "_agents", "_agent")]
    if provider == "grok":
        paths: list[Path] = []
        hooks_dir = directory / ".grok/hooks"
        try:
            if hooks_dir.is_dir():
                paths.extend(sorted(p for p in hooks_dir.iterdir() if p.suffix == ".json" and p.is_file()))
        except OSError:
            pass
        paths.append(directory / ".grok/config.toml")
        if _grok_claude_hooks_enabled(directory, home):
            paths.extend([directory / ".claude/settings.json", directory / ".claude/settings.local.json"])
        return paths
    return []


def _event_groups(provider: str, config: dict, event: str) -> list[dict]:
    if provider == "antigravity":
        groups: list[dict] = []
        for spec in config.values():
            if not isinstance(spec, dict) or spec.get("enabled") is False:
                continue
            raw = spec.get(event)
            if not isinstance(raw, list):
                continue
            if event in ("PreToolUse", "PostToolUse"):
                groups.extend(item for item in raw if isinstance(item, dict))
            else:
                handlers = [item for item in raw if isinstance(item, dict)]
                if handlers:
                    groups.append({"hooks": handlers})
        return groups
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return []
    keys = _GROK_EVENT_KEYS.get(event, (event,)) if provider == "grok" else (event,)
    groups = []
    for key in keys:
        raw = hooks.get(key)
        if isinstance(raw, list):
            groups.extend(item for item in raw if isinstance(item, dict))
    return groups


def _tool_aliases(provider: str, payload: dict) -> list[str]:
    tool_name = payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else ""
    if provider == "antigravity":
        return {"Edit": ["edit_file"], "Write": ["write_file"]}.get(tool_name, [tool_name] if tool_name else [])
    if provider == "grok":
        native_name = payload.get("toolName") if isinstance(payload.get("toolName"), str) else ""
        if native_name in ("search_replace", "hashline_edit"):
            return [native_name, "Edit", "MultiEdit"]
        if native_name == "write":
            return ["write", "Write"]
        if native_name == "apply_patch" or tool_name == "apply_patch":
            return ["apply_patch", "Edit", "Write"]
        return list(dict.fromkeys(name for name in (native_name, tool_name) if name))
    if tool_name == "apply_patch":
        return [tool_name, "Edit", "Write"]
    return [tool_name] if tool_name else []


def _matcher_matches(matcher: object, aliases: list[str]) -> bool:
    if matcher is None or matcher in ("", "*"):
        return True
    if not isinstance(matcher, str):
        return False
    try:
        return any(re.search(matcher, alias) for alias in aliases)
    except re.error:
        return False


def _is_impeccable_handler(handler: object) -> bool:
    if not isinstance(handler, dict):
        return False
    command = handler.get("command")
    return isinstance(command, str) and "impeccable" in command.lower() and bool(re.search(r"\bhook\b", command))


def matching_project_design_hook(provider: str, payload: dict, home: Path | None = None) -> bool:
    """A project-owned Impeccable hook takes precedence over the user adapter."""
    home = Path.home() if home is None else home
    raw_cwd = payload.get("cwd")
    cwd = Path(raw_cwd).resolve() if isinstance(raw_cwd, str) and raw_cwd.strip() else Path.cwd().resolve()
    event = payload.get("hook_event_name")
    if not isinstance(event, str) or not event:
        return False
    aliases = _tool_aliases(provider, payload)
    resolved_home = home.resolve()
    for directory in (cwd, *cwd.parents):
        if directory == resolved_home:
            continue
        for path in _project_hook_paths(provider, directory, home):
            try:
                if path.suffix == ".toml":
                    import tomllib
                    config = tomllib.loads(path.read_text(encoding="utf-8"))
                else:
                    config = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(config, dict):
                    continue
            except (OSError, ValueError):
                continue
            for group in _event_groups(provider, config, event):
                if event == "PostToolUse" and not _matcher_matches(group.get("matcher", ""), aliases):
                    continue
                handlers = group.get("hooks")
                if isinstance(handlers, list) and any(_is_impeccable_handler(handler) for handler in handlers):
                    return True
                if handlers is None and _is_impeccable_handler(group):
                    return True
    return False


def impeccable_engine(skill: Path) -> Path | None:
    """The engine binary: $IMPECCABLE_BIN, the one shipped beside the skill, then `impeccable` on PATH.

    The engine package installs /usr/bin/impeccable; this deliberately never downloads, because
    hooks run on every edit and must stay fast and offline."""
    override = os.environ.get("IMPECCABLE_BIN")
    if override and os.access(override, os.X_OK):
        return Path(override)
    import platform
    architecture = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    sibling = skill / "scripts" / "bin" / f"linux-{architecture}" / "impeccable"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    found = shutil.which("impeccable")
    return Path(found) if found else None


def design_hook(provider: str, payload: dict, root: Path) -> dict:
    if matching_project_design_hook(provider, payload):
        return {}
    skill = root / "skills" / "impeccable"
    binary = impeccable_engine(skill)
    if binary is None:
        return {"systemMessage": "Impeccable native engine unavailable; use the skill's manual detector fallback."}
    env = {**os.environ, "IMPECCABLE_SKILL_DIR": str(skill), "IMPECCABLE_SELF": str(binary)}
    event = payload.get("hook_event_name")
    result = subprocess.run(
        [str(binary), "hook"], check=False, input=json.dumps(payload), capture_output=True, text=True,
        encoding="utf-8", cwd=payload.get("cwd") or None, env=env,
        timeout=25 if event == "Stop" else 4,
    )
    if result.returncode != 0:
        return {"systemMessage": "Impeccable native hook failed; use the skill's manual detector fallback."}
    output = json.loads(result.stdout) if result.stdout.strip() else {}
    return output if isinstance(output, dict) else {}


def record_marker(provider: str, payload: dict, state: Path) -> None:
    """Local Delta-style boundaries only; never persist prompts, tool input, or replies."""
    event = payload.get("hook_event_name")
    if event not in ("SessionStart", "PostToolUse", "Stop"):
        return
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return
    key = hashlib.sha256(f"{provider}:{session}".encode()).hexdigest()[:24]
    directory = state / "markers" / key
    directory.mkdir(parents=True, exist_ok=True)
    row = {"schema_version": 1, "provider": provider, "event": event, "at": time.time()}
    if event == "SessionStart" and payload.get("source") in ("startup", "resume", "clear", "compact", "fork"):
        row["source"] = payload["source"]
    if event == "Stop":
        row["continued"] = payload.get("stop_hook_active") is True
    # UUID filenames avoid contention between simultaneous tools or providers.
    path = directory / f"{time.time_ns()}-{uuid.uuid4().hex[:8]}.json"
    path.write_text(json.dumps(row), encoding="utf-8")
