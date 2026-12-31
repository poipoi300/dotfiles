#!/usr/bin/env python3
"""Vaultwarden helper for agents, backed by ``rbw``.

``status`` reports whether the vault is unlocked. ``list`` shows items
without secrets, ``get`` prints one field of one item, and ``add`` and
``edit`` write items without taking secrets on the command line. Every
command runs only while ``rbw`` is already unlocked, so none opens a
password prompt, and none lists, reads, or modifies Vaultwarden's own
login or master password.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import hmac
from ipaddress import IPv4Address, ip_address
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import NoReturn
import unicodedata
from urllib.parse import SplitResult, parse_qs, quote, unquote, urlsplit, urlunsplit

DEFAULT_TIMEOUT_SECONDS = 15
READ_TIMEOUT_SECONDS = 60
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Vaultwarden's own login stays out of reach: get refuses any value that is the master password,
# and list and get also skip items named like the vault or saved for its server.
_OFFICIAL_VAULT_HOSTS = frozenset({"bitwarden.com", "bitwarden.eu"})
_IDEOGRAPHIC_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
_SERVER_KEYS = ("base_url", "identity_url", "ui_url", "notifications_url")
_TOTP_ALGORITHMS = frozenset({"sha1", "sha256", "sha512"})
_STEAM_ALPHABET = "23456789BCDFGHJKMNPQRTVWXY"
_FIELD_NAME = re.compile(r"[\x20-\x7e]{1,128}")
# Bitwarden clients count a master password's length in UTF-16 units and refuse fewer than this.
_MIN_MASTER_PASSWORD = 8
# Longest run of words tested as a spaced passphrase.
_PASSPHRASE_WORDS = 8
# Quotes, brackets and other punctuation removed from each end of a piece: up to this many, or all.
_MAX_TRIM = 4
# Longer tokens, such as lines of a key or certificate, are tested alone but never as part of a passphrase.
_MAX_PASSPHRASE_WORD = 40
_LABEL_SEPARATORS = ":="
# Zero-width joiners stay: they hold emoji sequences and some scripts together.
_JOINERS = frozenset("\u200c\u200d")
# One test costs one key derivation; past this many an item takes too long to clear.
_MAX_CANDIDATES = 4096
# Default-ignorable characters outside category Cf, which browsers also drop from host names.
_IGNORABLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
_PUNYCODE_LABEL = re.compile(r"(?<![0-9a-z-])xn--([0-9a-z-]+)")
_IPV4_PART = {16: re.compile(r"[0-9a-f]*"), 8: re.compile(r"[0-7]+"), 10: re.compile(r"[0-9]+")}
_ORIGIN_MATCHES = (None, "0", "domain", "1", "host")
_DIAGNOSTIC_ENV = {
    "DEBUG", "DEBUGP", "PWDEBUG", "NODE_DEBUG", "NODE_DEBUG_NATIVE", "NODE_OPTIONS", "SSLKEYLOGFILE",
}
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_CREDENTIAL_ACTIONS = frozenset({"get", "store", "erase"})
# A host name or IPv4 address with an optional port, as git names it; _https_url checks it further.
_CREDENTIAL_HOST = re.compile(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# Commands whose standard output belongs to another program: their own errors go to stderr.
_PASSTHROUGH_COMMANDS = ("exec", "git-credential")
_MAX_CREDENTIAL_REQUEST = 65536
_MAX_WRITE_PAYLOAD = 1024 * 1024
_EXEC_STATUS = {"exec_failed": 126, "command_not_found": 127}
_NON_EDITABLE_DATA_KEYS = frozenset({"cardholder_name", "private_key", "first_name"})
_LOGIN_DATA_KEYS = frozenset({"username", "password", "uris", "totp"})
_ADD_JSON_KEYS = frozenset({"password", "notes", "totp"})
_EDIT_JSON_KEYS = frozenset({"password", "notes", "append_notes", "totp"})

_CHECK_LOGIN_FORM = r"""
({origin, selectors}) => {
    if (self.origin !== origin || location.origin !== origin) return false;

    function onlyMatch(selector) {
        const matches = document.querySelectorAll(selector);
        return matches.length === 1 ? matches[0] : null;
    }

    try {
        const [form, user, password, submit] = selectors.map(onlyMatch);
        if (!(form instanceof HTMLFormElement) ||
            !(user instanceof HTMLInputElement) || !["text", "email"].includes(user.type) ||
            !(password instanceof HTMLInputElement) || password.type !== "password" ||
            !(submit instanceof HTMLButtonElement || submit instanceof HTMLInputElement) ||
            (submit.type !== "submit" && !(submit instanceof HTMLInputElement && submit.type === "image")) ||
            [user, password, submit].some(control => control.form !== form)) return false;

        // Named inputs can shadow form.action, form.method, and form.getAttribute.
        const attr = (element, name) => Element.prototype.getAttribute.call(element, name);
        const method = attr(submit, "formmethod") ?? attr(form, "method");
        if (method?.toLowerCase() !== "post") return false;

        const action = attr(submit, "formaction") ?? attr(form, "action") ?? "";
        const {protocol, origin: destination, username, password: userInfo} =
            new URL(action || document.URL, document.baseURI);
        return protocol === "https:" && destination === origin && !username && !userInfo;
    } catch {
        return false;
    }
}
"""

# Runs in one call, in a realm the page's scripts can't reach (a WebDriver BiDi sandbox): checks the
# top-level page and its form, sets both values through the native setter, checks again after the
# page's input handlers ran, and only then submits. Values go into properties, never attributes.
FILL_LOGIN_FORM = (
    "({origin, url, selectors, username, password}) => {\n"
    "    const check = " + _CHECK_LOGIN_FORM.strip() + ";\n"
    r"""
    const unchanged = () => window.top === window && document.URL === url && check({origin, selectors});
    if (!unchanged()) return false;
    const [form, user, secret, submit] = selectors.map(selector => document.querySelector(selector));
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
    for (const [input, value] of [[user, username], [secret, password]]) {
        setValue.call(input, value);
        for (const type of ["input", "change"]) input.dispatchEvent(new Event(type, {bubbles: true}));
    }
    if (!unchanged()) {
        setValue.call(secret, "");
        return false;
    }
    form.requestSubmit(submit);
    return true;
}
"""
)
_MAX_SELECTOR = 1024


class VaultError(Exception):
    """Sanitized failure with a fixed machine-readable reason code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class _SilentArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises VaultError without printing raw arguments to stderr."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["allow_abbrev"] = False
        kwargs["exit_on_error"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise VaultError("invalid_arguments", "Invalid arguments.") from None


def _https_url(url: object) -> tuple[str, SplitResult] | None:
    if not isinstance(url, str) or re.search(r"[^\x21-\x7e]|[\\#]", url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", parts.netloc):
            return None
        host = parts.hostname
        if host is None:
            return None
        labels = host.removesuffix(".").split(".")
        if not all(_HOST_LABEL.fullmatch(label) for label in labels):
            return None
        # A numeric final label invokes IPv4 parsing in the browser. Allow canonical IPv4 only.
        if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
            host = str(IPv4Address(host.removesuffix(".")))
        port = parts.port
    except ValueError:
        return None

    authority = host if port in (None, 443) else f"{host}:{port}"
    return f"https://{authority}", parts


def _within_path(path: str, prefix: str) -> bool:
    for segment in (*path.split("/"), *prefix.split("/")):
        decoded = unquote(segment)
        if decoded in {".", ".."} or "/" in decoded or "\\" in decoded:
            return False
    subtree = prefix if prefix.endswith("/") else prefix + "/"
    return path == prefix or path.startswith(subtree)


def saved_uri_allows(url: str, entries: Iterable[object]) -> bool:
    """Check dummy saved-URI records using a single HTTPS origin.

    Exact mode compares the complete address. Starts-with mode authorizes
    the configured path and its subtree, with no saved query. Default,
    domain and host modes are limited to the saved origin.
    """
    requested = _https_url(url)
    if requested is None:
        return False
    origin, parts = requested
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        saved_uri = entry.get("uri")
        saved = _https_url(saved_uri)
        if saved is None or saved[0] != origin:
            continue

        mode = entry.get("match_type")
        if type(mode) is int:
            mode = str(mode)
        if mode in _ORIGIN_MATCHES:
            return True
        if mode in ("3", "exact") and url == saved_uri:
            return True
        if mode in ("2", "starts_with") and isinstance(saved_uri, str) and "?" not in saved_uri:
            if _within_path(parts.path or "/", saved[1].path or "/"):
                return True
    return False


def login_form_matches(
    *,
    login_url: str,
    page_url: str,
    frame_url: str,
    selectors: tuple[str, str, str, str],
    evaluate: Callable[[str, dict[str, object]], object],
) -> bool:
    """Inspect an inert fixture's form, username, password and submit selectors in order."""
    login = _https_url(login_url)
    if login is None:
        return False
    origin = login[0]
    for url in (page_url, frame_url):
        observed = _https_url(url)
        if observed is None or observed[0] != origin:
            return False
    try:
        return evaluate(_CHECK_LOGIN_FORM, {"origin": origin, "selectors": list(selectors)}) is True
    except Exception:
        return False


def scrub_playwright_debug_environment(environ: MutableMapping[str, str]) -> None:
    """Clear diagnostics before the fixture imports Playwright or starts its driver."""
    for name in tuple(environ):
        if name in _DIAGNOSTIC_ENV or name.startswith("PW_DEBUG"):
            del environ[name]


def _run_rbw(
    args: list[str],
    *,
    timeout: int,
    stdin_text: str | None = None,
    scrub_env: Iterable[str] = (),
) -> subprocess.CompletedProcess[str]:
    # Leave stdin and the process environment untouched for reads: rbw-agent stores ttyname(stdin)
    # plus the forwarded env as last_environment for SSH prompts, so scrubbing them would misdirect
    # those. Write commands pass piped stdin so rbw accepts input non-interactively without $EDITOR,
    # and drop only secret env vars consumed by --*-env so rbw-agent never captures them.
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "check": False,
        "timeout": timeout,
    }
    if stdin_text is not None:
        kwargs["input"] = stdin_text
    drop = {name for name in scrub_env if name}
    if drop:
        kwargs["env"] = {key: value for key, value in os.environ.items() if key not in drop}
    try:
        return subprocess.run(["rbw", *args], **kwargs)
    except FileNotFoundError:
        raise VaultError("not_installed", "rbw is not installed.") from None
    except subprocess.TimeoutExpired:
        raise VaultError("timeout", "rbw command timed out.") from None
    except (OSError, UnicodeDecodeError):
        raise VaultError("exec_failed", "Failed to execute rbw.") from None


def _run_rbw_unlocked(
    *, timeout: int = DEFAULT_TIMEOUT_SECONDS, scrub_env: Iterable[str] = (),
) -> subprocess.CompletedProcess[str]:
    return _run_rbw(["unlocked"], timeout=timeout, scrub_env=scrub_env)


def status() -> dict[str, bool]:
    """Report whether ``rbw`` is installed and currently unlocked without triggering auth."""
    if shutil.which("rbw") is None:
        return {"ok": True, "installed": False, "unlocked": False}
    result = _run_rbw_unlocked()
    return {"ok": True, "installed": True, "unlocked": result.returncode == 0}


def _require_unlocked(*, scrub_env: Iterable[str] = ()) -> None:
    # Every rbw read calls unlock(), which opens pinentry while locked. Refuse instead.
    if shutil.which("rbw") is None:
        raise VaultError("not_installed", "rbw is not installed.")
    if _run_rbw_unlocked(scrub_env=scrub_env).returncode != 0:
        raise VaultError("locked", "The vault is locked. Run `rbw unlock` in your own terminal.")


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(name)


def _read_rbw_json(args: list[str], *, scrub_env: Iterable[str] = ()) -> object:
    result = _run_rbw(args, timeout=READ_TIMEOUT_SECONDS, scrub_env=scrub_env)
    if result.returncode != 0:
        raise VaultError("rbw_failed", "rbw could not read the vault.")
    try:
        return json.loads(result.stdout, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise VaultError("rbw_failed", "rbw returned unreadable output.") from None


def _unreadable_output() -> VaultError:
    return VaultError("rbw_failed", "rbw returned unreadable output.")


def _rbw_write_error(action: str, result: subprocess.CompletedProcess[str]) -> VaultError:
    match = re.search(r"api request returned error:\s*(\d{3})\b", result.stderr or "")
    if match:
        code = match.group(1)
        if code == "422":
            return VaultError(
                "rbw_server_422",
                f"rbw could not {action} the item (HTTP 422; rbw 1.15 lacks encryptedFor required by Vaultwarden 1.37+, see doy/rbw#385).",
            )
        return VaultError("rbw_failed", f"rbw could not {action} the item (HTTP {code}).")
    return VaultError("rbw_failed", f"rbw could not {action} the item.")


def _xdg_home(environ: Mapping[str, str], name: str, fallback: str) -> Path:
    # Same rule as the directories crate rbw uses: relative XDG paths are ignored.
    value = environ.get(name, "")
    if value and os.path.isabs(value):
        return Path(value)
    return Path(environ.get("HOME") or Path.home()) / fallback


def _profile_dir(environ: Mapping[str, str]) -> str:
    # The directories crate lowercases the project name and drops its whitespace.
    profile = environ.get("RBW_PROFILE", "")
    return "".join(f"rbw-{profile}".lower().split()) if profile else "rbw"


def _db_component(text: str) -> str:
    # rbw's INVALID_PATH set: controls, non-ASCII, '/', '%' and ':'.
    return "".join(
        f"%{byte:02X}" if byte < 0x20 or byte > 0x7E or chr(byte) in "/%:" else chr(byte)
        for byte in text.encode("utf-8")
    )


def _load_state(path: Path) -> object:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle, parse_constant=_reject_constant)
    except FileNotFoundError:
        raise VaultError(
            "not_configured", "rbw is not set up. Run `rbw config set` and `rbw login` in your own terminal."
        ) from None
    except (OSError, ValueError, RecursionError):
        raise VaultError("unreadable_state", "Could not read rbw's local files.") from None


def _unreadable_state() -> VaultError:
    return VaultError("unreadable_state", "Could not read rbw's local files.")


def _fold(text: str) -> str:
    """Fold look-alike spellings together.

    Covers percent-encoding, compatibility forms, invisible characters, the tabs and newlines
    browsers drop from URLs, and punycode labels in either IDNA version.
    """
    text = unicodedata.normalize("NFKC", unquote(text))
    text = "".join(char for char in text if unicodedata.category(char) != "Cf" and char not in "\t\r\n")
    text = _IGNORABLE.sub("", text)
    text = _PUNYCODE_LABEL.sub(_decode_label, text.translate(_IDEOGRAPHIC_DOTS).lower())
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\[([0-9a-f:.]+)\]", _short_ipv6, text)


def _decode_label(match: re.Match[str]) -> str:
    # Raw RFC 3492 decoding, so IDNA2003 and IDNA2008 spellings (such as ß) meet after casefolding.
    try:
        return match.group(1).encode("ascii").decode("punycode")
    except UnicodeError:
        return match.group(0)


def _whatwg_ipv4(host: str) -> str | None:
    """The dotted address a browser reads from a numeric host such as ``3232235786`` or ``0xc0.0xa8.1.10``."""
    parts = host.split(".")
    if parts and not parts[-1]:
        parts.pop()
    if not 1 <= len(parts) <= 4:
        return None
    numbers = []
    for part in parts:
        if part[:2] == "0x":
            base, digits = 16, part[2:]
        elif len(part) > 1 and part.startswith("0"):
            base, digits = 8, part[1:]
        else:
            base, digits = 10, part
        if not _IPV4_PART[base].fullmatch(digits):
            return None
        numbers.append(int(digits, base) if digits else 0)
    if any(number > 255 for number in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    value = numbers[-1] + sum(number << (8 * (3 - index)) for index, number in enumerate(numbers[:-1]))
    return str(IPv4Address(value))


def _short_ipv6(match: re.Match[str]) -> str:
    try:
        return f"[{ip_address(match.group(1)).compressed}]"
    except ValueError:
        return match.group(0)


def _host_forms(host: str) -> set[str]:
    """Spellings of one host: as configured, IDNA ASCII and Unicode, and IPv6 short and long."""
    host = host.rstrip(".").casefold()
    forms = {host}
    for encode, decode in (("idna", "ascii"), ("ascii", "idna")):
        try:
            forms.add(host.encode(encode).decode(decode).casefold())
        except UnicodeError:
            pass
    try:
        address = ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        forms |= {address.compressed, address.exploded}
    if (address := _whatwg_ipv4(host)) is not None:
        forms.add(address)
    forms |= {_fold(form) for form in forms}
    return {form for form in forms if form}


def _simple_host(uri: object) -> str | None:
    if not isinstance(uri, str) or not uri.strip():
        return None
    text = uri.strip()
    if "://" not in text:
        text = "https://" + text
    try:
        host = urlsplit(text).hostname
    except ValueError:
        return None
    return host.rstrip(".").lower() if host else None


_UUID_SEGMENT = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_URL_FILE_EXT = re.compile(r"\.(?:tar\.gz|[a-z0-9]{2,5})$", re.IGNORECASE)
# Unambiguous linear-time CamelCase / PascalCase matcher (every continuation starts with uppercase).
_PASCAL_WORDS = re.compile(r"^(?:[a-z]{2,}|[A-Z][a-z]{2,})(?:[A-Z][a-z]{2,})*$")


def _classify_token_value(raw: str) -> bool:
    if len(raw) < 22:
        return False
    if raw.startswith("eyJ") and "." in raw and all(
        re.fullmatch(r"[A-Za-z0-9_+/=-]+", part) for part in raw.split(".") if part
    ):
        return True
    if _UUID_SEGMENT.fullmatch(raw):
        return True
    # Strip a trailing file extension when the stem itself has no dots (keeps JWTs above intact).
    body = raw
    if "." in body:
        stem = _URL_FILE_EXT.sub("", body)
        if stem != body and "." not in stem and len(stem) >= 20:
            body = stem
    body = body.rstrip("=")
    if len(body) < 22:
        return False
    if re.fullmatch(r"[0-9a-fA-F]{24,}", body):
        return True
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", body):
        return False
    if re.fullmatch(r"[A-Z0-9]{24,}", body) and any("A" <= c <= "Z" for c in body):
        return True
    if _PASCAL_WORDS.fullmatch(body):
        return False
    chunks = [chunk for chunk in re.split(r"[-_]", body) if chunk]
    mixed_chunks = [
        chunk for chunk in chunks
        if any("0" <= c <= "9" for c in chunk) and any(c.isalpha() for c in chunk)
    ]
    if sum(len(chunk) for chunk in mixed_chunks) >= 20:
        return True
    longest_run = max((len(chunk) for chunk in chunks), default=0)
    if longest_run >= 32:
        return True
    if longest_run < 16:
        return False
    has_lower = sum("a" <= c <= "z" for c in body)
    has_upper = sum("A" <= c <= "Z" for c in body)
    has_digit = any("0" <= c <= "9" for c in body)
    if has_digit and (has_lower > 0 or has_upper > 0):
        return True
    if has_lower >= 3 and has_upper >= 3:
        # Irregular case transitions distinguish random base64 tokens from PascalCase route names.
        switches = sum(1 for a, b in zip(body, body[1:]) if a.isalpha() and b.isalpha() and a.isupper() != b.isupper())
        return switches >= 6 or bool(re.search(r"[A-Z]{2}[a-z]|[a-z][A-Z][A-Z]|[a-z][A-Z]$", body))
    return False


def _is_token_segment(segment: str) -> bool:
    if not segment:
        return False
    decoded = unquote(segment)
    if _classify_token_value(decoded):
        return True
    # Handle `key=value` path segments such as `/dl/token=<secret>` (including trailing base64 `=` padding).
    if "=" in decoded:
        key, _, value = decoded.partition("=")
        if re.fullmatch(r"[A-Za-z0-9_-]{1,24}", key) and _classify_token_value(value):
            return True
    return False


def redact_url_path(path: str) -> str:
    """Replace token-like path segments (including JWTs and capability UUIDs) with ``<redacted>``."""
    if not path:
        return path
    return "/".join("<redacted>" if _is_token_segment(seg) else seg for seg in path.split("/"))


def _display_uri(uri: str) -> str | None:
    """A saved address without userinfo, query, fragment or token-like path segments, or None when ambiguous.

    An unencoded ``?``, ``#`` or ``/`` in a saved password ends the authority early and leaves the
    rest of the password, and its ``@``, in the path, query or fragment.
    """
    try:
        parts = urlsplit(uri.strip())
        _ = parts.port  # Raises for a port that isn't a number, such as part of a password.
    except ValueError:
        return None
    if "@" in parts.path + parts.query + parts.fragment:
        return None
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], redact_url_path(parts.path), "", ""))


