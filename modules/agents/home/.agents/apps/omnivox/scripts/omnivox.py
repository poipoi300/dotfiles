#!/usr/bin/env python3
"""Read-only Omnivox account registry CLI backed by the shared app_router loader."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import stat
import sys
from typing import NoReturn

# abspath, not resolve(): preserve the deployed ~/.agents root across arcus per-file symlinks.
ROOT = Path(os.path.abspath(__file__)).parents[3]
sys.path.insert(0, str(ROOT / "hooks"))
import app_router


class _CliError(Exception):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class _SilentArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises _CliError without echoing raw arguments to stderr."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["allow_abbrev"] = False
        kwargs["exit_on_error"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise _CliError("invalid_arguments", "Invalid arguments.") from None


def classify_omnivox_page(
    *,
    same_origin: bool,
    authenticated_marker: bool = False,
    form_visible: bool = False,
    captcha_challenge: bool = False,
    mfa_challenge: bool = False,
    validation_text: str = "",
) -> str:
    """Classify fixture evidence, discarding validation text and returning a fixed status."""
    if not same_origin:
        return "unexpected_origin"
    if captcha_challenge:
        return "captcha_required"
    if mfa_challenge:
        return "mfa_required"
    if validation_text.strip():
        return "login_rejected"
    if authenticated_marker and not form_visible:
        return "authenticated"
    return "login_unconfirmed"


@contextmanager
def _private_fixture_state(root: Path, state: Path) -> Iterator[tuple[int, str]]:
    """Anchor a relative state filename beneath a caller-owned fixture root."""
    if state.is_absolute() or not state.name or ".." in state.parts:
        raise _CliError("invalid_state", "Invalid fixture state.") from None
    parents = state.parent.parts
    try:
        with app_router.open_private_dir(root, *parents, create=False, tighten_from=len(parents) + 1) as dir_fd:
            if stat.S_IMODE(os.fstat(dir_fd).st_mode) != 0o700:
                raise ValueError
            yield dir_fd, state.name
    except (OSError, ValueError, TypeError, RecursionError):
        raise _CliError("invalid_state", "Invalid fixture state.") from None


def _check_fixture_state_file(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
    ):
        raise ValueError


def _reject_json_constant(_: str) -> NoReturn:
    raise ValueError


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def read_fixture_state(root: Path, state: Path) -> dict | None:
    """Read a nonempty synthetic JSON object, or return None for an absent state."""
    with _private_fixture_state(root, state) as (dir_fd, name):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        try:
            _check_fixture_state_file(os.fstat(fd))
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                payload = json.load(stream, parse_constant=_reject_json_constant, parse_float=_finite_json_float)
        finally:
            os.close(fd)
        if not isinstance(payload, dict) or not payload:
            raise ValueError
        return payload


def write_fixture_state(root: Path, state: Path, payload: dict) -> None:
    """Atomically replace synthetic JSON in an existing private directory."""
    with _private_fixture_state(root, state) as (dir_fd, name):
        if not isinstance(payload, dict) or not payload:
            raise ValueError
        try:
            info = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        else:
            _check_fixture_state_file(info)
        app_router.write_private_dir_json(dir_fd, name, payload)


def accounts_payload(apps_root: Path | None = None) -> dict[str, object]:
    """Return merged non-secret Omnivox account entries, intentionally omitting ``vault_user``."""
    base = ROOT / "apps" if apps_root is None else apps_root
    records: list[dict[str, object]] = []
    for spec in app_router.list_accounts(base, "omnivox"):
        login_path = str(spec.settings.get("login_path", ""))
        login_url = f"{spec.url.rstrip('/')}{login_path}" if spec.url else None
        records.append({
            "id": spec.id,
            "label": spec.label,
            "url": spec.url,
            "login_url": login_url,
            "vault_item": spec.vault_item,
            "vault_folder": spec.vault_folder,
            "settings": dict(spec.settings),
            "preferences": list(spec.preferences),
            "procedures": list(spec.procedures),
        })
    return {"ok": True, "accounts": records}


def _build_parser() -> _SilentArgumentParser:
    parser = _SilentArgumentParser(prog="omnivox.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=_SilentArgumentParser)
    subparsers.add_parser("accounts", help="List configured Omnivox accounts merged with defaults.")
    return parser


def main(argv: list[str] | None = None, *, apps_root: Path | None = None) -> int:
    """CLI entrypoint writing a single JSON object to stdout and nothing to stderr on errors."""
    try:
        _build_parser().parse_args(argv)
        payload = accounts_payload(apps_root)
    except argparse.ArgumentError:
        print(json.dumps({"ok": False, "reason": "invalid_arguments", "error": "Invalid arguments."}))
        return 1
    except _CliError as error:
        print(json.dumps({"ok": False, "reason": error.reason, "error": error.message}))
        return 1
    except app_router.ManifestError:
        print(json.dumps({"ok": False, "reason": "invalid_manifest", "error": "Invalid Omnivox manifest."}))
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
