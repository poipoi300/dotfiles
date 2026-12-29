"""Stdlib-only manifest loader, playbook hints for prompts and tool calls, and cooperative rbw shell guardrail.

Run as a script, it reads shell text on stdin and prints what the rbw guardrail decides, without running
any of it. Text in a quoted heredoc is data to the guardrail, so test cases pass the live hook unchanged:

    python3 -I -B ~/.agents/hooks/app_router.py --lines <<'EOF'
    rbw get example
    rbw unlocked
    EOF
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import tomllib
import unicodedata
from urllib.parse import urlsplit
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vcs_guard

# Single owner for T3 preview tool names shared by registration, normalization, and extraction.
BROWSER_PREVIEW_TOOLS = ("preview_open", "preview_navigate")
BROWSER_TOOL_NAMES = ("tool_call", *BROWSER_PREVIEW_TOOLS)
_T3_SLUGS = ("t3-code", "t3_code")
ANTIGRAVITY_BROWSER_TOOL_MAP = {
    f"mcp_t3-code_{name}": f"mcp__t3-code__{name}" for name in BROWSER_TOOL_NAMES
}
BROWSER_TOOL_MATCHER = rf"^mcp__t3[-_]code__(?:{'|'.join(BROWSER_TOOL_NAMES)})$"
_DIRECT_PREVIEW_TOOLS = frozenset(
    f"mcp__{slug}__{name}" for slug in _T3_SLUGS for name in BROWSER_PREVIEW_TOOLS
)
_DISPATCH_TOOLS = frozenset(f"mcp__{slug}__tool_call" for slug in _T3_SLUGS)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>'\"`)\]]+", re.IGNORECASE)
_RBW_WORD_RE = re.compile(r"\brbw\b")
_RBW_TOKEN_RE = re.compile(r"(?:^|[\s/'\"=])rbw(?:$|[\s'\"])")
_COMBINING_CATEGORY = "Mn"

_APP_KEYS = frozenset({"id", "description", "requires", "triggers", "stop", "account_defaults"})
_SKILL_KEYS = frozenset({"id", "description", "triggers", "stop"})
_APP_TRIGGER_KEYS = frozenset({"exact", "weak", "domains", "binaries", "repos", "tools"})
_ACCOUNT_TRIGGER_KEYS = frozenset({"exact", "weak", "domains", "repos"})
_ACCOUNT_DEFAULTS_KEYS = frozenset({"preferences", "procedures", "settings"})
_ACCOUNT_KEYS = frozenset({
    "id", "label", "url", "vault_item", "vault_user", "vault_folder",
    "triggers", "preferences", "procedures", "settings",
})
_SCALAR_TYPES = (str, int, float, bool)

# Apps that sign in require this alias; `apps/config.toml` names the manager app it resolves to.
PASSWORD_MANAGER_ALIAS = "password-manager"
DEFAULT_PASSWORD_MANAGER = "vaultwarden"
APPS_CONFIG_FILE = "config.toml"

_CONTROL_KEYWORDS = frozenset({
    "if", "then", "elif", "else", "do", "while", "until", "coproc", "{", "}", "!",
})
_URL_RUNNER_BINARIES = frozenset({
    "curl", "wget", "http", "xh", "lynx", "w3m", "playwright",
    "chromium", "chromium-browser", "google-chrome", "firefox", "zen-browser", "zen", "vw", "brave",
    "xdg-open", "python", "python3", "uv", "node", "bun", "deno",
})
_NON_URL_VALUE_FLAGS = frozenset({
    "-A", "--user-agent", "-H", "--header", "-e", "--referer",
    "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode",
    "-F", "--form", "-b", "--cookie", "-c", "--cookie-jar",
    "-o", "--output", "-w", "--write-out", "-u", "--user", "-x", "--proxy",
})
_RBW_ALLOWED_SUBS = frozenset({"unlocked", "lock"})
_RBW_HELP_SUBCOMMAND_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_RBW_HELP_FLAGS = frozenset({"--help", "-h"})
_RBW_VERSION_FLAGS = frozenset({"--version", "-V"})
_RBW_PROSE_ALLOW = frozenset({
    "echo", "printf", "git", "gh", "rg", "grep", "egrep", "fgrep",
    "cat", "head", "tail", "less", "more", "sed", "awk", "cut",
    "sort", "uniq", "wc", "tr", "tee", "diff", "bat", "ls", "stat",
    "file", "test", "[",
})

RBW_DENY_MESSAGE = (
    "Direct rbw command blocked by the cooperative secret-exposure guardrail. "
    "Use `vw` instead: `vw status` for the lock state, `vw list` to find an item, `vw exec` to hand a program a secret, "
    "`vw get <id>` to read one field, and `vw add`/`vw edit` to write items (`playbook vaultwarden`). "
    "Only the user runs `rbw config set`, `rbw login`, and `rbw unlock`, in their own terminal. "
    "To test this guard itself, pass the command as text: `python3 -I -B ~/.agents/hooks/app_router.py <<'EOF'` "
    "prints its verdict and runs nothing."
)

# `~/.local/bin/playbook` runs the `apps` skill's `apps.py`, which prints playbooks through `render_playbooks`.
# Antigravity shows an agent only the last 8,000 characters of a command's output.
OPEN_COMMAND = "playbook"
MAX_RENDER_CHARS = 7_500

SESSION_RETENTION_SECONDS = 7 * 86400
LOG_ROTATE_BYTES = 2 * 1024 * 1024
LOCK_TIMEOUT_SECONDS = 0.5
LOCK_POLL_SECONDS = 0.02
SESSIONS_DIR = "router-sessions"
SESSIONS_LOCK = "router-sessions.lock"
LOG_FILE = "router-log.jsonl"
LOG_BACKUP = "router-log.jsonl.1"
LOG_LOCK = "router-log.lock"


class ManifestError(ValueError):
    """Raised when an app or account manifest violates the schema."""


@dataclass(frozen=True)
class TriggerSet:
    exact: tuple[str, ...] = ()
    weak: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    binaries: tuple[str, ...] = ()
    repos: tuple[Path, ...] = ()
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccountDefaults:
    preferences: tuple[str, ...] = ()
    procedures: tuple[str, ...] = ()
    settings: dict[str, str | int | float | bool] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.settings is None:
            object.__setattr__(self, "settings", {})


@dataclass(frozen=True)
class AccountSpec:
    app_id: str
    id: str
    label: str
    url: str | None
    vault_item: str | None
    vault_user: str | None
    vault_folder: str | None
    triggers: TriggerSet
    preferences: tuple[str, ...]
    procedures: tuple[str, ...]
    settings: dict[str, str | int | float | bool]
    path: Path


@dataclass(frozen=True)
class AppManifest:
    id: str
    description: str
    requires: tuple[str, ...]
    triggers: TriggerSet
    account_defaults: AccountDefaults
    accounts: dict[str, AccountSpec]
    body: str
    path: Path
    is_skill: bool = False
    stop: str | None = None

    @property
    def display_path(self) -> str:
        directory = "skills" if self.is_skill else "apps"
        return f"~/.agents/{directory}/{self.id}/APP.md"


@dataclass(frozen=True)
class HintTarget:
    target_id: str
    description: str
    reason: str = "keyword match"


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    full_targets: tuple[tuple[str, str | None], ...]
    hint_targets: tuple[HintTarget, ...]
    signals: tuple[str, ...]
    reasons: tuple[str, ...] = ()  # why each full target matched


@dataclass(frozen=True)
class ToolRoute:
    context: str
    should_deny: bool


def normalize_text(text: str) -> str:
    """Fold Unicode accents (NFKD) and lowercase for deterministic phrase matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != _COMBINING_CATEGORY)
    return stripped.casefold()