def _leaf_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _leaf_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaf_strings(item)


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _is_wrapping(char: str) -> bool:
    return char.isspace() or unicodedata.category(char)[0] in "PSZ" or unicodedata.category(char) == "Cf"


def _trimmed(piece: str) -> set[str]:
    """``piece`` with 0 to ``_MAX_TRIM``, or all, of the wrapping characters at each end removed.

    Partial trims keep a password that itself ends in punctuation, such as ``Rex.`` inside ``"Rex."``.
    """
    lead = next((index for index, char in enumerate(piece) if not _is_wrapping(char)), len(piece))
    if lead == len(piece):
        # All punctuation and symbols, which a password can be: trim partway only.
        return {
            piece[start:len(piece) - end]
            for start in range(min(lead, _MAX_TRIM) + 1)
            for end in range(min(lead, _MAX_TRIM) + 1)
            if start + end < len(piece)
        }
    trail = next(index for index, char in enumerate(reversed(piece)) if not _is_wrapping(char))
    return {
        piece[start:len(piece) - end]
        for start in {*range(min(lead, _MAX_TRIM) + 1), lead}
        for end in {*range(min(trail, _MAX_TRIM) + 1), trail}
    }


def _password_candidates(text: str) -> set[str]:
    """Ways ``text`` could hold a password: whole, as a line, either side of a label, or as a run of words."""
    spaced = "".join(
        " " if unicodedata.category(char) == "Cf" and char not in _JOINERS else char for char in text
    )
    pieces = {text, spaced}
    # Split the text as written too: a master password can itself hold an invisible character.
    for source in {text, spaced}:
        words = list(re.finditer(r"\S+", source))
        pieces.update(source.splitlines(), (word.group() for word in words))
        # Runs cross line breaks and keep their own spacing as well as a single-spaced copy.
        for start in range(len(words)):
            for end in range(start, min(start + _PASSPHRASE_WORDS, len(words))):
                if len(words[end].group()) > _MAX_PASSPHRASE_WORD:
                    break
                pieces.add(source[words[start].start():words[end].end()])
                pieces.add(" ".join(word.group() for word in words[start:end + 1]))
    # Labels split off every piece, runs included, so `pw=correct horse battery staple` yields the passphrase.
    pieces |= {
        part
        for piece in pieces
        for separator in _LABEL_SEPARATORS
        for head, _, tail in (piece.partition(separator), piece.rpartition(separator))
        for part in (head, tail)
    }
    candidates = set().union(*(_trimmed(piece) for piece in pieces if piece))
    return {candidate for candidate in candidates if _utf16_length(candidate) >= _MIN_MASTER_PASSWORD}


