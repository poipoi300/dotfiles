#!/usr/bin/env python3
"""Private Zen for agents: one throwaway GUI browser per run in a private Sway compositor, driven over WebDriver BiDi.

``start`` launches Zen in a disposable or named 0700 profile inside a private headless Sway compositor (or
``--headless`` without Sway) with a private runtime directory, copies only the cookies of the
domains it is given, and leaves a supervisor holding the browser's only BiDi session. The other
commands ask that supervisor to open pages, read text, list form controls, click, type, select,
wait, take screenshots and fill logins from the vault, and print one JSON object. Nothing printed
carries field values, cookies, or query values from addresses.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from collections.abc import Callable, Iterable, Mapping
import configparser
import contextlib
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import resource
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import NoReturn
from urllib.parse import parse_qsl, urlsplit, urlunsplit
import sqlite3

# abspath, not resolve(): keep the deployed ~/.agents paths across arcus per-file symlinks.
SCRIPTS = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(SCRIPTS))
import bidi

ZEN_BINARY = Path("/opt/zen-browser-bin/zen-bin")
SWAY_BINARY = Path("/usr/bin/sway")
BWRAP_BINARY = Path("/usr/bin/bwrap")
ZEN_POLICIES_DIR = Path("/etc/zen/policies")
SWAY_RENDERERS = ("gles2", "pixman")
SWAY_CONFIG = (
    "xwayland disable\n"
    "output HEADLESS-1 mode 1280x800\n"
    "default_border none\n"
    "default_floating_border none\n"
)
SWAY_TIMEOUT = 15.0
SANDBOX = "zen-agent"
MiB = 1024 * 1024
CAP_MB = (16, 512, 8192)  # run directory: minimum, default, maximum
# The browser's own state (startup cache, profile DBs, and any unmasked extensions when bwrap isn't available).
STATE_CAP = 1024 * 1024 * 1024
# Per-file limit on Zen's writes (RLIMIT_FSIZE): the cap, or 64 MiB for Zen's own startup cache.
# A download that outruns the size watcher's polling stops here.
MIN_FILE_LIMIT = 64 * 1024 * 1024
SIZE_POLL = 0.2
IDLE_MINUTES = (1, 15, 240)
MAX_MINUTES = (1, 240, 1440)
BIDI_PORT_TIMEOUT = 30.0
BIDI_START_COMMAND_TIMEOUT = 15.0
# Covers the slowest launch: a cookie copy with retries, private Sway (all renderers), the BiDi port, then two commands.
START_TIMEOUT = 30.0 + len(SWAY_RENDERERS) * SWAY_TIMEOUT + BIDI_PORT_TIMEOUT + 2 * BIDI_START_COMMAND_TIMEOUT
SWEEP_MIN_AGE = 60.0
MAX_REQUEST = MiB
MAX_REPLY = bidi.MAX_MESSAGE + MiB
MAX_CHARS = (1, 100_000, 5_000_000)
MAX_WAIT = 120.0
MAX_CONTROLS = 500
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
_CONTEXT_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
# Second-level labels that ccTLDs share among unrelated sites (co.uk, com.au, ...) and hosting
# suffixes where each subdomain is someone else's site. No public suffix list ships on this machine,
# so this catches the common cases only; APP.md says so.
_SHARED_SECOND_LEVEL = frozenset({
    "ac", "co", "com", "edu", "gen", "go", "gob", "gov", "ltd", "mil", "ne", "net", "nic", "nom", "or", "org",
    "plc", "sch",
})
_SHARED_SUFFIXES = frozenset({
    "appspot.com", "azurewebsites.net", "blogspot.com", "cloudfront.net", "codeberg.page", "duckdns.org",
    "firebaseapp.com", "fly.dev", "github.io", "gitlab.io", "glitch.me", "herokuapp.com", "netlify.app",
    "ngrok-free.app", "ngrok.io", "onrender.com", "pages.dev", "s3.amazonaws.com", "vercel.app", "web.app",
    "workers.dev",
})
_KEPT_ENVIRONMENT = ("LANG", "LANGUAGE", "TZ")
ALSA_CONFIG = "pcm.!default {\n    type null\n}\n"
_STOP_REASONS = frozenset({"stopped", "idle_timeout", "max_lifetime", "size_cap", "browser_exited",
                           "compositor_exited", "signal", "crashed", "start_failed"})
_PR_SET_PDEATHSIG, _PR_SET_DUMPABLE, _PR_SET_NO_NEW_PRIVS = 1, 4, 38
_INVALID_SELECTOR = "invalid_selector"
_STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}


class ZenError(Exception):
    """Failure with a fixed machine-readable reason; its message never carries a secret."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class _Stop(BaseException):
    """Raised in the supervisor's main thread by a signal."""


def _invalid() -> ZenError:
    return ZenError("invalid_arguments", "Invalid arguments.")


# --- Cookie scope -----------------------------------------------------------------------------


def validate_domain(text: object) -> str:
    """Return a lowercase multi-label host name, refusing IPs and common shared suffixes."""
    refused = ZenError("invalid_domain", "Give a site's registrable domain, such as example.com.")
    if not isinstance(text, str):
        raise refused
    domain = text.lower()
    domain = domain[:-1] if domain.endswith(".") else domain
    labels = domain.split(".")
    if len(domain) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels):
        raise refused
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        raise refused
    if domain in _SHARED_SUFFIXES or (len(labels) == 2 and labels[0] in _SHARED_SECOND_LEVEL and len(labels[1]) == 2):
        raise refused
    return domain


def host_in_domains(host: object, domains: Iterable[str]) -> bool:
    """Whether a cookie's host is one of ``domains`` or a subdomain of one, on label boundaries."""
    if not isinstance(host, str):
        return False
    name = host.lower().lstrip(".")
    return bool(name) and any(name == domain or name.endswith("." + domain) for domain in domains)


def _snapshot(source: Path, scratch: Path) -> bool:
    """Copy a database and its journals; False if any of them changed while being copied."""
    names = [source.name + suffix for suffix in ("", "-wal", "-journal")]

    def stamps() -> list[tuple[int, int] | None]:
        result = []
        for name in names:
            try:
                info = os.stat(source.parent / name)
                result.append((info.st_size, info.st_mtime_ns))
            except FileNotFoundError:
                result.append(None)
        return result

    before = stamps()
    if before[0] is None:
        return False
    for name, stamp in zip(names, before, strict=True):
        if stamp is not None:
            try:
                shutil.copyfile(source.parent / name, scratch / name)
            except FileNotFoundError:
                return False  # a journal went away mid-copy: try again
            os.chmod(scratch / name, 0o600)
    return stamps() == before