def normalize_url_host(raw: str, *, require_https: bool = False) -> str:
    """Return the normalized lowercase hostname for a URL (no port or trailing dot)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ManifestError("URL must be a non-empty string")
    try:
        parsed = urlsplit(raw.strip())
        username = parsed.username
        password = parsed.password
        raw_host = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ManifestError("Malformed URL") from None
    if username is not None or password is not None:
        raise ManifestError("URL must not include credentials")
    scheme = parsed.scheme.lower()
    if require_https and scheme != "https":
        raise ManifestError("URL must use https")
    if not require_https and scheme not in ("http", "https"):
        raise ManifestError("Unsupported URL scheme")
    if not raw_host:
        raise ManifestError("URL is missing a hostname")
    host = raw_host.lower().rstrip(".")
    if not host:
        raise ManifestError("URL hostname is empty")
    return host


def _validate_id(value: object, expected: str, kind: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ManifestError(f"Invalid {kind} id: {value!r}")
    if value != expected:
        raise ManifestError(f"{kind} id {value!r} does not match name {expected!r}")
    return value


def _check_keys(table: object, allowed: frozenset[str], context: str) -> dict:
    if not isinstance(table, dict):
        raise ManifestError(f"{context} must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ManifestError(f"Unknown keys in {context}: {', '.join(unknown)}")
    return table


def _string_list(value: object, context: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ManifestError(f"{context} must be a list of strings")
    cleaned: list[str] = []
    for item in value:
        stripped = item.strip()
        if not stripped:
            raise ManifestError(f"{context} must not contain empty strings")
        cleaned.append(stripped)
    return tuple(cleaned)


def _optional_str(value: object, context: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{context} must be a non-empty string")
    return value.strip()


def _dedupe_order(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _normalize_domain_pattern(raw: str, context: str) -> str:
    value = raw.strip().lower().rstrip(".")
    leading_dot = value.startswith(".")
    core = value[1:] if leading_dot else value
    if not core or "://" in core or "/" in core or ":" in core or any(ch.isspace() for ch in core):
        raise ManifestError(f"Invalid domain trigger {raw!r} in {context}")
    return f".{core}" if leading_dot else core


def _parse_triggers(raw: object, allowed: frozenset[str], context: str, extra_domains: Iterable[str] = ()) -> TriggerSet:
    if raw is None:
        domains = _dedupe_order(extra_domains)
        return TriggerSet(domains=domains)
    table = _check_keys(raw, allowed, context)
    exact = _string_list(table.get("exact"), f"{context}.exact")
    weak = _string_list(table.get("weak"), f"{context}.weak")
    domains_raw = [_normalize_domain_pattern(d, f"{context}.domains") for d in _string_list(table.get("domains"), f"{context}.domains")]
    domains = _dedupe_order((*extra_domains, *domains_raw))
    binaries = _string_list(table.get("binaries"), f"{context}.binaries") if "binaries" in allowed else ()
    for binary in binaries:
        if "/" in binary or "\\" in binary:
            raise ManifestError(f"Binary trigger {binary!r} in {context}.binaries must be a basename")
    repos_raw = _string_list(table.get("repos"), f"{context}.repos")
    try:
        repos = tuple(dict.fromkeys(Path(item).expanduser().resolve() for item in repos_raw))
    except (OSError, RuntimeError, ValueError) as error:
        raise ManifestError(f"Cannot resolve repository trigger in {context}.repos") from error
    tools = _string_list(table.get("tools"), f"{context}.tools")
    for tool in tools:
        if tool not in BROWSER_PREVIEW_TOOLS:
            raise ManifestError(f"Tool trigger {tool!r} in {context}.tools must be one of {', '.join(BROWSER_PREVIEW_TOOLS)}")
    return TriggerSet(exact=exact, weak=weak, domains=domains, binaries=binaries, repos=repos, tools=tools)


def _parse_settings(raw: object, context: str) -> dict[str, str | int | float | bool]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ManifestError(f"{context} must be a table")
    result: dict[str, str | int | float | bool] = {}
    for key, value in raw.items():
        if not isinstance(value, _SCALAR_TYPES):
            raise ManifestError(f"{context}.{key} must be a scalar value")
        result[key] = value
    return result


def parse_toml_frontmatter(text: str, path: Path) -> tuple[dict, str]:
    """Parse ``+++``-delimited TOML frontmatter and return ``(metadata, markdown_body)``."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        raise ManifestError(f"{path}: missing opening '+++' TOML frontmatter delimiter")
    end_index = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "+++":
            end_index = idx
            break
    if end_index is None:
        raise ManifestError(f"{path}: missing closing '+++' TOML frontmatter delimiter")
    try:
        metadata = tomllib.loads("\n".join(lines[1:end_index]))
    except tomllib.TOMLDecodeError as error:
        raise ManifestError(f"{path}: invalid TOML frontmatter: {error}") from None
    body = "\n".join(lines[end_index + 1:]).strip()
    return metadata, body


def _load_account_file(app_id: str, path: Path, defaults: AccountDefaults) -> AccountSpec:
    stem = path.stem
    _validate_id(stem, stem, "account filename")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ManifestError(f"{path}: cannot parse TOML: {error}") from None
    table = _check_keys(raw, _ACCOUNT_KEYS, str(path))
    account_id = _validate_id(table.get("id"), stem, "account")
    label = _optional_str(table.get("label"), f"{path}.label")
    if label is None:
        raise ManifestError(f"{path}: missing required 'label'")
    url = _optional_str(table.get("url"), f"{path}.url")
    extra_domains = (normalize_url_host(url, require_https=True),) if url is not None else ()
    triggers = _parse_triggers(table.get("triggers"), _ACCOUNT_TRIGGER_KEYS, f"{path}.triggers", extra_domains)
    preferences = _dedupe_order((*defaults.preferences, *_string_list(table.get("preferences"), f"{path}.preferences")))
    procedures = _dedupe_order((*defaults.procedures, *_string_list(table.get("procedures"), f"{path}.procedures")))
    settings = {**defaults.settings, **_parse_settings(table.get("settings"), f"{path}.settings")}
    return AccountSpec(
        app_id=app_id,
        id=account_id,
        label=label,
        url=url,
        vault_item=_optional_str(table.get("vault_item"), f"{path}.vault_item"),
        vault_user=_optional_str(table.get("vault_user"), f"{path}.vault_user"),
        vault_folder=_optional_str(table.get("vault_folder"), f"{path}.vault_folder"),
        triggers=triggers,
        preferences=preferences,
        procedures=procedures,
        settings=settings,
        path=path,
    )