def _server_hosts_from_config(config: Mapping[str, object]) -> set[str]:
    hosts: set[str] = set()
    for key in _SERVER_KEYS:
        value = config.get(key)
        if value is None:
            continue
        try:
            host = urlsplit(value.strip()).hostname if isinstance(value, str) else None
        except ValueError:
            host = None
        if not host:
            raise _unreadable_state()
        hosts.add(host.rstrip(".").lower())
    return hosts


def vault_hosts(environ: Mapping[str, str] = os.environ) -> frozenset[str]:
    """Official Bitwarden hosts plus any server hosts configured in rbw's config.json.

    Returns only the official hosts when rbw isn't configured yet, and fails closed if
    config.json or its parent directory is unreadable or contains a malformed server URL.
    """
    hosts = set(_OFFICIAL_VAULT_HOSTS)
    config_path = _xdg_home(environ, "XDG_CONFIG_HOME", ".config") / _profile_dir(environ) / "config.json"
    try:
        config = _load_state(config_path)
    except VaultError as error:
        if error.reason == "not_configured":
            try:
                os.lstat(config_path)
            except FileNotFoundError:
                return frozenset(hosts)
            except OSError:
                raise _unreadable_state() from None
            # The path exists as a broken symlink (lstat succeeded, open raised FileNotFoundError): fail closed.
            raise _unreadable_state() from None
        raise
    if not isinstance(config, Mapping):
        raise _unreadable_state()
    hosts |= _server_hosts_from_config(config)
    return frozenset(hosts)


