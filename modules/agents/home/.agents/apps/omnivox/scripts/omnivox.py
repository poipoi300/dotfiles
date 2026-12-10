#!/usr/bin/env python3
"""Read-only Omnivox account registry CLI backed by the shared app_router loader."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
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