def _load_app_dir(app_dir: Path, *, is_skill: bool = False) -> AppManifest:
    if app_dir.is_symlink():
        raise ManifestError(f"{app_dir}: app directory must not be a symlink")
    if not app_dir.is_dir():
        raise ManifestError(f"{app_dir}: expected app directory")
    app_name = app_dir.name
    _validate_id(app_name, app_name, "app directory")
    manifest_path = app_dir / "APP.md"
    if not manifest_path.is_file():
        raise ManifestError(f"{app_dir}: missing APP.md")
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ManifestError(f"{manifest_path}: unreadable: {error}") from None
    metadata, body = parse_toml_frontmatter(text, manifest_path)
    table = _check_keys(metadata, _SKILL_KEYS if is_skill else _APP_KEYS, str(manifest_path))
    app_id = _validate_id(table.get("id"), app_name, "app")
    description = _optional_str(table.get("description"), f"{manifest_path}.description")
    if description is None:
        raise ManifestError(f"{manifest_path}: missing required 'description'")
    requires = _string_list(table.get("requires"), f"{manifest_path}.requires")
    for dep in requires:
        _validate_id(dep, dep, "requires target")
    triggers = _parse_triggers(table.get("triggers"), _APP_TRIGGER_KEYS, f"{manifest_path}.triggers")
    stop = _optional_str(table.get("stop"), f"{manifest_path}.stop")
    if (stop is None) != (not triggers.tools):
        raise ManifestError(f"{manifest_path}: 'stop' and tool triggers need each other: the text is why the call was refused")
    if is_skill and triggers == TriggerSet():
        raise ManifestError(f"{manifest_path}: routed skills need at least one trigger")
    defaults_raw = table.get("account_defaults")
    if defaults_raw is None:
        defaults = AccountDefaults()
    else:
        dtable = _check_keys(defaults_raw, _ACCOUNT_DEFAULTS_KEYS, f"{manifest_path}.account_defaults")
        defaults = AccountDefaults(
            preferences=_string_list(dtable.get("preferences"), f"{manifest_path}.account_defaults.preferences"),
            procedures=_string_list(dtable.get("procedures"), f"{manifest_path}.account_defaults.procedures"),
            settings=_parse_settings(dtable.get("settings"), f"{manifest_path}.account_defaults.settings"),
        )
    accounts: dict[str, AccountSpec] = {}
    accounts_dir = app_dir / "accounts"
    if not is_skill and accounts_dir.is_symlink():
        raise ManifestError(f"{accounts_dir}: accounts directory must not be a symlink")
    if not is_skill and accounts_dir.is_dir():
        for entry in sorted(accounts_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if entry.suffix != ".toml" or not entry.is_file():
                raise ManifestError(f"{entry}: accounts directory may contain only .toml files")
            spec = _load_account_file(app_id, entry, defaults)
            accounts[spec.id] = spec
    return AppManifest(
        id=app_id,
        description=description,
        requires=requires,
        triggers=triggers,
        account_defaults=defaults,
        accounts=accounts,
        body=body,
        path=manifest_path,
        is_skill=is_skill,
        stop=stop,
    )


def _check_requires_graph(manifests: dict[str, AppManifest]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(app_id: str) -> None:
        if app_id in visited:
            return
        if app_id in visiting:
            raise ManifestError(f"Dependency cycle involving app {app_id!r}")
        visiting.add(app_id)
        for dep in manifests[app_id].requires:
            if dep not in manifests:
                raise ManifestError(f"App {app_id!r} requires missing app {dep!r}")
            visit(dep)
        visiting.remove(app_id)
        visited.add(app_id)

    for app_id in sorted(manifests):
        visit(app_id)


def _load_catalog(apps_root: Path, skills_root: Path | None, *, strict: bool) -> dict[str, AppManifest]:
    manifests: dict[str, AppManifest] = {}
    for root, is_skill in ((apps_root, False), (skills_root, True)):
        if root is None or not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            if strict:
                raise
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.name == "__pycache__" or not entry.is_dir():
                continue
            if is_skill and not (entry / "APP.md").is_file():
                continue
            try:
                manifest = _load_app_dir(entry, is_skill=is_skill)
            except ManifestError:
                if strict:
                    raise
                continue
            manifests.setdefault(manifest.id, manifest)
    return manifests


def configured_password_manager(apps_root: Path) -> str:
    """Return the app id `apps/config.toml` names as password manager, or the default."""
    path = apps_root / APPS_CONFIG_FILE
    if not path.is_file():
        return DEFAULT_PASSWORD_MANAGER
    try:
        table = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ManifestError(f"{path}: unreadable: {error}") from None
    _check_keys(table, frozenset({"password_manager"}), str(path))
    manager = table.get("password_manager", DEFAULT_PASSWORD_MANAGER)
    if not isinstance(manager, str) or not _ID_RE.fullmatch(manager):
        raise ManifestError(f"{path}: password_manager must be an app id")
    return manager


def _resolve_password_manager(manifests: dict[str, AppManifest], apps_root: Path, *, strict: bool) -> dict[str, AppManifest]:
    """Point every ``password-manager`` requirement at the configured manager app.

    Strict validation raises on a bad config, a missing manager, or an app claiming the alias id.
    Live routing drops the alias instead, so apps still route without a manager playbook.
    """
    if PASSWORD_MANAGER_ALIAS in manifests:
        if strict:
            raise ManifestError(f"App id {PASSWORD_MANAGER_ALIAS!r} is reserved for the configured password manager")
        manifests = {app_id: m for app_id, m in manifests.items() if app_id != PASSWORD_MANAGER_ALIAS}
    needed = any(PASSWORD_MANAGER_ALIAS in m.requires for m in manifests.values())
    if not (needed or strict):
        return manifests
    try:
        manager: str | None = configured_password_manager(apps_root)
    except ManifestError:
        if strict:
            raise
        manager = None
    if not needed:
        return manifests
    if manager is not None and manager not in manifests:
        if strict:
            raise ManifestError(f"Configured password manager {manager!r} has no app playbook")
        manager = None
    resolved: dict[str, AppManifest] = {}
    for app_id, manifest in manifests.items():
        if PASSWORD_MANAGER_ALIAS in manifest.requires:
            deps = (manager if dep == PASSWORD_MANAGER_ALIAS else dep for dep in manifest.requires)
            manifest = replace(manifest, requires=_dedupe_order(d for d in deps if d is not None and d != app_id))
        resolved[app_id] = manifest
    return resolved


def validate_all(apps_root: Path, *, skills_root: Path | None = None) -> dict[str, AppManifest]:
    """Strictly validate apps, accounts, and any opted-in shared skills."""
    manifests = _resolve_password_manager(_load_catalog(apps_root, skills_root, strict=True), apps_root, strict=True)
    _check_requires_graph(manifests)
    return manifests


def _has_valid_requires(manifests: dict[str, AppManifest], start_id: str) -> bool:
    """True when ``start_id`` and its full transitive ``requires`` closure exist without cycles."""
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(app_id: str) -> bool:
        if app_id in visited:
            return True
        if app_id in visiting or app_id not in manifests:
            return False
        visiting.add(app_id)
        for dep in manifests[app_id].requires:
            if not visit(dep):
                return False
        visiting.remove(app_id)
        visited.add(app_id)
        return True

    return visit(start_id)


def load_manifests(apps_root: Path, *, skills_root: Path | None = None) -> dict[str, AppManifest]:
    """Load valid apps and opted-in skills, giving apps precedence on ID collisions."""
    manifests = _resolve_password_manager(_load_catalog(apps_root, skills_root, strict=False), apps_root, strict=False)
    return {app_id: manifest for app_id, manifest in manifests.items() if _has_valid_requires(manifests, app_id)}


def load_account(apps_root: Path, app_id: str, account_id: str) -> AccountSpec:
    """Strictly load one merged account specification for ``app_id``/``account_id``."""
    _validate_id(app_id, app_id, "app")
    _validate_id(account_id, account_id, "account")
    manifest = _load_app_dir(apps_root / app_id)
    if account_id not in manifest.accounts:
        raise ManifestError(f"Unknown account {account_id!r} for app {app_id!r}")
    return manifest.accounts[account_id]


def list_accounts(apps_root: Path, app_id: str) -> list[AccountSpec]:
    """Strictly load all merged account specifications for ``app_id`` sorted by ID."""
    _validate_id(app_id, app_id, "app")
    manifest = _load_app_dir(apps_root / app_id)
    return [manifest.accounts[key] for key in sorted(manifest.accounts)]


def _phrase_matches(normalized_haystack: str, phrase: str, *, allow_suffix: bool = False) -> bool:
    if allow_suffix and phrase.startswith("."):
        suffix = re.escape(normalize_text(phrase))
        return re.search(suffix + r"(?![\w/\\-]|\.+\w)", normalized_haystack) is not None
    parts = [re.escape(part) for part in re.split(r"[-\s]+", normalize_text(phrase)) if part]
    if not parts:
        return False
    pattern = r"(?<![a-z0-9])" + r"[-\s]+".join(parts) + r"(?![a-z0-9])"
    return re.search(pattern, normalized_haystack) is not None


def _domain_matches(host: str, pattern: str) -> bool:
    if pattern.startswith("."):
        return host.endswith(pattern) and len(host) > len(pattern)
    return host == pattern


def _repo_matches(resolved_cwd: Path | None, repo: Path) -> bool:
    if resolved_cwd is None:
        return False
    return resolved_cwd == repo or repo in resolved_cwd.parents


def _extract_hosts_from_text(text: str) -> set[str]:
    hosts: set[str] = set()
    for match in _URL_IN_TEXT_RE.findall(text):
        candidate = match.rstrip(".,;:!?")
        try:
            hosts.add(normalize_url_host(candidate))
        except ManifestError:
            continue
    return hosts


def _resolve_cwd(payload: dict) -> Path | None:
    raw = payload.get("cwd")
    if not isinstance(raw, str) or not raw.strip():
        workspaces = payload.get("workspacePaths")
        if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str) and workspaces[0].strip():
            raw = workspaces[0]
        else:
            return None
    try:
        return Path(raw).expanduser().resolve()
    except OSError:
        return None


def _strip_leading_keywords(argv: list[str]) -> list[str]:
    current = list(argv)
    while current and current[0] in _CONTROL_KEYWORDS:
        current = vcs_guard._normalize(current[1:])
    return current


def _parse_normalized_commands(command: str, cwd: Path | None) -> list[list[str]] | None:
    parsed = vcs_guard.parse_script(command, cwd or Path("."))
    if parsed is None:
        return None
    commands: list[list[str]] = []
    for _, argv in parsed:
        cleaned = _strip_leading_keywords(argv)
        if cleaned:
            commands.append(cleaned)
    return commands


def _extract_host_value(text: str) -> set[str]:
    hosts = _extract_hosts_from_text(text)
    if hosts:
        return hosts
    trimmed = text.strip()
    if not trimmed or "://" in trimmed or any(ch.isspace() for ch in trimmed):
        return set()
    try:
        return {normalize_url_host(f"https://{trimmed}")}
    except ManifestError:
        return set()


def _extract_shell_urls(argv: list[str]) -> set[str]:
    if not argv or Path(argv[0]).name not in _URL_RUNNER_BINARIES:
        return set()
    hosts: set[str] = set()
    index = 1
    after_double_dash = False
    while index < len(argv):
        token = argv[index]
        if not after_double_dash and token == "--":
            after_double_dash = True
            index += 1
            continue
        if not after_double_dash and token in ("--url", "--domain"):
            if index + 1 < len(argv):
                hosts.update(_extract_host_value(argv[index + 1]))
            index += 2
            continue
        if not after_double_dash and (token.startswith("--url=") or token.startswith("--domain=")):
            hosts.update(_extract_host_value(token.partition("=")[2]))
            index += 1
            continue
        if not after_double_dash and token in _NON_URL_VALUE_FLAGS:
            index += 2
            continue
        if not after_double_dash and token.startswith("-"):
            index += 1
            continue
        hosts.update(_extract_hosts_from_text(token))
        index += 1
    return hosts


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _extract_browser_call(payload: dict) -> tuple[str | None, set[str]]:
    """Return the T3 preview tool a call runs, directly or through ``tool_call``, and the hosts it opens."""
    nothing: tuple[None, set[str]] = (None, set())
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return nothing
    preview: str | None = None
    args: dict | None = None
    if tool_name in _DIRECT_PREVIEW_TOOLS:
        preview = tool_name.rpartition("__")[2]
        args = tool_input
    elif tool_name in _DISPATCH_TOOLS:
        inner_name = tool_input.get("name") or tool_input.get("tool_name")
        if not isinstance(inner_name, str):
            return nothing
        preview = next((name for name in BROWSER_PREVIEW_TOOLS
                        if inner_name == name or inner_name.endswith(f"_{name}")), None)
        if preview is None:
            return nothing
        raw_args = tool_input.get("arguments") if "arguments" in tool_input else tool_input.get("tool_input")
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except ValueError:
                return nothing
        if isinstance(raw_args, dict):
            args = raw_args
    if args is None:
        return nothing
    candidates: list[str] = []
    if isinstance(args.get("url"), str):
        candidates.append(args["url"])
    target = args.get("target")
    if isinstance(target, dict) and isinstance(target.get("url"), str):
        candidates.append(target["url"])
    hosts: set[str] = set()
    for raw in candidates:
        trimmed = raw.strip()
        if not trimmed:
            continue
        with_scheme = trimmed if "://" in trimmed else f"https://{trimmed}"
        try:
            hosts.add(normalize_url_host(with_scheme))
        except ManifestError:
            continue
    return preview, hosts


def _substitution_mentions_rbw(kind: str, inner: str) -> bool:
    if kind == "bt":
        return bool(_RBW_WORD_RE.search(inner))
    if kind == "arith":
        return _body_has_rbw_substitution(inner)
    scanned = vcs_guard._scan_shell(inner)
    if scanned is None:
        return bool(_RBW_WORD_RE.search(inner))
    stripped_inner, inner_bodies, _, _ = scanned
    return bool(_RBW_WORD_RE.search(stripped_inner)) or any(
        not is_quoted and _body_has_rbw_substitution(body)
        for body, is_quoted in inner_bodies
    )


def _body_has_rbw_substitution(body: str) -> bool:
    """Scan an unquoted heredoc or arithmetic body (quotes are literal; only $, `, \\, newline escape)."""
    memo: dict[tuple[str, int], object] = {}
    index = 0
    length = len(body)
    while index < length:
        ch = body[index]
        if ch == "\\" and index + 1 < length and body[index + 1] in ("$", "`", "\\", "\n"):
            index += 2
            continue
        if body.startswith("$(", index):
            exp = vcs_guard._scan_dollar_expansion(body, index, memo)
            if exp is None:
                return bool(_RBW_WORD_RE.search(body[index + 2:]))
            is_arith, end = exp
            kind, inner = ("arith", body[index + 3:end - 1]) if is_arith else ("sub", body[index + 2:end])
            if _substitution_mentions_rbw(kind, inner):
                return True
            index = end + 1
            continue
        if ch == "`":
            end = vcs_guard._find_backtick_end(body, index + 1, memo)
            if end is None:
                return bool(_RBW_WORD_RE.search(body[index + 1:]))
            if _RBW_WORD_RE.search(body[index + 1:end]):
                return True
            index = end + 1
            continue
        index += 1
    return False


def _has_expandable_rbw_substitution(command: str) -> bool:
    """True when an expandable ``$(...)`` or backtick substitution references ``rbw``."""
    try:
        scanned = vcs_guard._scan_shell(command)
        if scanned is None:
            return bool(_RBW_WORD_RE.search(command))
        _, bodies, substitutions, _ = scanned
        return any(_substitution_mentions_rbw(kind, inner) for kind, inner in substitutions) or any(
            not is_quoted and _body_has_rbw_substitution(body) for body, is_quoted in bodies
        )
    except RecursionError:
        return bool(_RBW_WORD_RE.search(command))


def _is_allowed_rbw_argv(argv: list[str]) -> bool:
    args = argv[1:]
    if len(args) == 1:
        return args[0] in _RBW_ALLOWED_SUBS | _RBW_HELP_FLAGS | _RBW_VERSION_FLAGS | {"help"}
    if len(args) == 2:
        if args[0] == "help" and _RBW_HELP_SUBCOMMAND_RE.fullmatch(args[1]):
            return True
        if _RBW_HELP_SUBCOMMAND_RE.fullmatch(args[0]) and args[1] in _RBW_HELP_FLAGS:
            return True
    return False


def _is_allowed_rbw_discovery(argv: list[str]) -> bool:
    cmd = Path(argv[0]).name
    args = argv[1:]
    if not args:
        return False
    if cmd == "which":
        positionals = [a for a in args if a not in {"-a", "-s"}]
        return positionals == ["rbw"] and len(positionals) + sum(a in {"-a", "-s"} for a in args) == len(args)
    if cmd == "type":
        flags = {"-a", "-p", "-P", "-t"}
        positionals = [a for a in args if a not in flags]
        return positionals == ["rbw"] and len(positionals) + sum(a in flags for a in args) == len(args)
    if cmd == "command":
        return len(args) == 2 and args[0] in {"-v", "-V"} and args[1] == "rbw"
    if cmd == "man":
        return args == ["rbw"]
    if cmd == "pacman":
        return len(args) == 2 and bool(re.fullmatch(r"-Q[a-zA-Z]*", args[0])) and args[1] == "rbw"
    return False


def guard_secret_command(payload: dict) -> str | None:
    """Cooperative guardrail blocking accidental direct rbw commands that read secrets or trigger auth.

    Returns a denial reason string, or None when allowed. Not a sandbox against arbitrary scripts.
    """
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
        return None
    command = tool_input["command"]
    cwd = _resolve_cwd(payload)
    commands = _parse_normalized_commands(command, cwd)
    if commands is None:
        stripped = vcs_guard._strip_heredocs(command)
        scanned = command if stripped is None else stripped
        if _RBW_WORD_RE.search(scanned) or _has_expandable_rbw_substitution(command):
            return RBW_DENY_MESSAGE
        return None
    if _has_expandable_rbw_substitution(command):
        return RBW_DENY_MESSAGE
    for argv in commands:
        cmd = Path(argv[0]).name
        if cmd == "rbw":
            if not _is_allowed_rbw_argv(argv):
                return RBW_DENY_MESSAGE
            continue
        if _is_allowed_rbw_discovery(argv):
            continue
        if cmd not in _RBW_PROSE_ALLOW and any(_RBW_TOKEN_RE.search(arg) for arg in argv[1:]):
            return RBW_DENY_MESSAGE
    return None


def _shared_account_triggers(manifest: AppManifest) -> tuple[set[str], set[Path]]:
    domain_counts: dict[str, int] = {}
    repo_counts: dict[Path, int] = {}
    for account in manifest.accounts.values():
        for domain in set(account.triggers.domains):
            domain_counts[domain] = domain_counts.get(domain, 0) + 1
        for repo in set(account.triggers.repos):
            repo_counts[repo] = repo_counts.get(repo, 0) + 1
    shared_domains = {domain for domain, count in domain_counts.items() if count >= 2}
    shared_repos = {repo for repo, count in repo_counts.items() if count >= 2}
    return shared_domains, shared_repos


def _account_hint(manifest: AppManifest, account: AccountSpec) -> HintTarget:
    return HintTarget(
        target_id=f"{manifest.id}/{account.id}",
        description=f"{account.label} ({account.url})" if account.url else account.label,
    )


def _app_hint(manifest: AppManifest) -> HintTarget:
    return HintTarget(
        target_id=manifest.id,
        description=manifest.description,
    )


_REASONS = {
    "exact": "name match", "domain": "site match", "repo": "this repository", "binary": "its command", "tool": "browser panel",
}


def select_candidates(
    manifests: dict[str, AppManifest],
    prompt: str,
    cwd: Path | None,
    *,
    hosts: Iterable[str] = (),
    binaries: Iterable[str] = (),
    tools: Iterable[str] = (),
    exact_only: bool = False,
) -> RouteDecision:
    """Classify prompt/tool evidence into discrete ``exact``, ``weak``, or ``none`` tiers.

    Kept pure so a future Stage 1 routing model can gate on ``decision.tier == "weak"``.
    """
    normalized_prompt = normalize_text(prompt) if prompt else ""
    all_hosts = {h.lower().rstrip(".") for h in hosts if h}
    if prompt:
        all_hosts.update(_extract_hosts_from_text(prompt))
    binary_set = set(binaries)
    tool_set = set(tools)

    full_targets: list[tuple[str, str | None]] = []
    reasons: list[str] = []
    exact_hints: list[HintTarget] = []
    weak_hints: list[HintTarget] = []
    exact_signals: list[str] = []
    weak_signals: list[str] = []

    for app_id in sorted(manifests):
        manifest = manifests[app_id]
        shared_domains, shared_repos = _shared_account_triggers(manifest)
        app_signals: list[str] = []
        if normalized_prompt and any(_phrase_matches(normalized_prompt, p) for p in manifest.triggers.exact):
            app_signals.append("app.exact")
        platform_domains = (*manifest.triggers.domains, *sorted(shared_domains))
        if all_hosts and any(_domain_matches(h, pat) for h in all_hosts for pat in platform_domains):
            app_signals.append("app.domain")
        platform_repos = (*manifest.triggers.repos, *sorted(shared_repos))
        if not exact_only and any(_repo_matches(cwd, repo) for repo in platform_repos):
            app_signals.append("app.repo")
        if binary_set and any(binary in binary_set for binary in manifest.triggers.binaries):
            app_signals.append("app.binary")
        if tool_set.intersection(manifest.triggers.tools):
            app_signals.append("app.tool")

        matched_accounts: list[str] = []
        acct_reasons: list[str] = []
        for account_id in sorted(manifest.accounts):
            account = manifest.accounts[account_id]
            acct_signals: list[str] = []
            if normalized_prompt and any(_phrase_matches(normalized_prompt, p) for p in account.triggers.exact):
                acct_signals.append("account.exact")
            unique_domains = [d for d in account.triggers.domains if d not in shared_domains]
            if all_hosts and any(_domain_matches(h, pat) for h in all_hosts for pat in unique_domains):
                acct_signals.append("account.domain")
            unique_repos = [r for r in account.triggers.repos if r not in shared_repos]
            if not exact_only and any(_repo_matches(cwd, repo) for repo in unique_repos):
                acct_signals.append("account.repo")
            if acct_signals:
                matched_accounts.append(account_id)
                acct_reasons.extend(acct_signals)
                exact_signals.extend(acct_signals)

        if app_signals:
            exact_signals.extend(app_signals)
        if app_signals or matched_accounts:
            signal = "app.tool" if "app.tool" in app_signals else (app_signals or acct_reasons)[0]
            reasons.append(_REASONS[signal.partition(".")[2]])

        if len(matched_accounts) == 1:
            full_targets.append((app_id, matched_accounts[0]))
        elif len(matched_accounts) >= 2:
            full_targets.append((app_id, None))
            exact_hints.extend(_account_hint(manifest, manifest.accounts[aid]) for aid in matched_accounts)
        elif app_signals:
            if len(manifest.accounts) == 1:
                only_id = next(iter(manifest.accounts))
                full_targets.append((app_id, only_id))
            else:
                full_targets.append((app_id, None))
                for aid in sorted(manifest.accounts):
                    exact_hints.append(_account_hint(manifest, manifest.accounts[aid]))
        elif not exact_only and normalized_prompt:
            if any(_phrase_matches(normalized_prompt, p, allow_suffix=manifest.is_skill)
                   for p in manifest.triggers.weak):
                weak_signals.append("app.weak")
                weak_hints.append(_app_hint(manifest))
            else:
                for aid in sorted(manifest.accounts):
                    account = manifest.accounts[aid]
                    if any(_phrase_matches(normalized_prompt, p) for p in account.triggers.weak):
                        weak_signals.append("account.weak")
                        weak_hints.append(_account_hint(manifest, account))

    if full_targets:
        return RouteDecision(
            tier="exact",
            full_targets=tuple(full_targets),
            hint_targets=tuple(exact_hints),
            signals=_dedupe_order(exact_signals),
            reasons=tuple(reasons),
        )
    if weak_hints:
        return RouteDecision(
            tier="weak",
            full_targets=(),
            hint_targets=tuple(weak_hints),
            signals=_dedupe_order(weak_signals),
        )
    return RouteDecision(tier="none", full_targets=(), hint_targets=(), signals=())


def _expand_requires(manifests: dict[str, AppManifest], targets: Iterable[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    ordered: list[tuple[str, str | None]] = []
    seen_targets: set[tuple[str, str | None]] = set()
    visited_apps: set[str] = set()
    visiting: set[str] = set()

    def add_target(target: tuple[str, str | None]) -> None:
        if target not in seen_targets:
            seen_targets.add(target)
            ordered.append(target)

    def add_deps(app_id: str) -> None:
        if app_id in visited_apps or app_id in visiting or app_id not in manifests:
            return
        visiting.add(app_id)
        for dep in manifests[app_id].requires:
            if dep in manifests and dep not in visiting:
                add_target((dep, None))
                add_deps(dep)
        visiting.remove(app_id)
        visited_apps.add(app_id)

    for app_id, account_id in targets:
        if not _has_valid_requires(manifests, app_id):
            continue
        add_target((app_id, account_id))
        add_deps(app_id)
    return ordered


def _format_account_block(account: AccountSpec) -> str:
    # Intentionally omit vault_user so private account emails stay out of prompt transcripts.
    lines = [
        f"### Account `{account.id}` — {account.label} (`~/.agents/apps/{account.app_id}/accounts/{account.id}.toml`)"
    ]
    if account.url:
        lines.append(f"- url: {account.url}")
    if account.vault_item:
        lines.append(f"- vault_item: {account.vault_item}")
    if account.vault_folder:
        lines.append(f"- vault_folder: {account.vault_folder}")
    if account.settings:
        lines.append("- settings:")
        for key in sorted(account.settings):
            lines.append(f"  - {key}: {account.settings[key]}")
    if account.preferences:
        lines.append("- preferences:")
        for pref in account.preferences:
            lines.append(f"  - {pref}")
    if account.procedures:
        lines.append("- procedures:")
        for proc in account.procedures:
            lines.append(f"  - {proc}")
    return "\n".join(lines)


def _format_defaults_block(manifest: AppManifest) -> str:
    defaults = manifest.account_defaults
    if not (defaults.settings or defaults.preferences or defaults.procedures):
        return ""
    lines = ["### Shared account defaults"]
    if defaults.settings:
        lines.append("- settings:")
        for key in sorted(defaults.settings):
            lines.append(f"  - {key}: {defaults.settings[key]}")
    if defaults.preferences:
        lines.append("- preferences:")
        for pref in defaults.preferences:
            lines.append(f"  - {pref}")
    if defaults.procedures:
        lines.append("- procedures:")
        for proc in defaults.procedures:
            lines.append(f"  - {proc}")
    return "\n".join(lines)


def _render_playbook(manifest: AppManifest, account_id: str | None, *, with_body: bool) -> str:
    parts: list[str] = []
    if with_body:
        parts.append(f"## {'Skill' if manifest.is_skill else 'App'} `{manifest.id}` (`{manifest.display_path}`)")
        if account_id is None:
            parts.append(_format_defaults_block(manifest))
        parts += [manifest.stop or "", manifest.body]
    if account_id is not None:
        parts.append(_format_account_block(manifest.accounts[account_id]))
    return "\n\n".join(filter(None, parts))


def render_playbooks(manifests: dict[str, AppManifest], targets: Iterable[tuple[str, str | None]]) -> str:
    """Render playbooks for ``(app, account)`` targets, and name the ones they require.

    An app named without an account gets its only account, or a list of its accounts to choose from.
    Playbooks past ``MAX_RENDER_CHARS`` are named too, last ones first, so providers cut nothing.
    """
    chosen: list[tuple[str, str | None]] = []
    choices: list[HintTarget] = []
    for app_id, account_id in targets:
        accounts = manifests[app_id].accounts if account_id is None else {}
        chosen.append((app_id, next(iter(accounts)) if len(accounts) == 1 else account_id))
        if len(accounts) > 1:
            choices += [_account_hint(manifests[app_id], accounts[a]) for a in sorted(accounts)]
    expanded = _expand_requires(manifests, chosen)
    playbooks: list[tuple[tuple[str, str | None], str]] = []
    for app_id, account_id in expanded:
        if (app_id, account_id) in chosen:
            with_body = all(app_id != done for (done, _), _ in playbooks)
            if with_body or account_id is not None:
                playbooks.append(((app_id, account_id), _render_playbook(manifests[app_id], account_id, with_body=with_body)))

    def assemble(count: int) -> str:
        shown = [target for target, _ in playbooks[:count]]
        dropped = [target for target, _ in playbooks[count:]]
        known_apps = {app_id for app_id, _ in chosen}
        named = [
            _account_hint(manifests[app_id], manifests[app_id].accounts[account_id]) if account_id else _app_hint(manifests[app_id])
            for app_id, account_id in expanded
            if (app_id, account_id) in dropped or app_id not in known_apps
        ]
        shown_ids = {f"{app_id}/{account_id}" for app_id, account_id in shown}
        sections = [text for _, text in playbooks[:count]]
        for heading, hints in (
            (f"These playbooks go with the above. Before using what one covers, open it with `{OPEN_COMMAND} <id>`:", named),
            ("Accounts (choose one before acting):", [hint for hint in choices if hint.target_id not in shown_ids]),
        ):
            if hints:
                sections.append("\n".join([heading, *(f"- `{hint.target_id}`: {hint.description}" for hint in hints)]))
        return "\n\n".join(sections)

    count = len(playbooks)
    while count > 1 and len(assemble(count)) > MAX_RENDER_CHARS:
        count -= 1
    return assemble(count)


def _route_hints(manifests: dict[str, AppManifest], decision: RouteDecision) -> list[HintTarget]:
    if decision.tier != "exact":
        return list(decision.hint_targets)
    return [
        HintTarget(f"{app_id}/{account_id}" if account_id else app_id, manifests[app_id].description, reason)
        for (app_id, account_id), reason in zip(decision.full_targets, decision.reasons, strict=True)
    ]


def _format_hints(hints: list[HintTarget], notes: Iterable[str] = ()) -> str:
    if not hints:
        return ""
    return "\n".join([
        "[App router]", *notes,
        f"These playbooks may be useful. Open the ones you need with `{OPEN_COMMAND} <id>`:",
        *(f"- `{hint.target_id}` ({hint.reason}): {hint.description}" for hint in hints),
    ])


def _check_private_dir_fd(fd: int, *, tighten: bool) -> None:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Expected directory")
    if info.st_uid != os.getuid():
        raise PermissionError("Directory is not owned by the current user")
    if tighten and (stat.S_IMODE(info.st_mode) & 0o077):
        os.fchmod(fd, 0o700)


def _check_private_reg_fd(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Expected regular file")
    if info.st_uid != os.getuid():
        raise PermissionError("File is not owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise PermissionError("File permissions are wider than 0600")
    return info


@contextmanager
def open_private_dir(root: Path, *parts: str, create: bool = True, tighten_from: int = 1) -> Iterator[int]:
    """Open ``root/parts...`` step-by-step using ``dir_fd`` and ``O_NOFOLLOW``, enforcing ownership and 0700."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    current_fd = os.open(root, flags)
    try:
        _check_private_dir_fd(current_fd, tighten=tighten_from <= 0)
        for depth, part in enumerate(parts, start=1):
            if not part or "/" in part or part in {".", ".."}:
                raise ValueError(f"Unsafe directory segment: {part!r}")
            try:
                next_fd = os.open(part, flags, dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
            _check_private_dir_fd(current_fd, tighten=depth >= tighten_from)
        yield current_fd
    finally:
        os.close(current_fd)


@contextmanager
def locked_file(dir_fd: int, name: str, *, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[int]:
    """Acquire a non-blocking exclusive flock on ``name`` (never unlinked) with a bounded retry deadline."""
    fd = os.open(name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    locked = False
    try:
        _check_private_reg_fd(fd)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lock {name}") from None
                time.sleep(LOCK_POLL_SECONDS)
        yield fd
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def read_private_dir_json(dir_fd: int, name: str) -> dict | None:
    """Read a private regular JSON object relative to ``dir_fd`` without following symlinks."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    try:
        _check_private_reg_fd(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            parsed = json.loads(stream.read().decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}
    finally:
        os.close(fd)


def write_private_dir_json(dir_fd: int, name: str, payload: dict) -> None:
    """Atomically replace private regular file ``name`` relative to ``dir_fd`` with mode 0600."""
    raw = json.dumps(payload, allow_nan=False).encode("utf-8")
    tmp_name = f".{name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    created = True
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        try:
            existing = os.lstat(name, dir_fd=dir_fd)
            if not stat.S_ISREG(existing.st_mode):
                raise OSError("Refusing to replace non-regular state file")
        except FileNotFoundError:
            pass
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = False
    finally:
        if fd != -1:
            os.close(fd)
        if created:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def _session_hash(provider: str, payload: dict) -> str | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    agent_id = payload.get("agent_id") if isinstance(payload.get("agent_id"), str) else ""
    return hashlib.sha256(f"{provider}:{session_id}:{agent_id}".encode("utf-8")).hexdigest()[:24]


def _prune_sessions(sessions_fd: int, now: float) -> None:
    cutoff = now - SESSION_RETENTION_SECONDS
    for name in os.listdir(sessions_fd):
        if not name.endswith(".json"):
            continue
        try:
            info = os.lstat(name, dir_fd=sessions_fd)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                os.unlink(name, dir_fd=sessions_fd)
        except OSError:
            continue


def _append_log(root: Path, row: dict) -> None:
    try:
        with open_private_dir(root, "hooks", "state", create=True, tighten_from=2) as state_fd:
            with locked_file(state_fd, LOG_LOCK):
                try:
                    info = os.lstat(LOG_FILE, dir_fd=state_fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & 0o077):
                        return
                    if info.st_size >= LOG_ROTATE_BYTES:
                        try:
                            backup_info = os.lstat(LOG_BACKUP, dir_fd=state_fd)
                            if (not stat.S_ISREG(backup_info.st_mode) or backup_info.st_uid != os.getuid()
                                    or (stat.S_IMODE(backup_info.st_mode) & 0o077)):
                                return
                        except FileNotFoundError:
                            pass
                        os.replace(LOG_FILE, LOG_BACKUP, src_dir_fd=state_fd, dst_dir_fd=state_fd)
                except FileNotFoundError:
                    pass
                fd = os.open(LOG_FILE, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=state_fd)
                try:
                    _check_private_reg_fd(fd)
                    line = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
                    os.write(fd, line)
                finally:
                    os.close(fd)
    except (OSError, TimeoutError, ValueError):
        return


def _log_row(provider: str, event: str, session_key: str | None, decision: RouteDecision,
             hints: list[HintTarget], *, stopped: bool = False) -> dict:
    matched = [f"{a}/{b}" if b else a for a, b in decision.full_targets] or [h.target_id for h in decision.hint_targets]
    return {
        "schema_version": 2,
        "at": time.time(),
        "provider": provider,
        "event": event,
        "session_hash": session_key,
        "tier": decision.tier,
        "matched": matched,
        "hinted": [hint.target_id for hint in hints],
        "stopped": stopped,
        "signals": list(decision.signals),
    }


@contextmanager
def _open_child_private_dir(parent_fd: int, name: str, *, create: bool, tighten: bool = True) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        child_fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        child_fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        _check_private_dir_fd(child_fd, tighten=tighten)
        yield child_fd
    finally:
        os.close(child_fd)


def reset_session(provider: str, payload: dict, root: Path) -> None:
    """Forget which hints a compacted or cleared session has had."""
    key = _session_hash(provider, payload)
    if key is None:
        return
    try:
        with open_private_dir(root, "hooks", "state", create=False, tighten_from=2) as state_fd:
            with locked_file(state_fd, SESSIONS_LOCK):
                with _open_child_private_dir(state_fd, SESSIONS_DIR, create=False) as sessions_fd:
                    try:
                        info = os.lstat(f"{key}.json", dir_fd=sessions_fd)
                        if stat.S_ISREG(info.st_mode):
                            os.unlink(f"{key}.json", dir_fd=sessions_fd)
                    except FileNotFoundError:
                        pass
    except (OSError, TimeoutError):
        return


def _claim_hints(root: Path, key: str, hints: list[HintTarget], *, strong: bool,
                 prompt_key: str | None = None,
                 stop_ids: frozenset[str] = frozenset()) -> tuple[list[HintTarget], bool]:
    """Return the hints this session hasn't had and record them, and whether the prompt only repeats the last one.

    A strong match is shown even after a keyword match named the same playbook. A refused browser call counts
    on its own, so naming the panel or site in a prompt doesn't use up its refusal.
    """
    def kind(hint: HintTarget) -> str:
        return "stopped" if hint.reason == _REASONS["tool"] or hint.target_id in stop_ids else "strong" if strong else "weak"

    with (open_private_dir(root, "hooks", "state", create=True, tighten_from=2) as state_fd,
          locked_file(state_fd, SESSIONS_LOCK),
          _open_child_private_dir(state_fd, SESSIONS_DIR, create=True) as sessions_fd):
        state = read_private_dir_json(sessions_fd, f"{key}.json") or {}
        had = {name: {item for item in state.get(name) or [] if isinstance(item, str)} for name in ("strong", "weak", "stopped")}
        seen = {**had, "weak": had["strong"] | had["weak"]}
        new = [hint for hint in hints if hint.target_id not in seen[kind(hint)]]
        last_key = state.get("last_prompt_key")
        repeated = not new and prompt_key is not None and prompt_key == last_key
        if new or (prompt_key is not None and not repeated):
            for hint in new:
                had[kind(hint)].add(hint.target_id)
            write_private_dir_json(sessions_fd, f"{key}.json", {
                "schema_version": 2,
                "updated_at": time.time(),
                **{name: sorted(ids) for name, ids in had.items()},
                "last_prompt_key": last_key if prompt_key is None else prompt_key,
            })
        _prune_sessions(sessions_fd, time.time())
    return new, repeated


def route_prompt(provider: str, payload: dict, root: Path) -> str:
    """Name the playbooks a user prompt (or Antigravity PreInvocation ``last_user_input``) matches."""
    manifests = load_manifests(root / "apps", skills_root=root / "skills")
    if not manifests:
        return ""
    prompt = payload.get("prompt") if isinstance(payload.get("prompt"), str) else payload.get("last_user_input")
    # T3 Code puts its own instructions, which name its browser tools, before every Antigravity prompt.
    prompt_text = re.sub(r"<t3_code_instructions>.*?(?:</t3_code_instructions>|\Z)", "", prompt if isinstance(prompt, str) else "",
                         flags=re.DOTALL)
    cwd = _resolve_cwd(payload)
    decision = select_candidates(manifests, prompt_text, cwd)
    hints = _route_hints(manifests, decision)
    key = _session_hash(provider, payload)
    repeated = False
    if key is not None:
        cwd_text = cwd.as_posix() if cwd is not None else ""
        prompt_key = hashlib.sha256(f"{prompt_text}\0{cwd_text}".encode("utf-8")).hexdigest()
        try:
            hints, repeated = _claim_hints(root, key, hints, strong=decision.tier == "exact", prompt_key=prompt_key)
        except (OSError, TimeoutError):
            pass  # a repeated hint is better than none
    if not repeated:
        _append_log(root, _log_row(provider, "prompt", key, decision, hints))
    return _format_hints(hints)


def route_tool(provider: str, payload: dict, root: Path) -> ToolRoute:
    """Name the playbooks a tool call matches, once per session: registered shell binaries, URL hosts, or browser tools.

    A browser tool counts only when it opens a page beyond this machine: a local dev server needs no sign-in.
    Its playbook's ``stop`` text refuses that first call, unless the session can't record that it did.
    """
    manifests = load_manifests(root / "apps", skills_root=root / "skills")
    if not manifests:
        return ToolRoute("", False)
    hosts: set[str] = set()
    binaries: set[str] = set()
    tools: set[str] = set()
    preview: str | None = None
    if payload.get("tool_name") == "Bash":
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
            return ToolRoute("", False)
        for argv in _parse_normalized_commands(tool_input["command"], _resolve_cwd(payload)) or ():
            binaries.add(Path(argv[0]).name)
            hosts.update(_extract_shell_urls(argv))
    else:
        preview, hosts = _extract_browser_call(payload)
        if preview is not None and any(not _is_loopback(host) for host in hosts):
            tools.add(preview)
    if not hosts and not binaries:
        return ToolRoute("", False)

    decision = select_candidates(manifests, "", None, hosts=hosts, binaries=binaries, tools=tools, exact_only=True)
    if decision.tier != "exact":
        return ToolRoute("", False)
    hints = _route_hints(manifests, decision)
    # A matched app that requires zen-browser gets its own browser-panel stop, so an earlier
    # stop on a public page doesn't let an authenticated site slip into T3's panel silently.
    app_stop_ids = frozenset(
        hint.target_id for hint in hints
        if preview in tools and hint.reason != _REASONS["tool"]
        and "zen-browser" in manifests[hint.target_id.partition("/")[0]].requires
    )
    key = _session_hash(provider, payload)
    recorded = False
    if key is not None:
        try:
            hints, _ = _claim_hints(root, key, hints, strong=True, stop_ids=app_stop_ids)
            recorded = True
        except (OSError, TimeoutError):
            pass
    if not hints:
        return ToolRoute("", False)
    stops = [stop for hint in hints if hint.reason == _REASONS["tool"]
             and (stop := manifests[hint.target_id.partition("/")[0]].stop)]
    if not stops and any(hint.target_id in app_stop_ids for hint in hints):
        stops = [
            stop for manifest in manifests.values()
            if preview in manifest.triggers.tools and (stop := manifest.stop)
        ]
    should_stop = recorded and bool(stops)
    _append_log(root, _log_row(provider, "tool", key, decision, hints, stopped=should_stop))
    return ToolRoute(_format_hints(hints, stops), should_stop)


def main(argv: list[str] | None = None) -> int:
    """Print the rbw guardrail's verdict on shell text from stdin; never run or log it."""
    parser = argparse.ArgumentParser(description="Show what the rbw guardrail decides for shell text on stdin. Runs nothing.")
    parser.add_argument("--lines", action="store_true", help="Judge each line as its own command.")
    args = parser.parse_args(argv)
    text = sys.stdin.read()
    for command in filter(str.strip, text.splitlines() if args.lines else [text]):
        denied = guard_secret_command({"tool_name": "Bash", "cwd": os.getcwd(), "tool_input": {"command": command}})
        print(json.dumps({"verdict": "deny" if denied else "allow", "command": command}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