def _normalize_container(value: object) -> str | None:
    """Normalize a requested container selector to 'default', 'userContextId=N', or None (auto)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid()
    trimmed = value.strip()
    if not trimmed:
        raise _invalid()
    if trimmed == "default":
        return "default"
    if trimmed.startswith("userContextId="):
        trimmed = trimmed.removeprefix("userContextId=")
    if re.fullmatch(r"[1-9][0-9]{0,8}", trimmed):
        return f"userContextId={trimmed}"
    raise _invalid()


def _excluded_vault_hosts(environ: Mapping[str, str]) -> frozenset[str]:
    vw = _vault()
    try:
        return vw.vault_hosts(environ)
    except vw.VaultError:
        raise ZenError("excluded_domain", "Couldn't verify the password vault host exclusion.") from None


def _check_not_vault_domain(domain: str, environ: Mapping[str, str]) -> None:
    vw = _vault()
    try:
        excluded = vw.is_vault_host(domain, environ)
    except vw.VaultError:
        raise ZenError("excluded_domain", "Couldn't verify the password vault host exclusion.") from None
    if excluded:
        raise ZenError("excluded_domain", "Cookies for the password vault can't be copied.")


def _one_container(
    rows: list[tuple], columns: list[str], domains: list[str], *,
    container: str | None = None, ambiguous: dict[str, list[str]] | None = None,
) -> list[tuple]:
    """For each domain, keep one container's cookies as if they were outside containers.

    When ``container`` is None, picks the container last used for each domain and records any
    domain with direct cookies in multiple containers into ``ambiguous`` (opaque ids only).
    Containers are never mixed: they can hold different accounts on the same site.
    """
    host, origin, used = (columns.index(name) for name in ("host", "originAttributes", "lastAccessed"))

    def split(row: tuple) -> tuple[str, str]:
        parts = [part for part in str(row[origin] or "").removeprefix("^").split("&") if part]
        cid = next((part for part in parts if part.startswith("userContextId=")), "")
        rest = "&".join(part for part in parts if part != cid)
        return cid, f"^{rest}" if rest else ""

    kept: dict[int, tuple] = {}
    # A domain under another requested one follows it, so overlapping requests can't mix containers.
    roots = [domain for domain in dict.fromkeys(domains)
             if not any(other != domain and host_in_domains(domain, [other]) for other in domains)]
    for domain in roots:
        matches = [(index, row, *split(row)) for index, row in enumerate(rows) if host_in_domains(row[host], [domain])]
        if not matches:
            continue
        # Partitioned cookies are often set by embeds on other sites, so they say little about the
        # sign-in. A tie goes to the pages outside any container ("" sorts first).
        direct = [match for match in matches if "partitionKey=" not in match[3]] or matches
        if container is not None:
            chosen = "" if container == "default" else container
        else:
            def container_key(cid: str) -> tuple[int, int, str]:
                if not cid:
                    return (0, 0, "")
                suffix = cid.removeprefix("userContextId=")
                return (1, int(suffix), cid) if suffix.isdigit() else (2, 0, cid)

            distinct = sorted({match[2] for match in direct}, key=container_key)
            if len(distinct) > 1 and ambiguous is not None:
                ambiguous[domain] = [cid.removeprefix("userContextId=") if cid else "default" for cid in distinct]
            chosen = min(direct, key=lambda match: (-(match[1][used] or 0), match[2]))[2]
        for index, row, cid, rest in matches:
            if cid == chosen:
                kept[index] = (*row[:origin], rest, *row[origin + 1:])
    return [kept[index] for index in sorted(kept)]


def _is_excluded_cookie_host(host: object, excluded_hosts: Iterable[str]) -> bool:
    return _vault().matches_vault_host(host, excluded_hosts)


def copy_cookies(
    source: Path, dest: Path, domains: list[str], *,
    excluded_hosts: Iterable[str] = (), container: str | None = None,
    ambiguous: dict[str, list[str]] | None = None,
) -> int:
    """Copy the cookies of ``domains`` from a profile's cookies.sqlite into a new database.

    A running Zen keeps its cookie database in exclusive locking mode, so no SQLite reader can
    open it. The database and its journals are therefore copied into a private directory beside
    ``dest`` (retried if they change during the copy), checked, read into memory with SQLite's
    backup API, and deleted. Only the kept rows are written to ``dest``: no other cookie reaches
    it, not even in free pages or a journal. Vault hosts in ``excluded_hosts`` are always dropped.
    """
    unreadable = ZenError("cookies_unreadable", "Couldn't read the source profile's cookies.")
    chosen_container = _normalize_container(container)
    excluded = tuple(excluded_hosts)
    source = Path(os.path.abspath(source))
    scratch = Path(tempfile.mkdtemp(prefix="cookie-source-", dir=dest.parent))
    memory = sqlite3.connect(":memory:")
    try:
        for attempt in range(5):
            for leftover in scratch.iterdir():
                leftover.unlink()
            try:
                if _snapshot(source, scratch):
                    break
            except OSError:
                raise unreadable from None
            time.sleep(0.2 * (attempt + 1))
        else:
            raise unreadable
        try:
            snapshot = sqlite3.connect(scratch / source.name, timeout=2)
            try:
                if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise unreadable
                snapshot.backup(memory)
            finally:
                snapshot.close()
            schema = memory.execute(
                "SELECT sql FROM sqlite_master WHERE type IN ('table', 'index') AND sql IS NOT NULL "
                "AND name NOT LIKE 'sqlite_%' ORDER BY type = 'index', rowid"
            ).fetchall()
            columns = [row[1] for row in memory.execute("PRAGMA table_info(moz_cookies)")]
            if not {"host", "originAttributes", "lastAccessed"} <= set(columns):
                raise unreadable
            version = int(memory.execute("PRAGMA user_version").fetchone()[0])
            host = columns.index("host")
            rows = [
                row for row in memory.execute("SELECT * FROM moz_cookies")
                if host_in_domains(row[host], domains) and not _is_excluded_cookie_host(row[host], excluded)
            ]
            rows = _one_container(rows, columns, domains, container=chosen_container, ambiguous=ambiguous)
        except sqlite3.Error:
            raise unreadable from None
    finally:
        memory.close()
        shutil.rmtree(scratch, ignore_errors=True)
    os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    copy = sqlite3.connect(dest)
    try:
        for (sql,) in schema:
            copy.execute(sql)
        copy.execute(f"PRAGMA user_version = {version}")
        copy.executemany(f"INSERT INTO moz_cookies VALUES ({', '.join('?' * len(columns))})", rows)
        copy.commit()
    finally:
        copy.close()
    return len(rows)


def default_profile(environ: Mapping[str, str]) -> Path:
    """Zen's default profile, from profiles.ini under $XDG_CONFIG_HOME/zen or ~/.zen."""
    home = Path(environ.get("HOME") or Path.home())
    config = Path(environ["XDG_CONFIG_HOME"]) if environ.get("XDG_CONFIG_HOME") else home / ".config"
    missing = ZenError("no_profile", "No default Zen profile was found. Pass --source-profile.")
    root = next((path for path in (config / "zen", home / ".zen") if (path / "profiles.ini").is_file()), None)
    if root is None:
        raise missing
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str
    try:
        ini.read(root / "profiles.ini", encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        raise missing from None
    profiles = [ini[name] for name in ini.sections() if name.startswith("Profile") and ini[name].get("Path")]
    installs = [ini[name]["Default"] for name in ini.sections() if name.startswith("Install") and ini[name].get("Default")]
    if len(set(installs)) > 1:
        # Each Zen installation has its own default; which one is this binary's can't be told here.
        raise ZenError("no_profile", "Several Zen installations have their own default profile. Pass --source-profile.")
    if installs:
        chosen = next((section for section in profiles if section["Path"] == installs[0]), None)
        path, relative = installs[0], chosen.get("IsRelative", "1") == "1" if chosen else not installs[0].startswith("/")
    else:
        chosen = next((section for section in profiles if section.get("Default") == "1"), None)
        if chosen is None:
            raise missing
        path, relative = chosen["Path"], chosen.get("IsRelative", "1") == "1"
    if relative:
        if path.startswith("/") or ".." in Path(path).parts:
            raise missing
        return root / path
    if not path.startswith("/"):
        raise missing
    return Path(path)


# --- Browser launch settings ------------------------------------------------------------------


def _base_environment(state: Path, environ: Mapping[str, str]) -> dict[str, str]:
    """Private allowlisted environment shared by the compositor and browser."""
    env = {name: value for name, value in environ.items() if name in _KEPT_ENVIRONMENT or name.startswith("LC_")}
    home = state / "home"
    env.update({
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "XDG_RUNTIME_DIR": str(state / "runtime"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "TMPDIR": str(state / "tmp"),
        "DBUS_SESSION_BUS_ADDRESS": "disabled:",
        "NO_AT_BRIDGE": "1",
    })
    return env


def compositor_environment(state: Path, environ: Mapping[str, str], *, renderer: str = "gles2") -> dict[str, str]:
    """Private headless Sway environment: never inherits the user's display or compositor sockets."""
    if renderer not in SWAY_RENDERERS:
        raise _invalid()
    env = _base_environment(state, environ)
    env.update({
        "WLR_BACKENDS": "headless",
        "WLR_RENDERER": renderer,
        "WLR_LIBINPUT_NO_DEVICES": "1",
    })
    return env


def browser_environment(
    state: Path, environ: Mapping[str, str], *, wayland_display: str | None = None,
) -> dict[str, str]:
    """Zen's whole environment: locale from the caller, everything else private to the run."""
    env = _base_environment(state, environ)
    env.update({
        "MOZ_CRASHREPORTER_DISABLE": "1",
        # No sound card: ALSA's default device is a null sink, PulseAudio points nowhere.
        "ALSA_CONFIG_PATH": str(state / "alsa.conf"),
        "PULSE_SERVER": f"unix:{state}/runtime/no-audio",
        "GTK_USE_PORTAL": "0",
    })
    if wayland_display is not None:
        if not wayland_display or "/" in wayland_display or wayland_display in (".", ".."):
            raise _invalid()
        env.update({
            "WAYLAND_DISPLAY": wayland_display,
            "MOZ_ENABLE_WAYLAND": "1",
            "GDK_BACKEND": "wayland",
        })
    else:
        env["MOZ_HEADLESS"] = "1"
    return env


def user_prefs(downloads: Path) -> dict[str, object]:
    return {
        "remote.active-protocols": 1,  # WebDriver BiDi only
        "remote.log.level": "Warn",
        "browser.shell.checkDefaultBrowser": False,
        "browser.startup.page": 0,
        "browser.startup.homepage": "about:blank",
        "browser.startup.homepage_override.mstone": "ignore",
        "startup.homepage_welcome_url": "",
        "browser.aboutwelcome.enabled": False,
        "browser.newtabpage.enabled": False,
        "zen.welcome-screen.seen": True,
        "app.update.auto": False,
        "app.update.disabledForTesting": True,
        "extensions.update.enabled": False,
        "toolkit.telemetry.enabled": False,
        "toolkit.telemetry.unified": False,
        "datareporting.healthreport.uploadEnabled": False,
        "datareporting.policy.dataSubmissionEnabled": False,
        "browser.crashReports.unsubmittedCheck.enabled": False,
        "browser.crashReports.unsubmittedCheck.autoSubmit2": False,
        "browser.tabs.crashReporting.sendReport": False,
        "network.captive-portal-service.enabled": False,
        # Nothing typed is kept: no saved logins, form history, or form data in session restore.
        "signon.rememberSignons": False,
        "signon.autofillForms": False,
        "browser.formfill.enable": False,
        "extensions.formautofill.addresses.enabled": False,
        "extensions.formautofill.creditCards.enabled": False,
        "browser.sessionstore.privacy_level": 2,
        "browser.sessionstore.resume_from_crash": False,
        "places.history.enabled": False,
        "browser.cache.disk.enable": False,
        "browser.download.dir": str(downloads),
        "browser.download.folderList": 2,
        "browser.download.useDownloadDir": True,
        "browser.download.always_ask_before_handling_new_types": False,
        "browser.download.start_downloads_in_tmp_dir": False,
        "browser.download.alwaysOpenPanel": False,
        "browser.download.manager.addToRecentDocs": False,
        "pdfjs.disabled": True,
        "media.autoplay.default": 5,
        "media.autoplay.blocking_policy": 2,
        "media.cubeb.backend": "alsa",
        "media.volume_scale": "0.0",
        "geo.enabled": False,
        "permissions.default.camera": 2,
        "permissions.default.microphone": 2,
        "permissions.default.geo": 2,
        "permissions.default.desktop-notification": 2,
        "permissions.default.xr": 2,
    }


def write_prefs(profile: Path, prefs: Mapping[str, object]) -> None:
    lines = [f"user_pref({json.dumps(name)}, {json.dumps(value)});\n" for name, value in prefs.items()]
    (profile / "user.js").write_text("".join(lines), encoding="utf-8")


# --- Addresses --------------------------------------------------------------------------------


def redact_url(url: object) -> str:
    """An address safe to print: no credentials, query values, fragments, or token-like path segments."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme == "about":
        return "about:" + re.split(r"[?#]", parts.path, maxsplit=1)[0]
    if parts.scheme not in ("http", "https"):
        return f"{parts.scheme}:" if parts.scheme else ""
    host = parts.hostname or ""
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    # Some portals put an opaque verification string in the query *name*.
    query = "&".join(
        f"{key}=" if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", key) else "<redacted>="
        for key, _ in parse_qsl(parts.query, keep_blank_values=True)
    )
    return urlunsplit((parts.scheme, netloc, _vault().redact_url_path(parts.path), query, ""))


def allowed_navigation(url: object) -> bool:
    """Web pages only: no javascript:, data:, file:, browser-internal or extension pages."""
    if not isinstance(url, str) or not url or _CONTROL.search(url):
        return False
    if url == "about:blank":
        return True
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


# --- Session state directories ----------------------------------------------------------------


def _named_profile(name: str) -> Path:
    """Return a private agent-owned directory, separate from desktop Zen."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", name):
        raise ZenError("invalid_profile", "Use a short lowercase app name starting with a letter or digit.")
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not base.is_absolute():
        raise ZenError("unsafe_state_dir", "The state path must be absolute.")
    root = base / "zen-agent-profiles"
    if _inside_git_repo(root / name):
        raise ZenError("unsafe_state_dir", "Agent profiles must be outside version control.")
    for directory in (root, root / name):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ZenError("unsafe_state_dir", "Agent profiles must be private directories owned by this user.")
    return root / name


def state_parent(base: Path | None = None) -> Path:
    """The per-user directory holding every session's private state; created 0700, checked."""
    parent = Path(tempfile.gettempdir() if base is None else base) / f"zen-agent-{os.getuid()}"
    try:
        os.mkdir(parent, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(parent)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ZenError("unsafe_state_dir", "The browser state directory isn't a private directory of this user.")
    return parent


def _kill_strays(*markers: Path) -> None:
    """Kill this user's processes still running on any ``markers`` path (a supervisor killed with SIGKILL)."""
    needles = [os.fsencode(marker) for marker in markers]
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            args = (entry / "cmdline").read_bytes().split(b"\0")
            if not any(needle in args for needle in needles):
                continue
            os.kill(int(entry.name), signal.SIGKILL)
        except (OSError, ValueError):
            continue


def sweep(parent: Path, *, min_age: float = SWEEP_MIN_AGE) -> int:
    """Delete state left by sessions whose supervisor died without cleaning up.

    A live supervisor holds an exclusive lock on its directory's ``lock`` file for its whole life,
    so a lock this can take means the session is gone. Directories younger than ``min_age`` are
    left alone: their supervisor may not hold its lock yet.
    """
    removed = 0
    now = time.time()
    for path in sorted(parent.iterdir()):
        if not path.name.startswith("zen-"):
            continue
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or now - info.st_mtime < min_age:
            continue
        lock = None
        try:
            lock = os.open(path / "lock", os.O_RDONLY | os.O_NOFOLLOW)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            continue
        except FileNotFoundError:
            pass
        except OSError:
            if lock is not None:
                os.close(lock)
            continue  # not a lock this code made; leave the directory alone
        try:
            _kill_strays(path / "profile", path / "sway.conf")
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        finally:
            if lock is not None:
                os.close(lock)
    return removed


# --- Page scripts (run in a BiDi sandbox realm, out of the page's reach) ----------------------

# A malformed selector throws SyntaxError; each script reports it as "invalid_selector".
_TEXT = """(selector, maxChars) => {
    let element;
    try {
        element = selector === null ? document.body : document.querySelector(selector);
    } catch {
        return "invalid_selector";
    }
    if (!element) return null;
    const text = element.innerText ?? "";
    return {text: text.slice(0, maxChars), truncated: text.length > maxChars};
}"""

_INPUTS = """(limit) => {
    const attr = (element, name) => Element.prototype.getAttribute.call(element, name);
    const path = element => {
        if (element.id && document.querySelectorAll("#" + CSS.escape(element.id)).length === 1)
            return "#" + CSS.escape(element.id);
        const parts = [];
        for (let node = element; node && node !== document.documentElement; node = node.parentElement) {
            let index = 1;
            for (let sibling = node.previousElementSibling; sibling; sibling = sibling.previousElementSibling)
                if (sibling.localName === node.localName) index++;
            parts.unshift(`${node.localName}:nth-of-type(${index})`);
        }
        return ["html", ...parts].join(" > ");
    };
    const label = element => {
        const text = element.labels?.[0]?.innerText || attr(element, "aria-label") || attr(element, "placeholder") ||
            (element.localName === "button" ? element.innerText : null);
        return text ? text.trim().slice(0, 80) : null;
    };
    const absolute = address => {
        try {
            return new URL(address, document.baseURI).href;
        } catch {
            return null;
        }
    };
    const all = [...document.querySelectorAll("form, input, select, textarea, button")];
    return {total: all.length, controls: all.slice(0, limit).map(element => {
        const form = element.localName === "form";
        return {
            selector: path(element), tag: element.localName, type: attr(element, "type"),
            name: attr(element, "name"), id: element.id || null, autocomplete: attr(element, "autocomplete"),
            label: form ? null : label(element), form: !form && element.form ? path(element.form) : null,
            method: form ? attr(element, "method") : null,
            action: form ? absolute(attr(element, "action") || document.URL) : null,
        };
    })};
}"""

_CLICK_TARGET = """(selector) => {
    let matches;
    try {
        matches = document.querySelectorAll(selector);
    } catch {
        return "invalid_selector";
    }
    if (matches.length !== 1) return matches.length;
    matches[0].scrollIntoView({block: "center", inline: "center"});
    return matches[0];
}"""

_TYPE = """(selector, text) => {
    let matches;
    try {
        matches = document.querySelectorAll(selector);
    } catch {
        return "invalid_selector";
    }
    if (matches.length !== 1) return "count:" + matches.length;
    const element = matches[0];
    const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype :
        element instanceof HTMLInputElement ? HTMLInputElement.prototype : null;
    if (!prototype) return "not_a_text_field";
    element.focus();
    Object.getOwnPropertyDescriptor(prototype, "value").set.call(element, text);
    for (const type of ["input", "change"]) element.dispatchEvent(new Event(type, {bubbles: true}));
    return "typed";
}"""

_SELECT = """(selector, value) => {
    let matches;
    try {
        matches = document.querySelectorAll(selector);
    } catch {
        return "invalid_selector";
    }
    if (matches.length !== 1) return "count:" + matches.length;
    const element = matches[0];
    if (!(element instanceof HTMLSelectElement)) return "not_a_select";
    const option = [...element.options].find(opt => opt.value === value)
        || [...element.options].find(opt => opt.text.trim() === value);
    if (!option) return "no_such_option";
    element.focus();
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(element, option.value);
    for (const type of ["input", "change"]) element.dispatchEvent(new Event(type, {bubbles: true}));
    return "selected";
}"""

_COUNT = """(selector) => {
    try {
        return document.querySelectorAll(selector).length;
    } catch {
        return "invalid_selector";
    }
}"""


# --- Supervisor -------------------------------------------------------------------------------


def _libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


def harden_process() -> None:
    """No core dumps and no ptrace or /proc/<pid>/mem reads of this process by other processes."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _libc().prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)


def _child_setup(cap_bytes: int, parent: int, libc: ctypes.CDLL) -> Callable[[], None]:
    def setup() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (cap_bytes, cap_bytes))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        # Strip file capabilities (e.g. sway's cap_sys_nice) so children stay unprivileged and
        # dumpable (/proc/<pid>/{environ,fd} remain verifiable). Linux still clears PR_SET_PDEATHSIG
        # when exec'ing a capability-bearing binary like /usr/bin/sway; _start_compositor_guard
        # covers Sway on supervisor SIGKILL while PR_SET_PDEATHSIG covers Zen directly.
        libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
        if os.getppid() != parent:
            os._exit(1)
    return setup


def _exited(proc: subprocess.Popen | None) -> int | None:
    """Return ``proc``'s exit status without reaping it (keeps its PID/PGID pinned until wait())."""
    if proc is None:
        return None
    if proc.returncode is not None:
        return proc.returncode
    try:
        info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return proc.poll()
    if info is None:
        return None
    return info.si_status if info.si_code == os.CLD_EXITED else -info.si_status


def _wait_zombie(proc: subprocess.Popen, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for ``proc`` to exit without reaping it."""
    if _exited(proc) is not None:
        return True
    try:
        pidfd = os.pidfd_open(proc.pid)
    except OSError:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _exited(proc) is not None:
                return True
            time.sleep(0.02)
        return _exited(proc) is not None
    try:
        ready, _, _ = select.select([pidfd], [], [], timeout)
        return bool(ready) or _exited(proc) is not None
    finally:
        os.close(pidfd)


def _tree_size(*roots: Path) -> int:
    total = 0
    for root in roots:
        for directory, _, files in os.walk(root):
            for name in files:
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    pass
    return total


def _write_private(path: Path, data: bytes) -> None:
    """Write a 0600 file whole: readers see the old contents or the new, never a part."""
    fd, partial = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(partial, path)
    except BaseException:
        os.unlink(partial)
        raise


class _Supervisor:
    """Owns one Zen, its private state, its only BiDi session and the control socket."""

    # Tests replace this to accept their local HTTPS fixture's self-signed certificate.
    capabilities: dict[str, object] = {"acceptInsecureCerts": False}

    def __init__(self, config: Mapping[str, object]) -> None:
        self.run_dir = Path(str(config["run_dir"]))
        self.domains = [validate_domain(domain) for domain in config["domains"]]
        self.excluded_hosts = tuple(str(h).lower() for h in (config.get("excluded_hosts") or ()))
        self.container = _normalize_container(config.get("container"))
        self.profile_name = config.get("profile_name")
        self.saved_profile: Path | None = None
        self.profile_lock: int | None = None
        self.source = Path(str(config["source_profile"])) if config.get("source_profile") else None
        self.cap = int(config["cap_bytes"])
        self.idle = float(config["idle_seconds"])
        self.lifetime = float(config["max_seconds"])
        self.binary = Path(str(config.get("zen_binary") or ZEN_BINARY))
        self.sway_binary = Path(str(config.get("sway_binary") or SWAY_BINARY))
        self.bwrap_binary = Path(str(config.get("bwrap_binary") or BWRAP_BINARY))
        self.headless = bool(config.get("headless", False))
        self.state: Path | None = None
        self.lock: int | None = None
        self.compositor: subprocess.Popen | None = None
        self._compositor_guard: subprocess.Popen | None = None
        self._compositor_guard_fd: int | None = None
        self.proc: subprocess.Popen | None = None
        self.session: bidi.BiDi | None = None
        self.listener: socket.socket | None = None
        self.context: str | None = None
        self.stop_reason: str | None = None
        self.keep_artifacts = False
        self._stopping = threading.Event()
        self._watcher: threading.Thread | None = None
        self.started = time.monotonic()
        self.shots = 0
        self.cookies = 0
        self.ambiguous_containers: dict[str, list[str]] = {}

    # Setup and teardown ---------------------------------------------------------------------

    def _policies_masked(self) -> bool:
        return ZEN_POLICIES_DIR.is_dir() and os.access(self.bwrap_binary, os.X_OK)

    def _browser_command(self, profile: Path) -> list[str]:
        command = [str(self.binary), "--no-remote", "--profile", str(profile),
                   "--remote-debugging-port", "0", "about:blank"]
        if self.headless:
            command.insert(1, "--headless")
        if self._policies_masked():
            # Mask /etc/zen/policies so system-policy extensions (Violentmonkey, yt-dlp, etc.)
            # are never downloaded into agent profiles.
            return [str(self.bwrap_binary), "--die-with-parent", "--dev-bind", "/", "/",
                    "--tmpfs", str(ZEN_POLICIES_DIR), "--", *command]
        return command

    def launch(self) -> dict[str, object]:
        if not os.access(self.binary, os.X_OK):
            raise ZenError("zen_not_installed", f"Zen isn't installed at {self.binary}.")
        if not self.headless and not os.access(self.sway_binary, os.X_OK):
            raise ZenError("sway_not_installed", f"Sway isn't installed at {self.sway_binary}.")
        excluded_hosts: set[str] = set(self.excluded_hosts)
        if self.domains:
            for domain in self.domains:
                _check_not_vault_domain(domain, os.environ)
            excluded_hosts |= _excluded_vault_hosts(os.environ)
        parent = state_parent()
        sweep(parent)
        self.state = Path(tempfile.mkdtemp(prefix="zen-", dir=parent))
        self.lock = os.open(self.state / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        os.chdir(self.state)
        for name in ("profile", "home", "runtime", "tmp"):
            os.mkdir(self.state / name, 0o700)
        (self.state / "alsa.conf").write_text(ALSA_CONFIG)
        profile = self.state / "profile"
        if self.profile_name is not None:
            if self.domains or self.source or self.container is not None:
                raise ZenError("profile_conflict", "Named profiles cannot import desktop browser state.")
            profile = _named_profile(self.profile_name)
            self.profile_lock = os.open(profile, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(self.profile_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ZenError("profile_busy", "This app profile is already open. Wait until it closes.") from None
            self.saved_profile = profile
            (profile / "WebDriverBiDiServer.json").unlink(missing_ok=True)
        downloads = self.run_dir / "downloads"
        os.makedirs(downloads, 0o700, exist_ok=True)
        if self.domains:
            if self.source is None:
                raise ZenError("no_profile", "No source profile to copy cookies from.")
            self.cookies = copy_cookies(
                self.source / "cookies.sqlite", profile / "cookies.sqlite", self.domains,
                excluded_hosts=excluded_hosts, container=self.container, ambiguous=self.ambiguous_containers,
            )
        write_prefs(profile, user_prefs(downloads))
        log = os.open(self.run_dir / "zen.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            wayland_display = None if self.headless else self._launch_compositor(log)
            command = self._browser_command(profile)
            self.proc = subprocess.Popen(
                command,
                env=browser_environment(self.state, os.environ, wayland_display=wayland_display),
                cwd=self.state / "home",
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True,
                preexec_fn=_child_setup(max(self.cap, MIN_FILE_LIMIT), os.getpid(), _libc()),
            )
        finally:
            os.close(log)
        port = self._bidi_port(profile)
        self.session = bidi.BiDi(bidi.WebSocket(port, "/session"))
        # Take the browser's only session at once: no other local process can drive it after this.
        # Until then any local user could connect to the port; the window is polled down to 20 ms.
        self.session.command("session.new", {"capabilities": {"alwaysMatch": dict(self.capabilities)}},
                             timeout=BIDI_START_COMMAND_TIMEOUT)
        tops = self._top_level(timeout=BIDI_START_COMMAND_TIMEOUT)
        if not tops:
            raise ZenError("start_failed", "Zen opened no window.")
        self.context = tops[0]["context"]
        # Listen before anyone learns of the session, so a command sent right after start connects.
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind("control.sock")  # relative to the 0700 state directory, the working directory
        self.listener.listen(4)
        self.listener.settimeout(0.5)
        _write_private(self.run_dir / "session.json", json.dumps({"state": str(self.state), "pid": os.getpid()}).encode())
        self._watcher = threading.Thread(target=self._watch_size, daemon=True)
        self._watcher.start()
        report: dict[str, object] = {
            "ok": True, "run_dir": str(self.run_dir), "context": self.context, "cookies": self.cookies,
            "downloads": str(downloads), "log": str(self.run_dir / "zen.log"), "cap_mb": self.cap // MiB,
            "idle_minutes": self.idle / 60, "max_minutes": self.lifetime / 60,
            "policies_masked": self._policies_masked(),
        }
        if self.saved_profile is not None:
            report["profile"] = self.profile_name
        if self.ambiguous_containers:
            report["ambiguous_containers"] = self.ambiguous_containers
        return report

    def _launch_compositor(self, log: int) -> str:
        if not os.access(self.sway_binary, os.X_OK):
            raise ZenError("sway_not_installed", f"Sway isn't installed at {self.sway_binary}.")
        config_path = self.state / "sway.conf"
        _write_private(config_path, SWAY_CONFIG.encode())
        runtime = self.state / "runtime"
        uid = os.getuid()
        for renderer in SWAY_RENDERERS:
            for leftover in runtime.iterdir():
                if leftover.name.startswith("wayland-"):
                    try:
                        leftover.unlink()
                    except OSError:
                        pass
            proc = subprocess.Popen(
                [str(self.sway_binary), "-c", str(config_path)],
                env=compositor_environment(self.state, os.environ, renderer=renderer),
                cwd=self.state / "home",
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True,
                preexec_fn=_child_setup(max(self.cap, MIN_FILE_LIMIT), os.getpid(), _libc()),
            )
            self.compositor = proc
            self._start_compositor_guard(proc.pid)
            deadline = time.monotonic() + SWAY_TIMEOUT
            while time.monotonic() < deadline:
                if _exited(proc) is not None:
                    break
                for entry in sorted(runtime.iterdir()):
                    if not entry.name.startswith("wayland-") or entry.name.endswith(".lock"):
                        continue
                    try:
                        info = os.lstat(entry)
                    except OSError:
                        continue
                    if stat.S_ISSOCK(info.st_mode) and info.st_uid == uid:
                        if _exited(proc) is not None:
                            break
                        return entry.name
                time.sleep(0.05)
            self._stop_compositor()
        raise ZenError("start_failed", "Private Sway compositor didn't start. See zen.log in the run directory.")

    def _start_compositor_guard(self, pgid: int) -> None:
        # /usr/bin/sway carries file capabilities (cap_sys_nice) on Arch, so Linux clears
        # PR_SET_PDEATHSIG on execve even under NO_NEW_PRIVS. A pipe-EOF shell guard closes
        # that gap: if the supervisor dies by SIGKILL, the kernel closes the write end and
        # the guard kills sway's process group at once.
        read_fd, write_fd = os.pipe()
        try:
            self._compositor_guard = subprocess.Popen(
                ["/bin/sh", "-c", f"IFS= read -r _ ; kill -KILL -{pgid} 2>/dev/null || true"],
                stdin=read_fd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin"}, cwd="/", start_new_session=True, close_fds=True,
            )
            self._compositor_guard_fd = write_fd
        except BaseException:
            os.close(write_fd)
            raise
        finally:
            os.close(read_fd)

    def _stop_compositor(self) -> None:
        # Stop and reap the guard before reaping sway so sway's pgid remains pinned while the guard is live.
        self._stop_group(self._compositor_guard)
        self._compositor_guard = None
        if self._compositor_guard_fd is not None:
            try:
                os.close(self._compositor_guard_fd)
            except OSError:
                pass
            self._compositor_guard_fd = None
        self._stop_group(self.compositor)
        self.compositor = None

    def _bidi_port(self, profile: Path) -> int:
        deadline = time.monotonic() + BIDI_PORT_TIMEOUT
        server = profile / "WebDriverBiDiServer.json"
        while time.monotonic() < deadline:
            if self.proc is None or _exited(self.proc) is not None:
                break
            if self.compositor is not None and _exited(self.compositor) is not None:
                break
            try:
                info = json.loads(server.read_text())
                port = info["ws_port"]
                if info.get("ws_host") == "127.0.0.1" and type(port) is int and 0 < port < 65536:
                    return port
            except (OSError, ValueError, KeyError, TypeError):
                pass
            time.sleep(0.02)
        raise ZenError("start_failed", "Zen didn't start its WebDriver BiDi server. See zen.log in the run directory.")

    def _state_size(self) -> int:
        return _tree_size(self.state) + (_tree_size(self.saved_profile) if self.saved_profile else 0)

    def _over_cap(self) -> bool:
        return _tree_size(self.run_dir) > self.cap or self._state_size() > STATE_CAP

    def _watch_size(self) -> None:
        while not self._stopping.is_set() and self.state is not None:
            if self._over_cap():
                self.stop_reason = "size_cap"
                self._stopping.set()
                self._kill_group(self.proc, signal.SIGKILL)
                self._kill_group(self.compositor, signal.SIGKILL)
                return
            self._stopping.wait(SIZE_POLL)

    @staticmethod
    def _kill_group(proc: subprocess.Popen | None, sig: int) -> None:
        if proc is not None and proc.returncode is None and _exited(proc) is None:
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                pass

    @classmethod
    def _stop_group(cls, proc: subprocess.Popen | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        if _exited(proc) is None:
            cls._kill_group(proc, signal.SIGTERM)
            if not _wait_zombie(proc, 5.0):
                cls._kill_group(proc, signal.SIGKILL)
                _wait_zombie(proc, 5.0)
        # Leader is still un-reaped (zombie pins its PGID): kill any surviving children in the group first.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

    def cleanup(self, reason: str) -> None:
        signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
        self.stop_reason = self.stop_reason or reason
        reason = self.stop_reason
        self._stopping.set()
        if self._watcher is not None and threading.current_thread() is not self._watcher:
            self._watcher.join(2.0)
        if self.listener is not None:
            self.listener.close()
        # Zen goes first: a BiDi session ends when its connection closes, and a live browser
        # without a session would take a new one from any local user.
        if self.saved_profile is not None and self.session is not None and self.proc is not None:
            # Let Zen flush its own persistent site data before process teardown.
            with contextlib.suppress(Exception):
                self.session.command("browser.close", {}, timeout=4.0)
            _wait_zombie(self.proc, 4.0)
        self._stop_group(self.proc)
        if self.session is not None:
            try:
                self.session.close()
            except OSError:
                pass
        self._stop_compositor()
        os.chdir("/")
        profile_deleted = True
        if self.state is not None:
            shutil.rmtree(self.state, ignore_errors=True)
            profile_deleted = not self.state.exists()
        if self.profile_lock is not None:
            os.close(self.profile_lock)
            profile_deleted = False
        if self.lock is not None:
            os.close(self.lock)
        if reason == "stopped" and not self.keep_artifacts:
            with contextlib.suppress(OSError):
                (self.run_dir / "zen.log").unlink(missing_ok=True)
            shutil.rmtree(self.run_dir / "screenshots", ignore_errors=True)
        try:
            _write_private(
                self.run_dir / "session.json",
                json.dumps({"stopped": reason, "profile_deleted": profile_deleted}).encode(),
            )
        except OSError:
            pass

    # Serving --------------------------------------------------------------------------------

    def serve(self) -> str:
        last = time.monotonic()
        while True:
            if self.stop_reason is not None:
                return self.stop_reason
            comp_rc = _exited(self.compositor)
            if comp_rc is not None:
                return "size_cap" if self._over_cap() or comp_rc == -signal.SIGXFSZ else "compositor_exited"
            proc_rc = _exited(self.proc)
            if self.proc is None or proc_rc is not None:
                # A write past the file size limit kills Zen before the watcher sees it.
                return "size_cap" if self._over_cap() or proc_rc == -signal.SIGXFSZ else "browser_exited"
            now = time.monotonic()
            if now - last > self.idle:
                return "idle_timeout"
            if now - self.started > self.lifetime:
                return "max_lifetime"
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            with conn:
                stop = self._answer(conn)
            last = time.monotonic()
            if stop:
                return "stopped"

    def _answer(self, conn: socket.socket) -> bool:
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if uid != os.getuid():
            return False
        conn.settimeout(10)
        try:
            message = json.loads(_read_all(conn, MAX_REQUEST))
        except ValueError:
            message = None
        except OSError:
            return False
        op = message.get("op") if isinstance(message, dict) else None
        try:
            if op not in self._OPS:
                raise _invalid()
            reply = self._OPS[op](self, message)
        except ZenError as error:
            reply = {"ok": False, "reason": error.reason, "error": error.message}
        except bidi.BiDiError as error:
            reply = _bidi_failure(error.code)
        except TimeoutError:
            reply = {"ok": False, "reason": "timeout", "error": "The browser didn't answer in time."}
        except (bidi.ProtocolError, ConnectionError):
            reply = {"ok": False, "reason": "browser_gone", "error": "The browser connection broke."}
        except OSError:
            reply = {"ok": False, "reason": "write_failed", "error": "Couldn't write to the run directory."}
        except Exception:
            reply = {"ok": False, "reason": "internal_error", "error": "Unexpected error."}
        try:
            conn.sendall(json.dumps(reply, ensure_ascii=True).encode())
        except OSError:
            pass
        return op == "stop"

    # Browser helpers ------------------------------------------------------------------------

    def _top_level(self, *, timeout: float = 30.0) -> list[dict]:
        tree = self.session.command("browsingContext.getTree", {"maxDepth": 0}, timeout=timeout)
        return [node for node in tree.get("contexts", []) if isinstance(node, dict) and isinstance(node.get("context"), str)]

    def _resolve(self, request: Mapping[str, object]) -> tuple[str, str]:
        """The request's top-level context (default: the context last targeted by `open`) and its full address."""
        requested = request.get("context")
        tops = self._top_level()
        urls = {node["context"]: node.get("url") if isinstance(node.get("url"), str) else "" for node in tops}
        if requested is not None:
            if requested not in urls:
                raise ZenError("no_such_context", "No open top-level page has that context id. Run `contexts`.")
            return requested, urls[requested]
        if self.context not in urls:
            if not tops:
                raise ZenError("no_context", "No page is open.")
            self.context = tops[0]["context"]
        return self.context, urls[self.context]

    def _call(self, context: str, source: str, *arguments: object, timeout: float = 30.0) -> object:
        result = self.session.command("script.callFunction", {
            "functionDeclaration": source, "awaitPromise": True,
            "target": {"context": context, "sandbox": SANDBOX},
            "arguments": [bidi.local_value(argument) for argument in arguments], "resultOwnership": "none",
        }, timeout=timeout)
        if result.get("type") != "success":
            raise ZenError("script_failed", "The script call in the page failed.")
        found = bidi.remote_value(result.get("result"))
        if found == _INVALID_SELECTOR:
            raise ZenError("invalid_selector", "That isn't a valid CSS selector.")
        return found

    # Operations: each takes the decoded request and returns the reply ------------------------

    def _op_stop(self, request: dict) -> dict:
        self.keep_artifacts = request.get("keep_artifacts") is True
        return {"ok": True, "stopped": True}

    def _op_status(self, request: dict) -> dict:
        return {"ok": True, "context": self.context, "age_seconds": round(time.monotonic() - self.started),
                "run_dir_bytes": _tree_size(self.run_dir), "cap_bytes": self.cap,
                "state_bytes": self._state_size(), "state_cap_bytes": STATE_CAP}

    def _op_contexts(self, request: dict) -> dict:
        return {"ok": True, "contexts": [
            {"context": node["context"], "url": redact_url(node.get("url")), "popup": bool(node.get("originalOpener")),
             "default": node["context"] == self.context}
            for node in self._top_level()
        ]}

    def _op_open(self, request: dict) -> dict:
        target = request.get("url")
        if not allowed_navigation(target):
            raise ZenError("url_not_allowed", "Only http, https and about:blank addresses can be opened.")
        context, _ = self._resolve(request)
        self.context = context
        result = self.session.command("browsingContext.navigate",
                                      {"context": context, "url": target, "wait": "complete"}, timeout=60)
        return {"ok": True, "context": context, "url": redact_url(result.get("url"))}

    def _op_page(self, request: dict) -> dict:
        # Internal, for `fill`: the full address goes to the client process, which never prints it.
        context, url = self._resolve(request)
        return {"ok": True, "context": context, "url": url}

    def _op_text(self, request: dict) -> dict:
        context, url = self._resolve(request)
        selector = _selector(request, required=False)
        max_chars = request.get("max_chars", MAX_CHARS[1])
        if type(max_chars) is not int or not MAX_CHARS[0] <= max_chars <= MAX_CHARS[2]:
            raise _invalid()
        found = self._call(context, _TEXT, selector, max_chars)
        if not isinstance(found, dict):
            raise ZenError("not_found", "No element matches that selector.")
        return {"ok": True, "context": context, "url": redact_url(url), **found}

    def _op_inputs(self, request: dict) -> dict:
        context, url = self._resolve(request)
        found = self._call(context, _INPUTS, MAX_CONTROLS)
        controls = found.get("controls") if isinstance(found, dict) else None
        if not isinstance(controls, list):
            raise ZenError("script_failed", "The page's controls couldn't be listed.")
        for control in controls:
            if isinstance(control, dict) and control.get("action"):
                control["action"] = redact_url(control["action"])
        return {"ok": True, "context": context, "url": redact_url(url), "controls": controls,
                "truncated": found.get("total", 0) > len(controls)}

    def _op_click(self, request: dict) -> dict:
        context, _ = self._resolve(request)
        target = self._call(context, _CLICK_TARGET, _selector(request))
        if not isinstance(target, dict) or "node" not in target:
            raise ZenError("not_found" if target == 0 else "not_unique", "The selector must match exactly one element.")
        origin = {"type": "element", "element": {"sharedId": target["node"]}}
        try:
            self.session.command("input.performActions", {"context": context, "actions": [{
                "type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"},
                "actions": [{"type": "pointerMove", "x": 0, "y": 0, "origin": origin},
                            {"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0}],
            }]})
        finally:
            self.session.command("input.releaseActions", {"context": context})
        return {"ok": True, "context": context}

    def _op_upload(self, request: dict) -> dict:
        context, url = self._resolve(request)
        origin = request.get("origin")
        path = request.get("path")
        if (not isinstance(origin, str) or not origin.startswith("https://")
                or origin != "https://" + urlsplit(url).netloc or not url.startswith(origin + "/")):
            raise ZenError("wrong_origin", "The upload page does not match the requested HTTPS origin.")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise ZenError("invalid_file", "Supply the absolute path of one regular file.")
        node = self._call(context, """(selector, origin) => {
            if (window.top !== window || location.origin !== origin) return null;
            const nodes = document.querySelectorAll(selector);
            const field = nodes[0];
            return nodes.length === 1 && field instanceof HTMLInputElement &&
                field.type === "file" && !field.matches(":disabled") ? field : null;
        }""", _selector(request), origin)
        if not isinstance(node, dict) or "node" not in node:
            raise ZenError("not_found", "Select one enabled file input on the requested site.")
        self.session.command("input.setFiles", {"context": context, "element": {"sharedId": node["node"]},
                                                "files": [path]})
        return {"ok": True, "context": context}

    def _op_type(self, request: dict) -> dict:
        context, _ = self._resolve(request)
        text = request.get("text")
        if not isinstance(text, str):
            raise _invalid()
        outcome = self._call(context, _TYPE, _selector(request), text)
        if outcome == "not_a_text_field":
            raise ZenError("not_a_text_field", "That element isn't a text input or text area.")
        if outcome != "typed":
            raise ZenError("not_found" if outcome == "count:0" else "not_unique",
                           "The selector must match exactly one element.")
        return {"ok": True, "context": context}

    def _op_select(self, request: dict) -> dict:
        context, _ = self._resolve(request)
        value = request.get("value")
        if not isinstance(value, str):
            raise _invalid()
        outcome = self._call(context, _SELECT, _selector(request), value)
        if outcome == "not_a_select":
            raise ZenError("not_a_select", "That element isn't a <select> dropdown.")
        if outcome == "no_such_option":
            raise ZenError("no_such_option", "No option in that <select> matches that value or label.")
        if outcome != "selected":
            raise ZenError("not_found" if outcome == "count:0" else "not_unique",
                           "The selector must match exactly one element.")
        return {"ok": True, "context": context}

    def _op_wait(self, request: dict) -> dict:
        context, _ = self._resolve(request)
        selector, prefix = _selector(request, required=False), request.get("url_prefix")
        timeout = request.get("timeout", 10.0)
        if (
            (selector is None) == (prefix is None) or (prefix is not None and not isinstance(prefix, str))
            or type(timeout) not in (int, float) or not 0 < timeout <= MAX_WAIT
        ):
            raise _invalid()
        deadline = time.monotonic() + timeout
        while True:
            try:
                tops = {node["context"]: node.get("url", "") for node in self._top_level(timeout=5)}
                if context not in tops:
                    raise ZenError("no_such_context", "The page closed while waiting.")
                url = tops[context]
                if prefix is not None and isinstance(url, str) and url.startswith(prefix):
                    return {"ok": True, "context": context, "url": redact_url(url)}
                if selector is not None and self._call(context, _COUNT, selector, timeout=5):
                    return {"ok": True, "context": context, "url": redact_url(url)}
            except ZenError as error:
                if error.reason != "script_failed":
                    raise
            except (bidi.BiDiError, TimeoutError):
                pass  # a page between documents has no realm to run in: keep waiting
            if time.monotonic() >= deadline:
                raise ZenError("timeout", "The wait timed out.")
            time.sleep(0.25)

    def _op_screenshot(self, request: dict) -> dict:
        context, _ = self._resolve(request)
        shot = self.session.command("browsingContext.captureScreenshot", {"context": context}, timeout=60)
        try:
            data = base64.b64decode(shot.get("data", ""), validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise ZenError("script_failed", "The screenshot couldn't be read.") from None
        folder = self.run_dir / "screenshots"
        os.makedirs(folder, 0o700, exist_ok=True)
        self.shots += 1
        path = folder / f"shot-{self.shots:03d}.png"
        _write_private(path, data)
        return {"ok": True, "context": context, "path": str(path)}

    def _op_fill(self, request: dict) -> dict:
        context, _ = self._resolve(request)
        arguments = request.get("arguments")
        names = {"origin", "url", "selectors", "username", "password"}
        if (
            not isinstance(arguments, dict) or set(arguments) != names
            or not all(isinstance(arguments[name], str) for name in names - {"selectors"})
            or not isinstance(arguments["selectors"], list) or len(arguments["selectors"]) != 4
            or not all(isinstance(selector, str) for selector in arguments["selectors"])
        ):
            raise _invalid()
        filled = self._call(context, _vault().FILL_LOGIN_FORM, arguments)
        return {"ok": True, "filled": filled is True}

    _OPS: dict[str, Callable[[_Supervisor, dict], dict]] = {
        "stop": _op_stop, "status": _op_status, "contexts": _op_contexts, "open": _op_open, "page": _op_page,
        "text": _op_text, "inputs": _op_inputs, "click": _op_click, "upload": _op_upload, "type": _op_type, "select": _op_select,
        "wait": _op_wait, "screenshot": _op_screenshot, "fill": _op_fill,
    }


def _selector(request: Mapping[str, object], *, required: bool = True) -> str | None:
    selector = request.get("selector")
    if selector is None and not required:
        return None
    if not isinstance(selector, str) or not selector:
        raise _invalid()
    return selector


def _vault():
    """The password manager's helper module, loaded only by the commands that sign in."""
    scripts = str(SCRIPTS.parents[1] / "vaultwarden" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import vw
    return vw


def _bidi_failure(code: str) -> dict:
    reasons = {
        "no such frame": ("no_such_context", "That page is gone."),
        "no such element": ("not_found", "The element is gone."),
        "move target out of bounds": ("not_clickable", "The element isn't visible on the page."),
        "unknown error": ("browser_error", "The browser couldn't do that (a download, a blocked page, or an error)."),
    }
    reason, message = reasons.get(code, ("browser_error", "The browser refused that command."))
    return {"ok": False, "reason": reason, "error": message}


def _read_all(conn: socket.socket, limit: int) -> bytes:
    chunks, size = [], 0
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > limit:
            raise ValueError("too large")
        chunks.append(chunk)


def _daemon_main() -> int:
    """Supervisor entry: config JSON on stdin, one readiness line on stdout, then serve until stopped."""
    harden_process()
    ready = os.fdopen(os.dup(1), "w")
    supervisor = None
    reason = "crashed"

    def on_signal(signum, frame):
        # Raise once: a second signal must not interrupt the cleanup this one starts.
        signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
        raise _Stop

    for sig in _STOP_SIGNALS:
        signal.signal(sig, on_signal)
    try:
        config = json.loads(sys.stdin.read(MAX_REQUEST))
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        os.close(devnull)
        supervisor = _Supervisor(config)
        try:
            ready.write(json.dumps(supervisor.launch(), ensure_ascii=True) + "\n")
        except ZenError as error:
            reason = "start_failed"
            ready.write(json.dumps({"ok": False, "reason": error.reason, "error": error.message}) + "\n")
            return 1
        ready.close()
        reason = supervisor.serve()
        return 0
    except _Stop:
        reason = "signal"
        return 0
    except Exception:
        if not ready.closed:
            reason = "start_failed"
            ready.write(json.dumps({"ok": False, "reason": "start_failed", "error": "The browser didn't start."}) + "\n")
        return 1
    finally:
        # No second signal may interrupt the cleanup.
        signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
        if not ready.closed:
            ready.close()
        if supervisor is not None:
            supervisor.cleanup(reason)


# --- Client -----------------------------------------------------------------------------------


def _session_state(run_dir: Path) -> str:
    try:
        info = json.loads((run_dir / "session.json").read_text()[:65536])
    except (OSError, ValueError):
        raise ZenError("no_session", "No browser session runs in that directory. Run `start` first.") from None
    if not isinstance(info, dict):
        raise ZenError("no_session", "No browser session runs in that directory. Run `start` first.")
    if "stopped" in info:
        stopped = info["stopped"] if info["stopped"] in _STOP_REASONS else "stopped"
        raise ZenError("session_stopped", f"The session in that directory has ended ({stopped}). Start a new one.")
    if not isinstance(info.get("state"), str):
        raise ZenError("no_session", "No browser session runs in that directory. Run `start` first.")
    return info["state"]


def request(run_dir: Path, payload: Mapping[str, object], *, timeout: float = 90.0) -> dict:
    """Send one request to the run's supervisor and return its JSON reply."""
    state = _session_state(run_dir)
    try:
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ZenError("no_session", "The session's state is gone. Start a new one.") from None
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ZenError("unsafe_state_dir", "The session's state directory isn't private.")
        message = json.dumps(payload).encode()
        if len(message) > MAX_REQUEST:
            raise ZenError("invalid_arguments", "The request is too large.")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            try:
                # Through the directory's descriptor, so long temporary paths fit the socket address.
                conn.connect(f"/proc/self/fd/{directory}/control.sock")
                conn.sendall(message)
                conn.shutdown(socket.SHUT_WR)
                data = _read_all(conn, MAX_REPLY)
            except (FileNotFoundError, ConnectionRefusedError):
                raise ZenError("no_session", "The session's supervisor isn't running. Start a new one.") from None
            except socket.timeout:
                raise ZenError("timeout", "The browser didn't answer in time.") from None
    finally:
        os.close(directory)
    try:
        reply = json.loads(data)
    except ValueError:
        raise ZenError("browser_gone", "The session ended while answering.") from None
    if not isinstance(reply, dict):
        raise ZenError("browser_gone", "The session ended while answering.")
    if reply.get("ok") is not True:
        raise ZenError(str(reply.get("reason", "browser_error")), str(reply.get("error", "The command failed.")))
    return reply


def _inside_git_repo(path: Path) -> bool:
    if (path / ".git").exists():
        return True
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        real = probe.resolve(strict=True)
    except OSError:
        raise ZenError("run_dir_unusable", "The run directory's parent must exist and be writable.") from None
    return any((ancestor / ".git").exists() for ancestor in (real, *real.parents))


def _prepare_run_dir(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    if _inside_git_repo(path):
        raise ZenError("run_dir_in_repo", "The run directory must be outside any git repository.")
    try:
        os.mkdir(path, 0o700)
        return path
    except FileExistsError:
        pass
    except OSError:
        raise ZenError("run_dir_unusable", "The run directory's parent must exist and be writable.") from None
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ZenError("run_dir_unusable", "The run directory must be a directory of this user, not a link.")
    if any(path.iterdir()):
        raise ZenError("run_dir_not_empty", "Name a new or empty run directory for each session.")
    os.chmod(path, 0o700)
    return path


def _daemon_command() -> list[str]:
    return [sys.executable, "-I", "-B", os.path.abspath(__file__), "_serve"]


def start_session(
    run_dir: Path, *, domains: Iterable[str] = (), source_profile: Path | None = None, cap_mb: int = CAP_MB[1],
    idle_seconds: float = IDLE_MINUTES[1] * 60, max_seconds: float = MAX_MINUTES[1] * 60,
    zen_binary: Path = ZEN_BINARY, sway_binary: Path = SWAY_BINARY, bwrap_binary: Path = BWRAP_BINARY,
    headless: bool = False, container: str | None = None, profile_name: str | None = None,
    environ: Mapping[str, str] = os.environ,
) -> dict:
    """Start a session's supervisor in the background and return its readiness report."""
    if profile_name is not None and (domains or source_profile is not None or container is not None):
        raise ZenError("profile_conflict", "Named profiles cannot import desktop browser state.")
    kept = sorted({validate_domain(domain) for domain in domains})
    chosen_container = _normalize_container(container)
    excluded_hosts: list[str] = []
    if kept:
        for domain in kept:
            _check_not_vault_domain(domain, environ)
        excluded_hosts = sorted(_excluded_vault_hosts(environ))
    run_dir = _prepare_run_dir(run_dir)
    source = None
    if kept:
        source = Path(os.path.abspath(source_profile)) if source_profile else default_profile(environ)
    config = {"run_dir": str(run_dir), "domains": kept, "excluded_hosts": excluded_hosts,
              "container": chosen_container, "source_profile": str(source) if source else None,
              "cap_bytes": cap_mb * MiB, "idle_seconds": idle_seconds, "max_seconds": max_seconds,
              "zen_binary": str(zen_binary), "sway_binary": str(sway_binary), "bwrap_binary": str(bwrap_binary),
              "headless": headless, "profile_name": profile_name}
    proc = subprocess.Popen(_daemon_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, cwd="/")
    proc.stdin.write(json.dumps(config).encode())
    proc.stdin.close()
    readable, _, _ = select.select([proc.stdout], [], [], START_TIMEOUT)
    line = proc.stdout.readline(MAX_REQUEST) if readable else b""
    proc.stdout.close()
    try:
        reply = json.loads(line)
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        raise ZenError("start_failed", "The browser didn't start. See zen.log in the run directory.")
    if reply.get("ok") is not True:
        raise ZenError(str(reply.get("reason", "start_failed")), str(reply.get("error", "The browser didn't start.")))
    return reply


def fill(run_dir: Path, item_id: str, selectors: tuple[str, str, str, str], *, context: str | None = None,
         environ: Mapping[str, str] = os.environ) -> dict:
    """Fill and submit the page's login form from one vault item, through vw's checks.

    The vault is read in this process, which keeps the caller's environment and terminal as
    ``rbw-agent`` expects; the values go only to the supervisor's socket, never to output.
    """
    harden_process()
    vw = _vault()
    page = request(run_dir, {"op": "page", "context": context})

    def evaluate(source: str, arguments: dict[str, object]) -> bool:
        if source is not vw.FILL_LOGIN_FORM:
            raise vw.VaultError("invalid_arguments", "Invalid arguments.")
        try:
            reply = request(run_dir, {"op": "fill", "context": page["context"], "arguments": arguments})
        except ZenError as error:
            # Keep the supervisor's own reason: after a timeout the form may already be submitted.
            raise vw.VaultError(error.reason, error.message) from None
        return reply.get("filled") is True

    try:
        return vw.fill_login(item_id, page["url"], selectors, evaluate=evaluate, environ=environ)
    except vw.VaultError as error:
        raise ZenError(error.reason, error.message) from None


# --- Command line -----------------------------------------------------------------------------


class _SilentArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises ZenError without printing raw arguments."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["allow_abbrev"] = False
        kwargs["exit_on_error"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise _invalid() from None


def _bounded(kind: type, low: float, high: float) -> Callable[[str], object]:
    def parse(text: str) -> object:
        value = kind(text)
        if not low <= value <= high:
            raise ValueError
        return value
    return parse


def _build_parser() -> _SilentArgumentParser:
    parser = _SilentArgumentParser(prog="zen.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_SilentArgumentParser)
    default_run_dir = os.environ.get("ZEN_RUN_DIR") or None

    def command(name: str, help_text: str, *, context: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--run-dir", required=not default_run_dir, default=default_run_dir,
                         help="The session's run directory, as given to start (default: $ZEN_RUN_DIR).")
        if context:
            sub.add_argument("--context", type=_context_id, help="A page's context id from `contexts` (default: the last opened).")
        return sub

    start = command("start", "Start a private GUI Zen (in private Sway) in a new or empty run directory.", context=False)
    start.add_argument("--domain", action="append", default=[],
                       help="Copy the user's cookies for this registrable domain and its subdomains. Repeatable.")
    start.add_argument("--profile", dest="profile_name", help="Reuse this private agent profile across restarts.")
    start.add_argument("--source-profile", help="Zen profile to copy cookies from (default: Zen's default profile).")
    start.add_argument("--container", help="Pin cookie copy to one Zen container: 'default' or a container id.")
    start.add_argument("--cap-mb", type=_bounded(int, CAP_MB[0], CAP_MB[2]), default=CAP_MB[1],
                       help=f"Stop the session once the run directory passes this size (default {CAP_MB[1]}).")
    start.add_argument("--idle-minutes", type=_bounded(int, IDLE_MINUTES[0], IDLE_MINUTES[2]), default=IDLE_MINUTES[1],
                       help=f"Stop after this long without a command (default {IDLE_MINUTES[1]}).")
    start.add_argument("--max-minutes", type=_bounded(int, MAX_MINUTES[0], MAX_MINUTES[2]), default=MAX_MINUTES[1],
                       help=f"Stop after this long in all (default {MAX_MINUTES[1]}).")
    start.add_argument("--headless", action="store_true",
                       help="Run Zen with --headless instead of a private Sway compositor.")
    stopping = command("stop", "Stop the session, delete disposable state, and prune logs and screenshots.", context=False)
    stopping.add_argument("--keep-artifacts", action="store_true",
                          help="Keep zen.log and screenshots/ after stopping.")
    command("status", "Report the session's age and size.", context=False)
    command("contexts", "List open pages, popups included, with their context ids.", context=False)
    opening = command("open", "Open an http(s) address (or about:blank) and wait for it to load.")
    opening.add_argument("url")
    text = command("text", "Print the page's visible text, or one element's.")
    text.add_argument("--selector")
    text.add_argument("--max-chars", type=_bounded(int, MAX_CHARS[0], MAX_CHARS[2]), default=MAX_CHARS[1])
    command("inputs", "List forms, inputs and buttons with selectors, without their values.")
    clicking = command("click", "Click the one element matching a CSS selector, as a user would.")
    clicking.add_argument("selector")
    upload = command("upload", "Attach one local file to an HTTPS page by exact origin.")
    upload.add_argument("selector")
    upload.add_argument("path")
    upload.add_argument("--origin", required=True)
    typing = command("type", "Set a text field's value. Not for secrets: use fill for logins.")
    typing.add_argument("selector")
    typing.add_argument("text")
    selecting = command("select", "Choose an option in a <select> dropdown by value or label.")
    selecting.add_argument("selector")
    selecting.add_argument("value")
    waiting = command("wait", "Wait until an element exists or the address starts with a prefix.")
    target = waiting.add_mutually_exclusive_group(required=True)
    target.add_argument("--selector")
    target.add_argument("--url-prefix")
    waiting.add_argument("--timeout", type=_bounded(float, 0.1, MAX_WAIT), default=10.0)
    command("screenshot", "Save a PNG of the page under the run directory's screenshots/.")
    filling = command("fill", "Fill and submit a login form from a vault item; prints no values.")
    filling.add_argument("item", help="The item's id from `vw.py list`.")
    filling.add_argument("--form", required=True)
    filling.add_argument("--user-selector", required=True)
    filling.add_argument("--password-selector", required=True)
    filling.add_argument("--submit", required=True)
    return parser


def _context_id(text: str) -> str:
    if not _CONTEXT_ID.fullmatch(text):
        raise ValueError
    return text


def _run(args: argparse.Namespace) -> dict:
    run_dir = Path(args.run_dir)
    if args.command == "start":
        return start_session(run_dir, domains=args.domain, source_profile=args.source_profile, cap_mb=args.cap_mb,
                             idle_seconds=args.idle_minutes * 60, max_seconds=args.max_minutes * 60,
                             headless=args.headless, container=args.container, profile_name=args.profile_name)
    if args.command == "fill":
        return fill(run_dir, args.item, (args.form, args.user_selector, args.password_selector, args.submit),
                    context=args.context)
    if args.command == "open" and not allowed_navigation(args.url):
        raise ZenError("url_not_allowed", "Only http, https and about:blank addresses can be opened.")
    payload: dict[str, object] = {"op": args.command}
    for name in ("context", "url", "path", "origin", "selector", "text", "value", "url_prefix", "timeout", "max_chars"):
        if getattr(args, name, None) is not None:
            payload[name] = getattr(args, name)
    if args.command == "stop" and args.keep_artifacts:
        payload["keep_artifacts"] = True
    timeout = (args.timeout + 30) if args.command == "wait" else 90.0
    reply = request(run_dir, payload, timeout=timeout)
    if args.command == "stop":
        reply["profile_deleted"] = _wait_until_stopped(run_dir)
    return reply


def _wait_until_stopped(run_dir: Path, timeout: float = 20.0) -> bool:
    """Wait for the supervisor to finish cleanup and return whether the profile directory is gone."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = json.loads((run_dir / "session.json").read_text()[:65536])
        except (OSError, ValueError):
            info = None
        if isinstance(info, dict) and "stopped" in info:
            return bool(info.get("profile_deleted", False))
        time.sleep(0.1)
    return False


def _report(reason: str, message: str) -> int:
    print(json.dumps({"ok": False, "reason": reason, "error": message}, ensure_ascii=True))
    return 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: one JSON object on stdout, nothing on stderr."""
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["_serve"]:
        return _daemon_main()
    try:
        payload = _run(_build_parser().parse_args(argv))
    except argparse.ArgumentError:
        return _report("invalid_arguments", "Invalid arguments.")
    except ZenError as error:
        return _report(error.reason, error.message)
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        return _report("invalid_arguments", "Invalid arguments.")
    except Exception:
        return _report("internal_error", "Unexpected error.")
    print(json.dumps(payload, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
