"""Unit tests for the manual app playbook lookup CLI."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS = Path(os.path.abspath(__file__)).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import apps


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(root: Path, *argv: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = apps.main(list(argv), root=root)
    return code, out.getvalue(), err.getvalue()


class AppsCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="apps-cli-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".agents"
        _write(self.root / "apps/vaultwarden/APP.md", '+++\nid = "vaultwarden"\ndescription = "Vault"\n+++\nVault body.\n')
        _write(
            self.root / "apps/portal/APP.md",
            '+++\nid = "portal"\ndescription = "School portal"\nrequires = ["password-manager"]\n+++\nPortal body.\n',
        )
        _write(
            self.root / "apps/portal/accounts/main.toml",
            'id = "main"\nlabel = "Main"\nvault_item = "portal-main"\nvault_user = "hidden@example.invalid"\n',
        )
        _write(self.root / "apps/plain/APP.md", '+++\nid = "plain"\ndescription = "No login"\n+++\nPlain body.\n')
        _write(self.root / "apps/bank/APP.md", '+++\nid = "bank"\ndescription = "Bank"\n+++\nBank body.\n')
        for account in ("joint", "solo"):
            _write(self.root / f"apps/bank/accounts/{account}.toml", f'id = "{account}"\nlabel = "{account.title()} account"\n')
        _write(
            self.root / "skills/mesh/APP.md",
            '+++\nid = "mesh"\ndescription = "Mesh tool"\n[triggers]\nexact = ["mesh-cli"]\n+++\nMesh body.\n',
        )

    def test_without_ids_lists_apps_skills_and_the_password_manager(self):
        code, out, _ = _run(self.root)
        self.assertEqual(code, 0)
        self.assertIn("Password manager: vaultwarden", out)
        self.assertIn("- plain: No login\n", out)
        self.assertIn("- mesh: Mesh tool", out)
        self.assertIn("- bank: Bank (accounts: joint, solo)", out)
        self.assertIn("- portal: School portal (accounts: main) (signs in through the password manager)", out)
        self.assertLess(out.index("- plain"), out.index("- portal"))

    def test_an_app_alone_includes_its_only_account_and_lists_several(self):
        _, out, _ = _run(self.root, "portal")
        self.assertIn("vault_item: portal-main", out)
        self.assertNotIn("hidden@example.invalid", out)
        _, out, _ = _run(self.root, "bank")
        self.assertIn("Bank body.", out)
        self.assertIn("Accounts (choose one before acting):", out)
        self.assertIn("- `bank/joint`: Joint account", out)
        self.assertIn("- `bank/solo`: Solo account", out)
        _, out, _ = _run(self.root, "bank/solo")
        self.assertIn("### Account `solo`", out)
        self.assertNotIn("bank/joint", out)

    def test_ids_print_their_playbooks_and_name_the_required_manager(self):
        code, out, _ = _run(self.root, "portal/main", "plain")
        self.assertEqual(code, 0)
        for text in ("App `portal`", "Portal body.", "- `vaultwarden`: Vault", "vault_item: portal-main", "Plain body."):
            self.assertIn(text, out)
        self.assertNotIn("Vault body.", out)
        self.assertNotIn("hidden@example.invalid", out)
        _, out, _ = _run(self.root, "portal", "vaultwarden")
        self.assertIn("Vault body.", out)
        self.assertNotIn("- `vaultwarden`", out)

    def test_playbooks_past_the_cap_are_named_instead(self):
        for name in ("aa", "bb", "cc"):
            _write(self.root / f"apps/{name}/APP.md", f'+++\nid = "{name}"\ndescription = "Tool {name}"\n+++\n{name * 1500}\n')
        _, out, _ = _run(self.root, "aa", "bb", "cc")
        self.assertLessEqual(len(out), apps.app_router.MAX_RENDER_CHARS)
        self.assertIn("bb" * 1500, out)
        self.assertNotIn("cc" * 1500, out)
        self.assertIn("open it with `playbook <id>`:\n- `cc`: Tool cc", out)

    def test_an_account_past_the_cap_is_named_with_its_app(self):
        _write(self.root / "apps/aa/APP.md", f'+++\nid = "aa"\ndescription = "Tool aa"\n+++\n{"a" * 7450}\n')
        _, out, _ = _run(self.root, "aa", "bank/solo")
        self.assertIn("- `bank/solo`: Solo account", out)
        self.assertNotIn("- `bank`:", out)

    def test_one_playbook_over_the_cap_is_still_printed(self):
        body = "h" * apps.app_router.MAX_RENDER_CHARS
        _write(self.root / "apps/huge/APP.md", f'+++\nid = "huge"\ndescription = "Huge"\n+++\n{body}\n')
        self.assertIn(body, _run(self.root, "huge")[1])

    def test_a_stop_text_opens_its_own_playbook(self):
        _write(self.root / "apps/panel/APP.md",
               '+++\nid = "panel"\ndescription = "Panel"\nstop = "Use the other browser."\n[triggers]\ntools = ["preview_open"]\n+++\nPanel body.\n')
        self.assertIn("Use the other browser.\n\nPanel body.", _run(self.root, "panel")[1])

    def test_an_app_named_twice_prints_once(self):
        _, out, _ = _run(self.root, "bank", "bank/solo")
        self.assertEqual(out.count("Bank body."), 1)
        self.assertIn("### Account `solo`", out)

    def test_unknown_ids_fail_with_the_available_list(self):
        for target in ("nope", "portal/nope", "../etc", "dummy-secret-arg"):
            with self.subTest(target=target):
                code, out, err = _run(self.root, target)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("Unknown app", err)
                self.assertNotIn(target, err)
                self.assertIn("bank, mesh, plain, portal, vaultwarden", err)


if __name__ == "__main__":
    unittest.main()
