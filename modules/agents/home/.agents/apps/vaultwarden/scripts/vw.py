#!/usr/bin/env python3
"""Non-secret Vaultwarden lock-status helper backed by ``rbw unlocked``."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from typing import NoReturn

DEFAULT_TIMEOUT_SECONDS = 15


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


def _run_rbw_unlocked(*, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    # Leave the process environment untouched: rbw-agent stores every request's forwarded
    # environment as last_environment for SSH prompts (doy/rbw 1.15.0 agent.rs).
    try:
        return subprocess.run(
            ["rbw", "unlocked"],
            stdin=subprocess.DEVNULL,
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
