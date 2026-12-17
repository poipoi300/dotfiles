"""Unit tests for the Omnivox manifest, sanitized public login fixture, and read-only CLI."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

APP_DIR = Path(os.path.abspath(__file__)).parents[1]
AGENTS_DIR = APP_DIR.parents[1]
SCRIPTS = APP_DIR / "scripts"
sys.path.insert(0, str(AGENTS_DIR / "hooks"))
sys.path.insert(0, str(SCRIPTS))
import app_router
import omnivox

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
    def test_classification_requires_positive_authentication(self):
        for signals, status in (
            ({}, "login_unconfirmed"),
            ({"form_visible": True}, "login_unconfirmed"),
            ({"validation_text": " \t"}, "login_unconfirmed"),
            ({"authenticated_marker": True}, "authenticated"),
            ({"authenticated_marker": True, "form_visible": True}, "login_unconfirmed"),
            ({"authenticated_marker": True, "validation_text": "DUMMY-PRIVATE-TEXT"}, "login_rejected"),
            ({"authenticated_marker": True, "mfa_challenge": True}, "mfa_required"),
            ({"authenticated_marker": True, "mfa_challenge": True, "captcha_challenge": True}, "captcha_required"),
        ):
            with self.subTest(status=status, signals=signals):
                self.assertEqual(omnivox.classify_omnivox_page(same_origin=True, **signals), status)
        self.assertEqual(
            omnivox.classify_omnivox_page(same_origin=False, authenticated_marker=True),
            "unexpected_origin",
        )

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
        self.assertTrue(any("recaptcha-trigger" in attrs.get("class", "").split() for _, attrs, _ in dom.elements))
        self.assertEqual(omnivox.classify_omnivox_page(same_origin=True, form_visible=True), "login_unconfirmed")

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
        for args in (("accounts", f"--{sentinel}"), ("auth", "login", sentinel), ("submit", sentinel)):
            with self.subTest(args=args):
                bad = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPTS / "omnivox.py"), *args],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(bad.returncode, 1)
                self.assertEqual(bad.stderr, "")
                self.assertNotIn(sentinel, bad.stdout)
                self.assertEqual(json.loads(bad.stdout)["reason"], "invalid_arguments")


class PrivateFixtureStateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.relative = Path("fixtures/dummy.json")
        self.state = self.root / self.relative
        self.state.parent.mkdir(mode=0o700)
        self.payload = {"cookies": [], "origins": []}

    def test_private_round_trip_and_atomic_replacement(self):
        self.assertIsNone(omnivox.read_fixture_state(self.root, self.relative))
        omnivox.write_fixture_state(self.root, self.relative, self.payload)
        self.assertEqual(omnivox.read_fixture_state(self.root, self.relative), self.payload)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(self.state.stat().st_uid, os.getuid())
        previous = self.state.stat().st_ino
        omnivox.write_fixture_state(self.root, self.relative, {"dummy": "replacement"})
        self.assertNotEqual(self.state.stat().st_ino, previous)

    def test_failed_replace_keeps_previous_state_and_removes_temporary_file(self):
        omnivox.write_fixture_state(self.root, self.relative, self.payload)
        with mock.patch.object(app_router.os, "replace", side_effect=OSError("DUMMY-PRIVATE-PATH")):
            with self.assertRaisesRegex(omnivox._CliError, "^Invalid fixture state\\.$") as error:
                omnivox.write_fixture_state(self.root, self.relative, {"dummy": "replacement"})
        self.assertTrue(error.exception.__suppress_context__)
        self.assertEqual(omnivox.read_fixture_state(self.root, self.relative), self.payload)
        self.assertEqual(list(self.state.parent.iterdir()), [self.state])

    def test_rejects_unsafe_parents_and_filenames(self):
        (self.root / "alias").symlink_to(self.state.parent, target_is_directory=True)
        self.state.parent.chmod(0o755)
        for unsafe in (
            self.relative, Path("alias/dummy.json"), self.state, Path("../outside.json"),
        ):
            with self.subTest(unsafe=unsafe), self.assertRaises(omnivox._CliError):
                omnivox.write_fixture_state(self.root, unsafe, self.payload)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o755)
        self.state.parent.chmod(0o700)
        with self.assertRaises(omnivox._CliError):
            omnivox.read_fixture_state(self.root, Path("alias/dummy.json"))

    def test_rejects_unsafe_existing_files_for_read_and_write(self):
        outsider = self.root / "elsewhere.json"
        outsider.write_text("DUMMY-UNCHANGED")
        for invalid_file in ("symlink", "directory", "fifo", "wide_mode", "hardlink"):
            with self.subTest(invalid_file=invalid_file):
                if invalid_file == "symlink":
                    self.state.symlink_to(outsider)
                elif invalid_file == "directory":
                    self.state.mkdir()
                elif invalid_file == "fifo":
                    os.mkfifo(self.state, 0o600)
                elif invalid_file == "hardlink":
                    outsider.chmod(0o600)
                    self.state.hardlink_to(outsider)
                else:
                    self.state.write_text("{}")
                    self.state.chmod(0o644)
                try:
                    with self.assertRaises(omnivox._CliError):
                        omnivox.read_fixture_state(self.root, self.relative)
                    with self.assertRaises(omnivox._CliError):
                        omnivox.write_fixture_state(self.root, self.relative, self.payload)
                finally:
                    if invalid_file == "directory":
                        self.state.rmdir()
                    else:
                        self.state.unlink()
        self.assertEqual(outsider.read_text(), "DUMMY-UNCHANGED")

    def test_rejects_corrupt_json_with_fixed_error(self):
        for raw in (
            "DUMMY-PRIVATE-STATE", '{"dummy": NaN}', '{"dummy": [Infinity]}',
            '{"dummy": -Infinity}', '{"dummy": 1e999}',
        ):
            with self.subTest(raw=raw):
                self.state.write_text(raw)
                self.state.chmod(0o600)
                with self.assertRaisesRegex(omnivox._CliError, "^Invalid fixture state\\.$"):
                    omnivox.read_fixture_state(self.root, self.relative)


if __name__ == "__main__":
    unittest.main()
