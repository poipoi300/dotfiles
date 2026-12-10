#!/usr/bin/env python3
"""Non-secret Vaultwarden status and metadata lookup helper backed by rbw."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import NoReturn

DEFAULT_TIMEOUT_SECONDS = 15
# Mirrors rbw 1.15.0's protocol::ENVIRONMENT_VARIABLES plus RBW_TTY so rbw-agent receives no
# TTY, display, or DBus session handle if a read races with auto-lock and reaches pinentry.
_RBW_PROMPT_ENV_VARS = (
    "RBW_TTY",
    "TERM",
    "DISPLAY",
    "XAUTHORITY",
    "XMODIFIERS",
    "WAYLAND_DISPLAY",
    "XDG_SESSION_TYPE",
    "QT_QPA_PLATFORM",
    "GTK_IM_MODULE",
    "DBUS_SESSION_BUS_ADDRESS",
    "QT_IM_MODULE",
    "PINENTRY_USER_DATA",
    "PINENTRY_GEOM_HINT",
)


def _non_interactive_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _RBW_PROMPT_ENV_VARS}
    # Pin an invalid absolute socket path so a direct Wayland pinentry cannot default to wayland-0.
    env["WAYLAND_DISPLAY"] = "/dev/null"
    return env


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


def _run_rbw(args: list[str], *, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["rbw", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_non_interactive_env(),
            start_new_session=True,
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
    """Report whether ``rbw`` is installed and currently unlocked."""
    if shutil.which("rbw") is None:
        return {"ok": True, "installed": False, "unlocked": False}
    result = _run_rbw(["unlocked"])
    return {"ok": True, "installed": True, "unlocked": result.returncode == 0}


def find(query: str, *, folder: str | None = None, include_user: bool = False) -> dict[str, object]:
    """Search non-secret ``rbw list`` metadata rows without printing credentials.

    Note: ``rbw`` 1.15.0 formats ``list`` as newline-delimited TSV with literal tabs. Placing
    ``name`` last preserves tabs inside entry names via ``maxsplit``, while rows truncated by
    embedded newlines are dropped and counted under ``skipped_malformed``.
    """
    if shutil.which("rbw") is None:
        raise VaultError("not_installed", "rbw is not installed.")
    if _run_rbw(["unlocked"]).returncode != 0:
        raise VaultError("vault_locked", "Vault is locked; run `rbw unlock` in your own terminal.")
    fields = ("id", "type", "folder", "user", "name") if include_user else ("id", "type", "folder", "name")
    # rbw 1.15.0 exposes no non-unlocking list CLI flag; unlocked checks lock state without
    # starting rbw-agent, and _non_interactive_env() + start_new_session strip forwarded TTY,
    # display, and DBus variables so pinentry fails fast if auto-lock races right before list.
    result = _run_rbw(["list", "--fields", ",".join(fields)])
    if result.returncode != 0:
        raise VaultError("vault_error", "rbw list failed (the vault may have locked).")

    needle = query.casefold()
    items: list[dict[str, str]] = []
    skipped_malformed = 0
    expected_splits = len(fields) - 1
    for line in result.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t", expected_splits)
        if len(parts) != len(fields):
            skipped_malformed += 1
            continue
        row = dict(zip(fields, parts, strict=True))
        if folder is not None and row["folder"] != folder:
            continue
        searchable = (row["id"], row["name"], row["user"]) if include_user else (row["id"], row["name"])
        if any(needle in value.casefold() for value in searchable):
            items.append(row)
    return {"ok": True, "items": items, "skipped_malformed": skipped_malformed}


def _build_parser() -> _SilentArgumentParser:
    parser = _SilentArgumentParser(prog="vw.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=_SilentArgumentParser)
    subparsers.add_parser("status", help="Check whether rbw is installed and unlocked.")
    find_parser = subparsers.add_parser("find", help="Search non-secret vault item metadata.")
    find_parser.add_argument("query", help="Case-insensitive substring matched against id and name.")
    find_parser.add_argument("--folder", default=None, help="Filter to an exact folder name.")
    find_parser.add_argument("--include-user", action="store_true", help="Include the username field in results.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting a single JSON object to stdout and nothing to stderr on errors."""
    try:
        args = _build_parser().parse_args(argv)
        if args.command == "status":
            payload: dict[str, object] = status()
        else:
            payload = find(args.query, folder=args.folder, include_user=args.include_user)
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
