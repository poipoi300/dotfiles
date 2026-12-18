#!/usr/bin/env python3
"""Print app playbooks for the given ``app`` or ``app/account`` ids, or list the available apps."""

from __future__ import annotations

from collections.abc import Iterable
import os
from pathlib import Path
import sys

# abspath, not resolve(): keep the deployed ~/.agents tree across arcus per-file symlinks.
AGENTS = Path(os.path.abspath(__file__)).parents[3]
sys.path.insert(0, str(AGENTS / "hooks"))
import app_router


def _catalog(root: Path) -> dict[str, app_router.AppManifest]:
    return app_router.load_manifests(root / "apps", skills_root=root / "skills")


def _manager(root: Path) -> str:
    try:
        return app_router.configured_password_manager(root / "apps")
    except app_router.ManifestError:
        return "none (apps/config.toml is invalid)"


def _list(root: Path, manifests: dict[str, app_router.AppManifest]) -> str:
    manager = _manager(root)

    def line(manifest: app_router.AppManifest) -> str:
        accounts = f" (accounts: {', '.join(sorted(manifest.accounts))})" if manifest.accounts else ""
        login = " (signs in through the password manager)" if manager in manifest.requires else ""
        return f"- {manifest.id}: {manifest.description}{accounts}{login}"

    apps = [line(m) for _, m in sorted(manifests.items()) if not m.is_skill]
    skills = [line(m) for _, m in sorted(manifests.items()) if m.is_skill]
    sections = [f"Password manager: {manager}", "Apps (run apps.py <id>... for playbooks):", *apps]
    if skills:
        sections += ["Skills with playbooks:", *skills]
    return "\n".join(sections)


def _targets(raw: Iterable[str], manifests: dict[str, app_router.AppManifest]) -> list[tuple[str, str | None]] | None:
    targets: list[tuple[str, str | None]] = []
    for item in raw:
        app_id, _, account_id = item.partition("/")
        manifest = manifests.get(app_id)
        if manifest is None or (account_id and account_id not in manifest.accounts):
            return None
        targets.append((app_id, account_id or None))
    return targets


def main(argv: list[str], *, root: Path = AGENTS) -> int:
    """Run the CLI; return the process exit code."""
    manifests = _catalog(root)
    if not argv:
        print(_list(root, manifests))
        return 0
    targets = _targets(argv, manifests)
    if targets is None:
        available = ", ".join(sorted(manifests))
        print(f"Unknown app or account in {' '.join(argv)!r}. Available: {available}", file=sys.stderr)
        return 2
    print(app_router.render_playbooks(manifests, targets))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