def matches_vault_host(host: object, hosts: Iterable[str]) -> bool:
    """Whether ``host`` matches any vault host in ``hosts`` (or Bitwarden/Vaultwarden names), across IDNA/IPv4/dot spellings."""
    if not isinstance(host, str):
        return False
    name = host.strip().lstrip(".").rstrip(".")
    if not name:
        return False
    folded = _fold(name).lstrip(".").rstrip(".")
    letters = re.sub(r"[^0-9a-z]", "", folded)
    if "vaultwarden" in letters or "bitwarden" in letters:
        return True
    name_forms = _host_forms(name) | _host_forms(folded)
    for vault_host in hosts:
        for form in _host_forms(vault_host):
            if any(candidate == form or candidate.endswith("." + form) for candidate in name_forms):
                return True
    return False


def is_vault_host(host: object, environ: Mapping[str, str] = os.environ) -> bool:
    """Whether ``host`` is a Bitwarden/Vaultwarden host or a subdomain of one."""
    return matches_vault_host(host, vault_hosts(environ))


class _Vault:
    """The parts of rbw's config and local cache that decide what agents may read."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        profile = _profile_dir(environ)
        config = _load_state(_xdg_home(environ, "XDG_CONFIG_HOME", ".config") / profile / "config.json")
        email = config.get("email") if isinstance(config, Mapping) else None
        if not isinstance(email, str) or not email:
            raise VaultError(
                "not_configured", "rbw is not set up. Run `rbw config set` and `rbw login` in your own terminal."
            )
        self.email = email
        base_url = config.get("base_url")
        server = base_url if isinstance(base_url, str) and base_url else "default"
        configured_hosts = set(_OFFICIAL_VAULT_HOSTS) | _server_hosts_from_config(config)
        forms = set().union(*(_host_forms(host) for host in configured_hosts))
        # A vault host counts wherever it appears as a whole host name: in the item name, a URI,
        # a regex URI or a mangled one. Over-matching only hides an item.
        self._vault_host = re.compile("|".join(
            rf"(?<![0-9a-z-]){re.escape(form)}(?![0-9a-z-])" for form in sorted(forms, key=len, reverse=True)
        ))
        self.db_path = (
            _xdg_home(environ, "XDG_CACHE_HOME", ".cache") / profile / f"{_db_component(server)}:{email}.json"
        )
        self._db: Mapping[str, object] | None = None

    def excluded(self, name: object, uris: Iterable[str]) -> bool:
        """Best-effort test for Vaultwarden's own login by its name and saved addresses."""
        if not isinstance(name, str):
            return True
        folded = _fold(name)
        letters = re.sub(r"[^0-9a-z]", "", folded)
        if "vaultwarden" in letters or "bitwarden" in letters:
            return True
        texts = [folded, *(_fold(uri).replace("\\", "") for uri in uris)]
        # Browsers read a numeric host such as 3232235786 as an IPv4 address.
        texts += [
            address for uri in uris
            if (host := _simple_host(_fold(uri))) is not None and (address := _whatwg_ipv4(host)) is not None
        ]
        return any(self._vault_host.search(text) for text in texts)

    def _cache(self) -> Mapping[str, object]:
        if self._db is None:
            db = _load_state(self.db_path)
            if not isinstance(db, Mapping) or not isinstance(db.get("entries"), list):
                raise _unreadable_state()
            self._db = db
        return self._db

    def reprompts(self, item_id: str) -> bool:
        # The flag is stored unencrypted in rbw's cache. Reading such an item opens pinentry.
        for entry in self._cache()["entries"]:
            if isinstance(entry, Mapping) and str(entry.get("id", "")).lower() == item_id:
                flag = entry.get("master_password_reprompt")
                if type(flag) is not int:
                    raise _unreadable_state()
                return flag != 0
        raise VaultError("not_found", "No item with that id. Run `vw.py list` to find one.")

    def is_master_password(self, value: str) -> bool:
        """Derive rbw's key from ``value`` and test it against the account key's MAC, as unlocking does."""
        return self._master_check()[0](value)

    def holds_master_password(self, values: Iterable[str]) -> bool:
        """Whether any value, or a line, labelled value or run of words in one, is the master password."""
        candidates = set().union(*(_password_candidates(value) for value in values))
        if len(candidates) > _MAX_CANDIDATES:
            raise VaultError(
                "too_long_to_check",
                "This item has too much text to check against the master password. Move long notes to "
                "another item to let agents read it.",
            )
        check, workers = self._master_check()
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            # Any order will do: the answer is whether one matches. An error in a check propagates.
            for future in as_completed([pool.submit(check, candidate) for candidate in candidates]):
                if future.result():
                    return True
            return False
        finally:
            pool.shutdown(cancel_futures=True)

    def _master_check(self) -> tuple[Callable[[str], bool], int]:
        """A test for the master password, and how many may run at once."""
        db = self._cache()
        kdf, iterations, protected = db.get("kdf"), db.get("iterations"), db.get("protected_key")
        if type(iterations) is not int or iterations < 1 or not isinstance(protected, str):
            raise _unreadable_state()
        kind, _, body = protected.partition(".")
        pieces = body.split("|")
        if kind != "2" or len(pieces) != 3:
            raise VaultError("cannot_verify", "Can't check values against the master password for this account.")
        try:
            iv, ciphertext, mac = (base64.b64decode(piece, validate=True) for piece in pieces)
        except binascii.Error:
            raise _unreadable_state() from None
        # AES-256-CBC with HMAC-SHA256: a key that can't be one would turn the check off.
        if len(iv) != 16 or len(mac) != 32 or not ciphertext or len(ciphertext) % 16:
            raise _unreadable_state()

        salt = self.email.strip().lower().encode("utf-8")
        if str(kdf) == "0":
            def derive(secret: bytes) -> bytes:
                return hashlib.pbkdf2_hmac("sha256", secret, salt, iterations, 32)
            # hashlib releases the GIL while it derives.
            workers = os.cpu_count() or 1
        elif str(kdf) == "1":
            memory, parallelism = db.get("memory"), db.get("parallelism")
            if type(memory) is not int or type(parallelism) is not int or memory < 1 or parallelism < 1:
                raise _unreadable_state()
            try:
                from argon2.low_level import Type, hash_secret_raw
            except ImportError:
                raise VaultError(
                    "cannot_verify",
                    "This account uses Argon2id. Install python-argon2-cffi so values can be checked "
                    "against the master password.",
                ) from None
            def derive(secret: bytes) -> bytes:
                return hash_secret_raw(
                    secret, hashlib.sha256(salt).digest(), time_cost=iterations, memory_cost=memory * 1024,
                    parallelism=parallelism, hash_len=32, type=Type.ID, version=19,
                )
            # Each derivation holds ``memory`` MiB; keep the total near 1 GiB.
            workers = max(1, min(os.cpu_count() or 1, 1024 // memory))
        else:
            raise VaultError("cannot_verify", "Can't check values against the master password for this account.")

        def check(value: str) -> bool:
            # HKDF-Expand(key, "mac", 32) is a single HMAC block.
            mac_key = hmac.new(derive(value.encode("utf-8")), b"mac\x01", hashlib.sha256).digest()
            return hmac.compare_digest(hmac.new(mac_key, iv + ciphertext, hashlib.sha256).digest(), mac)

        return check, workers


def _listed_items(*, scrub_env: Iterable[str] = ()) -> list[dict[str, object]]:
    _require_unlocked(scrub_env=scrub_env)
    raw = _read_rbw_json(["list", "--raw"], scrub_env=scrub_env)
    if not isinstance(raw, list):
        raise _unreadable_output()
    items = []
    for entry in raw:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str):
            raise _unreadable_output()
        uris = entry.get("uris")
        uris = [] if uris is None else uris
        if not isinstance(uris, list) or not all(isinstance(uri, str) for uri in uris):
            raise _unreadable_output()
        items.append({
            "id": entry["id"].lower(),
            "name": entry.get("name"),
            "user": entry.get("user"),
            "folder": entry.get("folder"),
            "type": entry.get("type"),
            "uris": uris,
        })
    return items


def _host_related(host: str, other: str) -> bool:
    return host == other or host.endswith("." + other) or other.endswith("." + host)


def list_items(
    *, search: str | None = None, url: str | None = None, environ: Mapping[str, str] = os.environ,
) -> dict[str, object]:
    """List items agents may read, without secrets or usernames."""
    vault = _Vault(environ)
    items = _listed_items()
    visible = [
        {
            "id": item["id"],
            "name": item["name"],
            "folder": item["folder"],
            "type": item["type"],
            "uris": [shown for uri in item["uris"] if (shown := _display_uri(uri)) is not None],
        }
        for item in items if not vault.excluded(item["name"], item["uris"])
    ]
    excluded = len(items) - len(visible)
    if search:
        needle = search.casefold()
        visible = [
            item for item in visible
            if any(needle in value.casefold() for value in (
                *(item[key] for key in ("name", "folder") if isinstance(item[key], str)),
                *item["uris"],
            ))
        ]
    if url is not None:
        wanted = _simple_host(url)
        if wanted is None:
            raise VaultError("invalid_arguments", "Invalid arguments.")
        visible = [
            item for item in visible
            if any((host := _simple_host(uri)) and _host_related(host, wanted) for uri in item["uris"])
        ]
    return {"ok": True, "items": visible, "excluded": excluded}


def totp_code(spec: str, now: float) -> tuple[str, int]:
    """Return the current RFC 6238 code and the seconds it stays valid."""
    text = spec.strip()
    digits, period, algorithm, steam = 6, 30, "sha1", False
    try:
        if text.lower().startswith("otpauth://"):
            parts = urlsplit(text)
            if parts.netloc.lower() != "totp":
                raise ValueError
            query = parse_qs(parts.query)
            secret = query.get("secret", [""])[0]
            algorithm = query.get("algorithm", ["SHA1"])[0].lower()
            digits = int(query.get("digits", ["6"])[0])
            period = int(query.get("period", ["30"])[0])
        elif text.lower().startswith("steam://"):
            secret, digits, steam = text[len("steam://"):], 5, True
        else:
            secret = text
        if algorithm not in _TOTP_ALGORITHMS or not 5 <= digits <= 10 or not 1 <= period <= 300:
            raise ValueError
        secret = re.sub(r"[\s-]", "", secret).upper().rstrip("=")
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
        if not key:
            raise ValueError
    except (ValueError, binascii.Error):
        raise VaultError("unsupported_totp", "This item's authenticator key isn't a supported TOTP key.") from None

    counter = int(now) // period
    mac = hmac.new(key, counter.to_bytes(8, "big"), algorithm).digest()
    offset = mac[-1] & 0x0F
    value = int.from_bytes(mac[offset:offset + 4], "big") & 0x7FFFFFFF
    if steam:
        code = ""
        for _ in range(digits):
            value, index = divmod(value, len(_STEAM_ALPHABET))
            code += _STEAM_ALPHABET[index]
    else:
        code = str(value % 10**digits).zfill(digits)
    return code, period - int(now) % period


def _field_value(entry: Mapping[str, object], field: str, now: float) -> dict[str, object]:
    data = entry.get("data") if isinstance(entry.get("data"), Mapping) else {}
    if field == "totp":
        spec = data.get("totp")
        if not isinstance(spec, str) or not spec.strip():
            raise VaultError("field_empty", "That field is empty on this item.")
        code, expires_in = totp_code(spec, now)
        return {"value": code, "expires_in": expires_in}
    if field == "notes":
        value = entry.get("notes")
    elif field in data and field != "uris":
        value = data[field]
    else:
        custom = [
            item.get("value") for item in entry.get("fields") or ()
            if isinstance(item, Mapping) and item.get("name") == field
        ]
        if len(custom) != 1:
            raise VaultError("no_such_field", "This item has no such field.")
        value = custom[0]
    if not isinstance(value, str) or not value:
        raise VaultError("field_empty", "That field is empty on this item.")
    return {"value": value}


def _read_entry_with_meta(
    item_id: str, vault: _Vault, *, scrub_env: Iterable[str] = (),
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """Read one whole item and its listing metadata by exact lowercase id, refusing Vaultwarden's own login."""
    listed = next((item for item in _listed_items(scrub_env=scrub_env) if item["id"] == item_id), None)
    if listed is None:
        raise VaultError("not_found", "No item with that id. Run `vw.py list` to find one.")
    if vault.excluded(listed["name"], listed["uris"]):
        raise VaultError("excluded", "Agents can't read Vaultwarden's own login.")
    if vault.reprompts(item_id):
        raise VaultError(
            "reprompt_required",
            "This item asks for the master password again. Turn that off on the item to let agents read it.",
        )
    # The listing above keeps rbw from decrypting an excluded item's secrets at all. Check the lock
    # again right before the read to keep the window for a lock, and so a prompt, small.
    _require_unlocked(scrub_env=scrub_env)
    entry = _read_rbw_json(["get", "--raw", item_id], scrub_env=scrub_env)
    if not isinstance(entry, Mapping) or str(entry.get("id", "")).lower() != item_id:
        raise VaultError("rbw_failed", "rbw returned a different item.")
    data = {} if entry.get("data") is None else entry.get("data")  # Secure notes have no data.
    uris = data.get("uris") if isinstance(data, Mapping) else None
    uris = [] if uris is None else uris
    fields = entry.get("fields")
    if (
        not isinstance(data, Mapping)
        or not isinstance(uris, list)
        or not all(isinstance(uri, Mapping) and isinstance(uri.get("uri"), str) for uri in uris)
        or not isinstance(fields, list)
        or not all(isinstance(item, Mapping) for item in fields)
    ):
        raise _unreadable_output()
    if vault.excluded(entry.get("name"), [uri["uri"] for uri in uris]):
        raise VaultError("excluded", "Agents can't read Vaultwarden's own login.")
    # Labels can be anything, so the definitive test is the secrets themselves: refuse the whole
    # item when any value in it unlocks the vault, whichever field was asked for.
    if vault.holds_master_password(_leaf_strings(entry)):
        raise VaultError("excluded", "Agents can't read Vaultwarden's own login.")
    return entry, listed


def _read_entry(item_id: str, vault: _Vault) -> Mapping[str, object]:
    """Read one whole item by its exact lowercase id, refusing Vaultwarden's own login however it is saved."""
    return _read_entry_with_meta(item_id, vault)[0]


def _item_id(item_id: str) -> str:
    item_id = item_id.lower()
    if not _UUID.fullmatch(item_id):
        raise VaultError("invalid_arguments", "Invalid arguments.")
    return item_id


def get_item(
    item_id: str, field: str = "password", *, environ: Mapping[str, str] = os.environ, now: float | None = None,
) -> dict[str, object]:
    """Read one field of one item, identified by its exact id."""
    item_id = _item_id(item_id)
    if not _FIELD_NAME.fullmatch(field):
        raise VaultError("invalid_arguments", "Invalid arguments.")
    entry = _read_entry(item_id, _Vault(environ))
    value = _field_value(entry, field, time.time() if now is None else now)
    return {"ok": True, "id": item_id, "name": entry.get("name"), "field": field, **value}


def _credential_request(text: str) -> dict[str, str]:
    """Parse git's credential request: ``key=value`` lines up to a blank line, the last value winning."""
    end = text.find("\n\n")
    if end < 0 and len(text) > _MAX_CREDENTIAL_REQUEST:
        raise VaultError("invalid_request", "Git sent a malformed credential request.")
    request: dict[str, str] = {}
    for line in text[:end if end >= 0 else len(text)].split("\n"):
        if not line:
            break
        key, separator, value = line.partition("=")
        if not separator or not key or _CONTROL.search(line):
            raise VaultError("invalid_request", "Git sent a malformed credential request.")
        request[key] = value
    return request


def git_credential(
    item_id: str, action: str, request_text: str, *, environ: Mapping[str, str] = os.environ,
) -> str:
    """Answer one git credential helper request with an item's username and password.

    Only ``get`` is answered, and only for an HTTPS host the item is saved for: the vault stays
    the one copy, so ``store`` and ``erase`` do nothing. The answer is git's ``key=value`` text,
    empty when the request is for another site or user, so git goes on to its next helper.
    """
    item_id = _item_id(item_id)
    if action not in _CREDENTIAL_ACTIONS:
        raise VaultError("invalid_arguments", "Invalid arguments.")
    if action != "get":
        return ""
    request = _credential_request(request_text)
    host = request.get("host", "")
    if request.get("protocol") != "https" or not _CREDENTIAL_HOST.fullmatch(host):
        return ""
    # Git sends the path decoded: encode it again so a "?" or "#" in it can't end the path early
    # and hide dot segments from the saved-prefix check.
    path = quote(request.get("path", ""), safe="/")
    url = f"https://{host}/{path}" if path else f"https://{host}"
    entry = _read_entry(item_id, _Vault(environ))
    data = entry.get("data") if isinstance(entry.get("data"), Mapping) else {}
    if not saved_uri_allows(url, data.get("uris") or ()):
        return ""
    username = data.get("username") if isinstance(data.get("username"), str) else ""
    if request.get("username", username) != username:
        return ""
    password = _field_value(entry, "password", time.time())["value"]
    if _CONTROL.search(username) or _CONTROL.search(password):
        raise VaultError("unsendable", "Git's credential format can't carry this item's values.")
    # A token-only item has no user name: git then takes it from the remote URL or asks for it.
    return (f"username={username}\n" if username else "") + f"password={password}\n"


def exec_with_secrets(
    item_id: str, mappings: list[str], command: list[str], *, environ: Mapping[str, str] = os.environ,
    now: float | None = None,
) -> NoReturn:
    """Replace this process with ``command``, with fields of one item in its environment.

    Each mapping is ``NAME=FIELD``, with fields named as for ``get``. The values reach only the
    command's environment, never this script's output.
    """
    item_id = _item_id(item_id)
    pairs = [mapping.partition("=") for mapping in mappings]
    if (
        not command or not pairs
        or not all(sep and _ENV_NAME.fullmatch(name) and _FIELD_NAME.fullmatch(field) for name, sep, field in pairs)
        or len({name for name, _, _ in pairs}) != len(pairs)
    ):
        raise VaultError("invalid_arguments", "Invalid arguments.")
    entry = _read_entry(item_id, _Vault(environ))
    stamp = time.time() if now is None else now
    child_environ = dict(environ)
    for name, _, field in pairs:
        value = _field_value(entry, field, stamp)["value"]
        if "\0" in value:
            raise VaultError("unsendable", "An environment variable can't carry this field's value.")
        child_environ[name] = value
    try:
        os.execvpe(command[0], command, child_environ)
    except FileNotFoundError:
        raise VaultError("command_not_found", "The command was not found.") from None
    except OSError:
        raise VaultError("exec_failed", "The command could not be started.") from None


def fill_login(
    item_id: str, page_url: str, selectors: tuple[str, str, str, str] | list[str], *,
    evaluate: Callable[[str, dict[str, object]], object], environ: Mapping[str, str] = os.environ,
) -> dict[str, object]:
    """Fill and submit a page's login form with one item's username and password.

    ``page_url`` is the browser's current top-level address; the item must be saved for it, as for
    ``git-credential``. ``evaluate(source, arguments)`` runs ``FILL_LOGIN_FORM`` in that page, in a
    realm its scripts can't reach, and returns its result. The values go only to ``evaluate``. A
    ``VaultError`` it raises, such as a timeout, passes through with its own reason; any other
    exception counts as a page that didn't match.
    """
    item_id = _item_id(item_id)
    if (
        not isinstance(selectors, (tuple, list)) or len(selectors) != 4
        or not all(isinstance(selector, str) and 0 < len(selector) <= _MAX_SELECTOR for selector in selectors)
    ):
        raise VaultError("invalid_arguments", "Invalid arguments.")
    requested = _https_url(page_url)
    not_saved = VaultError("not_saved_for_site", "This item isn't saved for the page's address.")
    if requested is None:
        raise not_saved
    entry = _read_entry(item_id, _Vault(environ))
    data = entry.get("data") if isinstance(entry.get("data"), Mapping) else {}
    if not saved_uri_allows(page_url, data.get("uris") or ()):
        raise not_saved
    stamp = time.time()
    username = _field_value(entry, "username", stamp)["value"]
    password = _field_value(entry, "password", stamp)["value"]
    arguments = {"origin": requested[0], "url": page_url, "selectors": list(selectors),
                 "username": username, "password": password}
    try:
        filled = evaluate(FILL_LOGIN_FORM, arguments) is True
    except VaultError:
        raise
    except Exception:
        filled = False
    if not filled:
        raise VaultError(
            "form_mismatch", "The page's login form didn't match the selectors, or the page changed while filling.",
        )
    return {"ok": True, "id": item_id, "filled": True}


def _validate_text_arg(value: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value) or _CONTROL.search(value):
        raise VaultError("invalid_arguments", "Invalid arguments.")
    return value


def _validate_password_value(password: str) -> str:
    if not isinstance(password, str) or "\0" in password or "\n" in password or "\r" in password:
        raise VaultError("invalid_arguments", "Passwords must be single-line strings without null bytes.")
    return password


def _validate_notes_for_rbw(notes: str) -> str:
    if not isinstance(notes, str) or "\0" in notes:
        raise VaultError("invalid_arguments", "Notes must be valid text without null bytes.")
    # rbw's parse_editor silently drops any note line starting with '#'. Refuse rather than lose data.
    if any(line.startswith("#") for line in notes.splitlines()):
        raise VaultError(
            "unsupported_notes",
            "rbw drops note lines starting with '#'. Prefix or remove leading '#' lines before writing.",
        )
    return notes


def _format_rbw_login_input(password: str | None, notes: str | None) -> str:
    pw = _validate_password_value("" if password is None else password)
    if notes is not None and notes != "":
        clean_notes = _validate_notes_for_rbw(notes)
        return f"{pw}\n\n{clean_notes}\n"
    return f"{pw}\n"


def _format_rbw_note_input(notes: str | None) -> str:
    if notes is not None and notes != "":
        clean_notes = _validate_notes_for_rbw(notes)
        return f"{clean_notes}\n"
    return "\n"


def _entry_kind(entry: Mapping[str, object], listed_type: object) -> str:
    if isinstance(listed_type, str):
        lowered = listed_type.casefold()
        if lowered == "login":
            return "login"
        if lowered in ("note", "securenote", "secure note"):
            return "note"
        return "other"
    raw_data = entry.get("data")
    if raw_data is None:
        return "note"
    if isinstance(raw_data, Mapping):
        keys = set(raw_data)
        if keys & _LOGIN_DATA_KEYS and not (keys & _NON_EDITABLE_DATA_KEYS):
            return "login"
    return "other"


def _totp_check_values(totp: str | None) -> list[str]:
    if not totp:
        return []
    values = [totp]
    if totp.lower().startswith("otpauth://"):
        parts = urlsplit(totp)
        for segment in parts.path.split("/"):
            decoded = unquote(segment)
            if decoded:
                values.append(decoded)
        for vals in parse_qs(parts.query).values():
            values.extend(v for v in vals if v)
    return values


def _validate_totp_for_write(totp: str) -> str:
    if not isinstance(totp, str) or "\0" in totp or "\n" in totp or "\r" in totp:
        raise VaultError("invalid_arguments", "TOTP secret must be a single-line string without null bytes.")
    trimmed = totp.strip()
    if not trimmed:
        raise VaultError("invalid_arguments", "TOTP secret cannot be empty.")
    totp_code(trimmed, 0)
    return trimmed


def add_item(
    name: str,
    *,
    username: str | None = None,
    password: str | None = None,
    notes: str | None = None,
    totp: str | None = None,
    uris: Iterable[str] = (),
    folder: str | None = None,
    environ: Mapping[str, str] = os.environ,
    scrub_env: Iterable[str] = (),
) -> dict[str, object]:
    """Add a new login item via ``rbw add``, refusing Vaultwarden's own login or master password."""
    _validate_text_arg(name)
    if username is not None:
        _validate_text_arg(username)
    if folder is not None:
        _validate_text_arg(folder)
    uri_list = [_validate_text_arg(uri) for uri in uris]
    payload = _format_rbw_login_input(password, notes)
    clean_totp = _validate_totp_for_write(totp) if totp is not None else None

    vault = _Vault(environ)
    if vault.excluded(name, uri_list):
        raise VaultError("excluded", "Agents can't write Vaultwarden's own login.")
    to_check = [
        v for v in (name, username, folder, *uri_list, password, notes, *_totp_check_values(clean_totp))
        if isinstance(v, str) and v
    ]
    if to_check and vault.holds_master_password(to_check):
        raise VaultError("excluded", "Agents can't store the master password.")

    scrub_tuple = tuple(scrub_env)
    before_ids = {item["id"] for item in _listed_items(scrub_env=scrub_tuple)}
    cmd = ["add"]
    for uri in uri_list:
        cmd.append(f"--uri={uri}")
    if folder is not None:
        cmd.append(f"--folder={folder}")
    cmd.extend(["--", name])
    if username is not None:
        cmd.append(username)

    _require_unlocked(scrub_env=scrub_tuple)
    result = _run_rbw(cmd, timeout=READ_TIMEOUT_SECONDS, stdin_text=payload, scrub_env=scrub_tuple)
    if result.returncode != 0:
        raise _rbw_write_error("add", result)

    new_id: str | None = None
    try:
        after = _listed_items(scrub_env=scrub_tuple)
    except VaultError:
        after = []
    added = [
        item for item in after
        if item["id"] not in before_ids and item["name"] == name
        and (username is None or item["user"] == username)
        and (folder is None or item["folder"] == folder)
    ]
    if len(added) == 1:
        new_id = str(added[0]["id"])
    if clean_totp:
        if new_id is None:
            raise VaultError("rbw_failed", "Item was added, but its id could not be resolved to set TOTP.")
        _require_unlocked(scrub_env=scrub_tuple)
        totp_res = _run_rbw(
            ["edit", "--totp", "--", new_id],
            timeout=READ_TIMEOUT_SECONDS,
            stdin_text=f"{clean_totp}\n",
            scrub_env=scrub_tuple,
        )
        if totp_res.returncode != 0:
            raise _rbw_write_error("edit", totp_res)
    shown_uris = [shown for uri in uri_list if (shown := _display_uri(uri)) is not None]
    return {
        "ok": True,
        "id": new_id,
        "name": name,
        "username": username,
        "folder": folder,
        "uris": shown_uris,
    }


def edit_item(
    item_id: str,
    *,
    password: str | None = None,
    notes: str | None = None,
    append_notes: str | None = None,
    totp: str | None = None,
    environ: Mapping[str, str] = os.environ,
    scrub_env: Iterable[str] = (),
) -> dict[str, object]:
    """Edit an existing login or secure note's password, notes, and/or TOTP by exact UUID."""
    item_id = _item_id(item_id)
    if notes is not None and append_notes is not None:
        raise VaultError("invalid_arguments", "Cannot combine notes and append_notes.")
    if password is not None and (not isinstance(password, str) or not password.strip()):
        raise VaultError("invalid_arguments", "Field value cannot be empty.")
    if notes is not None and (not isinstance(notes, str) or not notes.strip()):
        raise VaultError("invalid_arguments", "Field value cannot be empty.")
    if append_notes is not None and (not isinstance(append_notes, str) or not append_notes.strip()):
        raise VaultError("invalid_arguments", "append_notes must be non-empty.")
    if password is None and notes is None and append_notes is None and totp is None:
        raise VaultError("invalid_arguments", "Specify at least one field to update.")
    clean_totp = _validate_totp_for_write(totp) if totp is not None else None

    scrub_tuple = tuple(scrub_env)
    vault = _Vault(environ)
    entry, listed = _read_entry_with_meta(item_id, vault, scrub_env=scrub_tuple)
    kind = _entry_kind(entry, listed.get("type"))
    if kind == "other":
        raise VaultError("unsupported_type", "rbw can only edit login and secure note items.")
    if kind == "note" and (password is not None or totp is not None):
        raise VaultError("unsupported_field", "Secure notes only support editing notes.")

    mutates_pw_or_notes = password is not None or notes is not None or append_notes is not None
    payload: str | None = None
    final_notes: str | None = None
    if mutates_pw_or_notes:
        raw_notes = entry.get("notes")
        if raw_notes is not None and not isinstance(raw_notes, str):
            raise _unreadable_output()
        existing_notes = raw_notes
        if notes is not None:
            final_notes = notes
        elif append_notes is not None:
            trimmed_existing = existing_notes.rstrip("\r\n") if existing_notes else ""
            trimmed_append = append_notes.lstrip("\r\n")
            if trimmed_existing.strip():
                final_notes = f"{trimmed_existing}\n\n{trimmed_append}"
            else:
                final_notes = trimmed_append
        else:
            final_notes = existing_notes

        if kind == "login":
            raw_data = entry.get("data")
            if not isinstance(raw_data, Mapping):
                raise _unreadable_output()
            raw_pw = raw_data.get("password")
            if raw_pw is not None and not isinstance(raw_pw, str):
                raise _unreadable_output()
            existing_pw = "" if raw_pw is None else raw_pw
            final_pw = existing_pw if password is None else password
            payload = _format_rbw_login_input(final_pw, final_notes)
        else:
            payload = _format_rbw_note_input(final_notes)

    to_check: list[str] = []
    if password:
        to_check.append(password)
    if clean_totp:
        to_check.extend(_totp_check_values(clean_totp))
    if notes is not None or append_notes is not None:
        for candidate in (notes, append_notes, final_notes):
            if candidate:
                to_check.append(candidate)
    if to_check and vault.holds_master_password(to_check):
        raise VaultError("excluded", "Agents can't store the master password.")

    if payload is not None:
        _require_unlocked(scrub_env=scrub_tuple)
        result = _run_rbw(["edit", "--", item_id], timeout=READ_TIMEOUT_SECONDS, stdin_text=payload, scrub_env=scrub_tuple)
        if result.returncode != 0:
            raise _rbw_write_error("edit", result)

    if clean_totp is not None:
        _require_unlocked(scrub_env=scrub_tuple)
        totp_res = _run_rbw(
            ["edit", "--totp", "--", item_id],
            timeout=READ_TIMEOUT_SECONDS,
            stdin_text=f"{clean_totp}\n",
            scrub_env=scrub_tuple,
        )
        if totp_res.returncode != 0:
            raise _rbw_write_error("edit", totp_res)

    updated: list[str] = []
    if password is not None:
        updated.append("password")
    if notes is not None or append_notes is not None:
        updated.append("notes")
    if clean_totp is not None:
        updated.append("totp")
    return {"ok": True, "id": item_id, "name": entry.get("name"), "updated": updated}


def _read_file_secret(path: str, *, strip_trailing_newline: bool) -> str:
    if not isinstance(path, str) or not path or "\0" in path:
        raise VaultError("invalid_arguments", "Invalid secret input file path.")
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise VaultError("invalid_arguments", "Secret input path must be a regular file.")
        with os.fdopen(fd, "rb") as handle:
            fd = None
            raw = handle.read(_MAX_WRITE_PAYLOAD + 1)
    except VaultError:
        if fd is not None:
            os.close(fd)
        raise
    except (OSError, ValueError):
        if fd is not None:
            os.close(fd)
        raise VaultError("unreadable_file", "Could not read the secret input file.") from None
    if len(raw) > _MAX_WRITE_PAYLOAD:
        raise VaultError("invalid_arguments", "Input file exceeds the maximum allowed size.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise VaultError("unreadable_file", "Could not read the secret input file.") from None
    if strip_trailing_newline:
        if text.endswith("\r\n"):
            text = text[:-2]
        elif text.endswith("\n"):
            text = text[:-1]
    return text


def _read_env_secret(name: str, environ: Mapping[str, str]) -> str:
    if not _ENV_NAME.fullmatch(name) or name not in environ:
        raise VaultError("invalid_arguments", "Missing or invalid secret environment variable.")
    return environ[name]


def _read_stdin_json(allowed_keys: frozenset[str]) -> dict[str, str | None]:
    if sys.stdin.isatty():
        raise VaultError("invalid_arguments", "Expected piped JSON on stdin.")
    raw_bytes = sys.stdin.buffer.read(_MAX_WRITE_PAYLOAD + 1)
    if len(raw_bytes) > _MAX_WRITE_PAYLOAD:
        raise VaultError("invalid_arguments", "Stdin JSON payload exceeds the maximum allowed size.")
    try:
        raw = raw_bytes.decode("utf-8")
        parsed = json.loads(raw, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise VaultError("invalid_arguments", "Invalid JSON on stdin.") from None
    if not isinstance(parsed, dict) or not set(parsed).issubset(allowed_keys):
        raise VaultError("invalid_arguments", "Invalid fields in stdin JSON payload.")
    out: dict[str, str | None] = {}
    for key, value in parsed.items():
        if value is not None and not isinstance(value, str):
            raise VaultError("invalid_arguments", "JSON field values must be strings or null.")
        out[key] = value
    return out


def _resolve_write_secrets(
    args: argparse.Namespace, *, allow_append: bool, environ: Mapping[str, str],
) -> tuple[str | None, str | None, str | None, str | None, list[str]]:
    pw_file, pw_env = args.password_file, args.password_env
    notes_file, notes_env = args.notes_file, args.notes_env
    totp_file, totp_env = args.totp_file, args.totp_env
    append_file = args.append_notes_file if allow_append else None
    append_env = args.append_notes_env if allow_append else None
    has_flag_secret = any(
        v is not None for v in (pw_file, pw_env, notes_file, notes_env, totp_file, totp_env, append_file, append_env)
    )
    if args.stdin_json:
        if has_flag_secret:
            raise VaultError("invalid_arguments", "Cannot combine --stdin-json with file or env secret flags.")
        data = _read_stdin_json(_EDIT_JSON_KEYS if allow_append else _ADD_JSON_KEYS)
        return (
            data.get("password"),
            data.get("notes"),
            data.get("append_notes") if allow_append else None,
            data.get("totp"),
            [],
        )
    if pw_file is not None and pw_env is not None:
        raise VaultError("invalid_arguments", "Specify at most one password source.")
    if notes_file is not None and notes_env is not None:
        raise VaultError("invalid_arguments", "Specify at most one notes source.")
    if totp_file is not None and totp_env is not None:
        raise VaultError("invalid_arguments", "Specify at most one TOTP source.")
    if append_file is not None and append_env is not None:
        raise VaultError("invalid_arguments", "Specify at most one append-notes source.")
    if (notes_file is not None or notes_env is not None) and (append_file is not None or append_env is not None):
        raise VaultError("invalid_arguments", "Cannot combine notes and append-notes flags.")
    scrub_env = [name for name in (pw_env, notes_env, totp_env, append_env) if name is not None]
    password = (
        _read_file_secret(pw_file, strip_trailing_newline=True) if pw_file is not None
        else _read_env_secret(pw_env, environ) if pw_env is not None
        else None
    )
    notes = (
        _read_file_secret(notes_file, strip_trailing_newline=False) if notes_file is not None
        else _read_env_secret(notes_env, environ) if notes_env is not None
        else None
    )
    append_notes = (
        _read_file_secret(append_file, strip_trailing_newline=False) if append_file is not None
        else _read_env_secret(append_env, environ) if append_env is not None
        else None
    )
    totp = (
        _read_file_secret(totp_file, strip_trailing_newline=True) if totp_file is not None
        else _read_env_secret(totp_env, environ) if totp_env is not None
        else None
    )
    return password, notes, append_notes, totp, scrub_env


def _build_parser() -> _SilentArgumentParser:
    parser = _SilentArgumentParser(prog="vw.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=_SilentArgumentParser)
    subparsers.add_parser("status", help="Check whether rbw is installed and unlocked.")
    listing = subparsers.add_parser("list", help="List readable items without secrets or usernames.")
    listing.add_argument("--search", help="Keep items whose name, folder or URI contains this text.")
    listing.add_argument("--url", help="Keep items saved for this site or a parent or child domain of it.")
    getting = subparsers.add_parser("get", help="Print one field of one item.")
    getting.add_argument("id", help="The item's id from `list`.")
    getting.add_argument(
        "--field", default="password",
        help="password (default), username, totp (current code), notes, or another field's name.",
    )
    adding = subparsers.add_parser("add", help="Add a new login item without secrets on the command line.")
    adding.add_argument("name", help="Name for the new login item.")
    adding.add_argument("--username", help="Optional username for the login item.")
    adding.add_argument("--folder", help="Optional folder name (created if absent).")
    adding.add_argument("--uri", action="append", default=[], help="Optional URI (may be repeated).")
    adding.add_argument("--password-file", help="Read password from this UTF-8 file (trailing newline stripped).")
    adding.add_argument("--password-env", help="Read password from this environment variable.")
    adding.add_argument("--notes-file", help="Read notes from this UTF-8 file.")
    adding.add_argument("--notes-env", help="Read notes from this environment variable.")
    adding.add_argument("--totp-file", help="Read TOTP URI or base32 secret from this UTF-8 file.")
    adding.add_argument("--totp-env", help="Read TOTP URI or base32 secret from this environment variable.")
    adding.add_argument("--stdin-json", action="store_true", help="Read {\"password\", \"notes\", \"totp\"} JSON from stdin.")
    editing = subparsers.add_parser("edit", help="Edit an existing login or secure note by exact id.")
    editing.add_argument("id", help="The item's id from `list`.")
    editing.add_argument("--password-file", help="Read new password from this UTF-8 file (trailing newline stripped).")
    editing.add_argument("--password-env", help="Read new password from this environment variable.")
    editing.add_argument("--notes-file", help="Replace notes with this UTF-8 file.")
    editing.add_argument("--notes-env", help="Replace notes with this environment variable.")
    editing.add_argument("--append-notes-file", help="Append this UTF-8 file to existing notes.")
    editing.add_argument("--append-notes-env", help="Append this environment variable to existing notes.")
    editing.add_argument("--totp-file", help="Set TOTP URI or base32 secret from this UTF-8 file.")
    editing.add_argument("--totp-env", help="Set TOTP URI or base32 secret from this environment variable.")
    editing.add_argument(
        "--stdin-json", action="store_true",
        help="Read {\"password\", \"notes\", \"append_notes\", \"totp\"} JSON from stdin.",
    )
    # No -h on these: help text would land in git's input or skip the command with status 0.
    helper = subparsers.add_parser(
        "git-credential", add_help=False, help="Act as git's credential helper for one item: credential.helper = '!vw.py git-credential --item ID'.",
    )
    helper.add_argument("--item", required=True, help="The item's id from `list`.")
    helper.add_argument("action", help="get, store or erase, as git passes it.")
    running = subparsers.add_parser("exec", add_help=False, help="Run a command with fields of one item in its environment: exec ID --env NAME=FIELD... -- COMMAND...")
    running.add_argument("id", help="The item's id from `list`.")
    running.add_argument("--env", action="append", required=True, help="NAME=FIELD, with FIELD named as for get.")
    return parser


def _report_error(command: str | None, reason: str, message: str) -> int:
    report = json.dumps({"ok": False, "reason": reason, "error": message})
    if command in _PASSTHROUGH_COMMANDS:
        print(report, file=sys.stderr)
        # exec answers as env(1) does, so its own failures differ from the command's usual codes.
        return _EXEC_STATUS.get(reason, 125) if command == "exec" else 1
    print(report)
    return 1


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting a single JSON object to stdout and nothing to stderr on errors.

    ``exec`` and ``git-credential`` hand their output to another program, so they report their own
    errors as that JSON object on stderr instead.
    """
    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv and argv[0] in _PASSTHROUGH_COMMANDS else None
    child: list[str] = []
    if command == "exec":
        if "--" not in argv:
            return _report_error(command, "invalid_arguments", "Invalid arguments.")
        split = argv.index("--")
        argv, child = argv[:split], argv[split + 1:]
    try:
        args = _build_parser().parse_args(argv)
        if args.command == "list":
            payload = list_items(search=args.search, url=args.url)
        elif args.command == "get":
            payload = get_item(args.id, args.field)
        elif args.command == "add":
            password, notes, _, totp, scrub_env = _resolve_write_secrets(args, allow_append=False, environ=os.environ)
            payload = add_item(
                args.name, username=args.username, password=password, notes=notes, totp=totp,
                uris=args.uri, folder=args.folder, scrub_env=scrub_env,
            )
        elif args.command == "edit":
            password, notes, append_notes, totp, scrub_env = _resolve_write_secrets(
                args, allow_append=True, environ=os.environ,
            )
            payload = edit_item(
                args.id, password=password, notes=notes, append_notes=append_notes, totp=totp, scrub_env=scrub_env,
            )
        elif args.command == "git-credential":
            request = sys.stdin.read(_MAX_CREDENTIAL_REQUEST + 1)
            print(git_credential(args.item, args.action, request), end="")
            return 0
        elif args.command == "exec":
            exec_with_secrets(args.id, args.env, child)
        else:
            payload = status()
    except argparse.ArgumentError:
        return _report_error(command, "invalid_arguments", "Invalid arguments.")
    except VaultError as error:
        return _report_error(command, error.reason, error.message)
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        return _report_error(command, "invalid_arguments", "Invalid arguments.")
    except Exception:
        return _report_error(command, "internal_error", "Unexpected error.")
    print(json.dumps(payload, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
