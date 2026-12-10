"""Unit tests for the Omnivox manifest, sanitized public login fixture, and read-only CLI."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

APP_DIR = Path(os.path.abspath(__file__)).parents[1]
AGENTS_DIR = APP_DIR.parents[1]
SCRIPTS = APP_DIR / "scripts"
sys.path.insert(0, str(AGENTS_DIR / "hooks"))
import app_router

# Minimal selector-bearing fragment derived from the public Collège de Rimouski login page;
# all hidden-input value attributes (k, ReturnUrl, StatsEnv*) are intentionally stripped empty.
SANITIZED_LOGIN_FIXTURE = """<!doctype html>
<html>
<body>
  <div class="container-roles nb-roles-2">
    <a role="button" class="role role-2" id="role-2" data-type-utilisateur="Etudiant">Etudiants</a>
  </div>
  <form name="formLogin" id="formLogin" action="/intr/Module/Identification/Login/Login.aspx" method="post">
    <input id="StatsEnvUsersNbCouleurs" name="StatsEnvUsersNbCouleurs" type="hidden" value="" />
    <input id="StatsEnvUsersResolution" name="StatsEnvUsersResolution" type="hidden" value="" />
    <input id="k" name="k" type="hidden" value="" />
    <input id="TypeLogin" name="TypeLogin" type="hidden" value="" />
    <input id="TypeIdentification" name="TypeIdentification" type="hidden" value="" />
    <input id="ReturnUrl" name="ReturnUrl" type="hidden" value="" />
    <div class="msg-erreur"></div>
    <input id="Identifiant" name="Identifiant" type="text" value="" />
    <input id="Password" name="Password" type="password" />
    <button class="btn green darken-3 right recaptcha-trigger" type="submit">Connexion</button>
  </form>
</body>
</html>
"""


class _DomCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str], list[str]]] = []
        self._stack: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        mapping = {k: (v or "") for k, v in attrs}
        ancestor_ids = [item["id"] for item in self._stack if item.get("id")]
        self.elements.append((tag, mapping, ancestor_ids))
        if tag not in {"input", "meta", "link", "br", "hr"}:
            self._stack.append(mapping)

    def handle_endtag(self, tag: str) -> None:
        if self._stack and tag not in {"input", "meta", "link", "br", "hr"}:
            self._stack.pop()


def _matches_selector(dom: _DomCollector, selector: str) -> bool:
    if selector.startswith("#") and " " not in selector:
        target = selector[1:]
        return any(attrs.get("id") == target for _, attrs, _ in dom.elements)
    if selector.startswith("."):
        cls = selector[1:]
        return any(cls in attrs.get("class", "").split() for _, attrs, _ in dom.elements)
    if selector == "a.role[data-type-utilisateur='Etudiant']":
        return any(
            tag == "a" and "role" in attrs.get("class", "").split() and attrs.get("data-type-utilisateur") == "Etudiant"
            for tag, attrs, _ in dom.elements
        )
    if selector == "#formLogin button[type='submit']":
        return any(
            tag == "button" and attrs.get("type") == "submit" and "formLogin" in ancestors
            for tag, attrs, ancestors in dom.elements
        )
    raise AssertionError(f"Unhandled selector assertion: {selector}")


class OmnivoxAppTests(unittest.TestCase):
    def test_merged_account_and_no_prose_duplication(self):
        manifests = app_router.validate_all(AGENTS_DIR / "apps")
        manifest = manifests["omnivox"]
        account = app_router.load_account(AGENTS_DIR / "apps", "omnivox", "cegep-rimouski")
        self.assertEqual(account.url, "https://cegep-rimouski.omnivox.ca")
        self.assertIn("cegep-rimouski.omnivox.ca", account.triggers.domains)
        self.assertEqual(account.vault_item, "omnivox-cegep-rimouski")
        self.assertTrue(any("submit immediately" in pref for pref in account.preferences))
        for literal in (*account.preferences, *account.procedures, *map(str, account.settings.values())):
            self.assertNotIn(literal, manifest.body)

    def test_sanitized_fixture_has_empty_hidden_values_and_matches_all_selectors(self):
        dom = _DomCollector()
        dom.feed(SANITIZED_LOGIN_FIXTURE)
        for tag, attrs, _ in dom.elements:
            if tag == "input" and attrs.get("type") == "hidden":
                self.assertEqual(attrs.get("value", ""), "", f"Hidden input {attrs.get('name')} must have empty value")
        settings = app_router.load_account(AGENTS_DIR / "apps", "omnivox", "cegep-rimouski").settings
        for key, value in settings.items():
            if key.endswith("_selector"):
                with self.subTest(selector_key=key, selector=value):
                    self.assertTrue(_matches_selector(dom, str(value)))

    def test_cli_accounts_output_and_silent_argument_errors(self):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS / "omnivox.py"), "accounts"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["accounts"]), 1)
        entry = data["accounts"][0]
        self.assertEqual(entry["login_url"], "https://cegep-rimouski.omnivox.ca/Login/Account/Login")
        self.assertNotIn("vault_user", entry)

        sentinel = "SENTINEL-OMNIVOX-ARG-7"
        bad = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS / "omnivox.py"), "accounts", f"--{sentinel}"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(bad.stderr, "")
        self.assertNotIn(sentinel, bad.stdout)
        self.assertEqual(json.loads(bad.stdout)["reason"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
