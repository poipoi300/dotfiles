#!/usr/bin/env python3
"""Non-secret Vaultwarden lock-status helper backed by ``rbw unlocked``."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from ipaddress import IPv4Address
import json
import re
import shutil
import subprocess
from typing import NoReturn
from urllib.parse import SplitResult, unquote, urlsplit

DEFAULT_TIMEOUT_SECONDS = 15
_ORIGIN_MATCHES = (None, "0", "domain", "1", "host")
_DIAGNOSTIC_ENV = {
    "DEBUG", "DEBUGP", "PWDEBUG", "NODE_DEBUG", "NODE_DEBUG_NATIVE", "NODE_OPTIONS", "SSLKEYLOGFILE",
}
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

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
            submit.type !== "submit" ||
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


def _run_rbw_unlocked(*, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    # Leave stdin and the process environment untouched: rbw unlocked never reads stdin or prompts,
    # and rbw-agent stores ttyname(stdin) plus forwarded env as last_environment for SSH prompts.
    try:
        return subprocess.run(
            ["rbw", "unlocked"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise VaultError("not_installed", "rbw is not installed.") from None
    except subprocess.TimeoutExpired:
        raise VaultError("timeout", "rbw command timed out.") from None
    except OSError:
        raise VaultError("exec_failed", "Failed to execute rbw.") from None


def status() -> dict[str, bool]:
    """Report whether ``rbw`` is installed and currently unlocked without triggering auth."""
    if shutil.which("rbw") is None:
        return {"ok": True, "installed": False, "unlocked": False}
    result = _run_rbw_unlocked()
    return {"ok": True, "installed": True, "unlocked": result.returncode == 0}


def _build_parser() -> _SilentArgumentParser:
    parser = _SilentArgumentParser(prog="vw.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=_SilentArgumentParser)
    subparsers.add_parser("status", help="Check whether rbw is installed and unlocked.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting a single JSON object to stdout and nothing to stderr on errors."""
    try:
        _build_parser().parse_args(argv)
        payload = status()
    except argparse.ArgumentError:
        print(json.dumps({"ok": False, "reason": "invalid_arguments", "error": "Invalid arguments."}))
        return 1
    except VaultError as error:
        print(json.dumps({"ok": False, "reason": error.reason, "error": error.message}))
        return 1
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        print(json.dumps({"ok": False, "reason": "invalid_arguments", "error": "Invalid arguments."}))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "reason": "internal_error", "error": "Unexpected error."}))
        return 1
    print(json.dumps(payload, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
