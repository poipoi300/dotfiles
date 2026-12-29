"""Unit tests for the Vaultwarden rbw helper CLI."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS = Path(os.path.abspath(__file__)).parents[1] / "scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parents[2] / "skills/app-scripts/scripts")]
import leakcheck
import vw


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["rbw", "unlocked"], returncode, stdout, stderr)


class VaultwardenHelperTests(unittest.TestCase):
    def test_saved_uri_keeps_matches_on_one_https_origin(self):
        url = "https://login.example.test/login"
        for match_type in (None, 0, "domain", 1, "host", 2, "starts_with", 3, "exact"):
            with self.subTest(match_type=match_type):
                entry = {"uri": url, "match_type": match_type}
                self.assertTrue(vw.saved_uri_allows(url, [entry]))
                for blocked in (
                    "http://login.example.test/login",
                    "https://child.login.example.test/login",
                    "https://login.example.test.attacker.test/login",
                    "https://login.example.test:444/login",
                    "https://dummy@login.example.test/login",
                    "https://login.example.test\\@outside.test/login",
                    "https://login.example.test/login\n",
                ):
                    self.assertFalse(vw.saved_uri_allows(blocked, [entry]))
        self.assertTrue(vw.saved_uri_allows(url, [{"uri": "https://LOGIN.example.test:443"}]))
        self.assertTrue(vw.saved_uri_allows("https://127.0.0.1/login", [{"uri": "https://127.0.0.1"}]))
        for malformed in ("https://example.123/login", "https://example.0x1/login", "https://login..example.test"):
            with self.subTest(malformed=malformed):
                self.assertFalse(vw.saved_uri_allows(malformed, [{"uri": malformed}]))

    def test_saved_uri_rejects_excluded_and_malformed_match_types(self):
        url = "https://login.example.test/login"
        for match_type in (4, "4", "regular_expression", 5, "5", "never", "unknown", True, 1.0, []):
            with self.subTest(match_type=match_type):
                self.assertFalse(vw.saved_uri_allows(url, [{"uri": url, "match_type": match_type}]))
        self.assertFalse(vw.saved_uri_allows(url, [None, {"uri": 42}, {}]))

    def test_saved_uri_exact_and_path_prefix_rules(self):
        base = "https://login.example.test/login"
        exact = {"uri": base + "?mode=dummy", "match_type": 3}
        self.assertTrue(vw.saved_uri_allows(base + "?mode=dummy", [exact]))
        self.assertFalse(vw.saved_uri_allows(base + "?mode=other", [exact]))
        prefix = {"uri": base, "match_type": "2"}
        self.assertTrue(vw.saved_uri_allows(base + "/step?mode=dummy", [prefix]))
        for suffix in ("-other", "/../outside", "/%2e%2e/outside", "%2Fstep"):
            self.assertFalse(vw.saved_uri_allows(base + suffix, [prefix]))
        self.assertFalse(vw.saved_uri_allows(base + "?mode=dummy", [
            {"uri": base + "?mode=dummy", "match_type": 2},
        ]))

    def test_status_reports_missing_locked_and_unlocked_without_scrubbing_env(self):
        with mock.patch.object(vw.shutil, "which", return_value=None):
            self.assertEqual(vw.status(), {"ok": True, "installed": False, "unlocked": False})
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(1)) as run:
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": False})
            self.assertEqual(run.call_args.args[0], ["rbw", "unlocked"])
            self.assertNotIn("stdin", run.call_args.kwargs)
            self.assertNotIn("env", run.call_args.kwargs)
            self.assertNotIn("start_new_session", run.call_args.kwargs)
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", return_value=_completed(0)):
            self.assertEqual(vw.status(), {"ok": True, "installed": True, "unlocked": True})

    def test_cli_rejects_unknown_and_abbreviated_arguments_without_stderr_or_echo(self):
        sentinel = "SENTINEL-SECRET-ARG-42"
        for argv in (["status", f"--{sentinel}"], ["stat"], ["find", sentinel], ["fill-login", sentinel]):
            with self.subTest(argv=argv):
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPTS / "vw.py"), *argv],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stderr, "")
                self.assertNotIn(sentinel, proc.stdout)
                self.assertEqual(json.loads(proc.stdout)["reason"], "invalid_arguments")


EMAIL = "agent@example.test"
SERVER = "https://vault.example.test"
DB_NAME = "https%3A%2F%2Fvault.example.test:agent@example.test.json"
SHOP = "0d0b1a77-0000-4000-8000-000000000001"
MAIL = "0d0b1a77-0000-4000-8000-000000000002"
VAULT_BY_NAME = "0d0b1a77-0000-4000-8000-000000000003"
VAULT_BY_HOST = "0d0b1a77-0000-4000-8000-000000000004"
GUARDED = "0d0b1a77-0000-4000-8000-000000000005"
SECRET = "dummy-shop-password"
MASTER = "dummy-master-password"
KDF_ROUNDS = 1000
FILL_SELECTORS = ("#login", "#user", "#password", "#submit")


def _protected_key(password: str, email: str = EMAIL, rounds: int = KDF_ROUNDS) -> str:
    """An account key cipherstring whose MAC only verifies under ``password``, as rbw's does."""
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), email.lower().encode(), rounds, 32)
    mac_key = hmac.new(key, b"mac\x01", hashlib.sha256).digest()
    iv, ciphertext = b"\x01" * 16, b"\x02" * 64
    mac = hmac.new(mac_key, iv + ciphertext, hashlib.sha256).digest()
    return "2." + "|".join(base64.b64encode(part).decode() for part in (iv, ciphertext, mac))
# RFC 6238 appendix B keys, base32 encoded.
SHA1_KEY, SHA256_KEY, SHA512_KEY = (
    base64.b32encode(key).decode().rstrip("=")
    for key in (b"1234567890" * 2, b"1234567890" * 3 + b"12", b"1234567890" * 6 + b"1234")
)
# Steam Guard code for the SHA1 key at t=59; matches totp-rs and Bitwarden's 5-character alphabet.
STEAM_AT_59 = "PV9M4"


def _listing() -> list[dict]:
    return [
        {"id": SHOP.upper(), "name": "Shop", "user": "agent", "folder": None, "type": "Login",
         "uris": ["https://www.shop.example.test/signin"]},
        {"id": MAIL, "name": "Mail", "user": "agent", "folder": "Personal", "type": "Login",
         "uris": ["mail.example.test"]},
        {"id": VAULT_BY_NAME, "name": "My Vaultwarden", "user": EMAIL, "folder": None, "type": "Login", "uris": []},
        {"id": VAULT_BY_HOST, "name": "Homelab", "user": EMAIL, "folder": None, "type": "Login",
         "uris": ["https://admin.vault.example.test/"]},
        {"id": GUARDED, "name": "Bank", "user": "agent", "folder": None, "type": "Login",
         "uris": ["https://bank.example.test"]},
    ]


def _entry(item_id: str, name: str, uri: str) -> dict:
    return {
        "id": item_id, "folder": None, "name": name,
        "data": {"username": "agent", "password": SECRET, "totp": f"otpauth://totp/Shop?secret={SHA1_KEY}&digits=8",
                 "uris": [{"uri": uri, "match_type": None}]},
        "fields": [{"name": "PIN", "value": "2468", "type": "hidden"}],
        "notes": "dummy notes", "history": [],
    }


class FakeRbw:
    """Answers subprocess.run calls the way rbw 1.15 does, and records them."""

    def __init__(self, *, unlocked=True, get=None, listing=None, write_rc=0, added_id=None):
        self.unlocked = list(unlocked) if isinstance(unlocked, (list, tuple)) else None
        self.always = unlocked if self.unlocked is None else None
        self.get = get
        self.listing = list(_listing()) if listing is None else list(listing)
        self.write_rc = write_rc
        self.added_id = added_id or "0d0b1a77-0000-4000-8000-000000000099"
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.envs: list[dict[str, str] | None] = []
        self.list_fail_after: int | None = None
        self._list_count = 0

    def __call__(self, argv, **kwargs):
        self.calls.append(argv[1:])
        self.inputs.append(kwargs.get("input"))
        self.envs.append(kwargs.get("env"))
        if argv[1:] == ["unlocked"]:
            ok = self.always if self.unlocked is None else self.unlocked.pop(0)
            return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")
        if argv[1:] == ["list", "--raw"]:
            self._list_count += 1
            if self.list_fail_after is not None and self._list_count > self.list_fail_after:
                return subprocess.CompletedProcess(argv, 1, "", "cache busy")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.listing), "")
        if argv[1:3] == ["get", "--raw"]:
            entry = self.get or _entry(argv[3], "Shop", "https://www.shop.example.test/signin")
            return subprocess.CompletedProcess(argv, 0, json.dumps(entry), "")
        if argv[1] == "add":
            if self.write_rc == 0:
                sep = argv.index("--")
                name = argv[sep + 1]
                user = argv[sep + 2] if len(argv) > sep + 2 else None
                folder = next((tok.split("=", 1)[1] for tok in argv if tok.startswith("--folder=")), None)
                uris = [tok.split("=", 1)[1] for tok in argv if tok.startswith("--uri=")]
                self.listing.append({
                    "id": self.added_id, "name": name, "user": user,
                    "folder": folder, "type": "Login", "uris": uris,
                })
            return subprocess.CompletedProcess(argv, self.write_rc, "", "")
        if argv[1] == "edit":
            return subprocess.CompletedProcess(argv, self.write_rc, "", "")
        raise AssertionError(f"unexpected rbw call {argv}")


class VaultReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = {"HOME": str(root), "XDG_CONFIG_HOME": str(root / "config"), "XDG_CACHE_HOME": str(root / "cache")}
        self.write_config({"email": EMAIL, "base_url": SERVER})
        self.write_db({SHOP: 0, MAIL: 0, VAULT_BY_NAME: 0, VAULT_BY_HOST: 0, GUARDED: 1})

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, config, profile="rbw"):
        path = Path(self.env["XDG_CONFIG_HOME"]) / profile / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config))

    def write_db(self, reprompts, name=DB_NAME, profile="rbw", account=None):
        path = Path(self.env["XDG_CACHE_HOME"]) / profile / name
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = [{"id": item_id, "master_password_reprompt": flag} for item_id, flag in reprompts.items()]
        account = {"kdf": "0", "iterations": KDF_ROUNDS, "protected_key": _protected_key(MASTER), **(account or {})}
        path.write_text(json.dumps({**account, "entries": entries}))

    def run_with(self, fake, call):
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", side_effect=fake):
            return call()

    def assert_refused(self, reason, fake, call):
        with self.assertRaises(vw.VaultError) as caught:
            self.run_with(fake, call)
        self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn(SECRET, caught.exception.message)

    def test_list_hides_vaultwarden_by_name_and_server_host(self):
        fake = FakeRbw()
        result = self.run_with(fake, lambda: vw.list_items(environ=self.env))
        self.assertEqual([item["id"] for item in result["items"]], [SHOP, MAIL, GUARDED])
        self.assertEqual(result["excluded"], 2)
        self.assertTrue(all("user" not in item for item in result["items"]))
        self.assertNotIn("agent", json.dumps(result))
        self.assertEqual(fake.calls, [["unlocked"], ["list", "--raw"]])
        found = self.run_with(FakeRbw(), lambda: vw.list_items(url="https://shop.example.test/x", environ=self.env))
        self.assertEqual([item["id"] for item in found["items"]], [SHOP])
        found = self.run_with(FakeRbw(), lambda: vw.list_items(search="PERSONAL", environ=self.env))
        self.assertEqual([item["id"] for item in found["items"]], [MAIL])
        # Usernames stay private and are not leaked through search either.
        found_user = self.run_with(FakeRbw(), lambda: vw.list_items(search="agent", environ=self.env))
        self.assertEqual(found_user["items"], [])

    def test_default_server_hides_bitwarden_logins(self):
        self.write_config({"email": EMAIL})
        vault = vw._Vault(self.env)
        self.assertEqual(vault.db_path.name, f"default:{EMAIL}.json")
        self.assertTrue(vault.excluded("Login", ["https://vault.bitwarden.com/#/login"]))
        self.assertFalse(vault.excluded("Login", ["https://notbitwarden.com"]))

    def test_profile_selects_its_own_config(self):
        self.write_config({"email": EMAIL, "base_url": "https://work.example.test"}, profile="rbw-work")
        vault = vw._Vault({**self.env, "RBW_PROFILE": "work"})
        self.assertTrue(vault.excluded("Login", ["work.example.test"]))
        self.assertEqual(vault.db_path.parent.name, "rbw-work")

    def test_get_reads_each_kind_of_field(self):
        cases = {"password": SECRET, "username": "agent", "notes": "dummy notes", "PIN": "2468", "totp": "94287082"}
        for field, expected in cases.items():
            with self.subTest(field=field):
                fake = FakeRbw()
                result = self.run_with(fake, lambda field=field: vw.get_item(SHOP.upper(), field, environ=self.env, now=59))
                self.assertEqual(result["value"], expected)
                self.assertEqual(result["id"], SHOP)
                self.assertEqual(fake.calls[-1], ["get", "--raw", SHOP])
        result = self.run_with(FakeRbw(), lambda: vw.get_item(SHOP, "totp", environ=self.env, now=59))
        self.assertEqual(result["expires_in"], 1)

    def test_get_never_reads_vaultwarden_logins(self):
        for item_id in (VAULT_BY_NAME, VAULT_BY_HOST):
            with self.subTest(item_id=item_id):
                fake = FakeRbw()
                self.assert_refused("excluded", fake, lambda item_id=item_id: vw.get_item(item_id, environ=self.env))
                self.assertNotIn("get", [call[0] for call in fake.calls])
        # A name or URI that only shows up in the full entry still blocks the value.
        fake = FakeRbw(get=_entry(SHOP, "Shop", "https://vault.example.test/#/login"))
        self.assert_refused("excluded", fake, lambda: vw.get_item(SHOP, environ=self.env))

    def test_get_refuses_master_password_reprompt_items_before_reading(self):
        fake = FakeRbw()
        self.assert_refused("reprompt_required", fake, lambda: vw.get_item(GUARDED, environ=self.env))
        self.assertNotIn("get", [call[0] for call in fake.calls])

    def test_locked_vault_is_never_read(self):
        fake = FakeRbw(unlocked=False)
        self.assert_refused("locked", fake, lambda: vw.list_items(environ=self.env))
        self.assertEqual(fake.calls, [["unlocked"]])
        # Locking between the listing and the read stops before rbw get can prompt.
        fake = FakeRbw(unlocked=[True, False])
        self.assert_refused("locked", fake, lambda: vw.get_item(SHOP, environ=self.env))
        self.assertEqual(fake.calls, [["unlocked"], ["list", "--raw"], ["unlocked"]])

    def test_get_rejects_wrong_ids_and_unknown_fields(self):
        self.assert_refused("invalid_arguments", FakeRbw(), lambda: vw.get_item("Shop", environ=self.env))
        self.assert_refused(
            "not_found", FakeRbw(), lambda: vw.get_item("0d0b1a77-0000-4000-8000-0000000000ff", environ=self.env)
        )
        other = _entry(MAIL, "Mail", "mail.example.test")
        self.assert_refused("rbw_failed", FakeRbw(get=other), lambda: vw.get_item(SHOP, environ=self.env))
        self.assert_refused("no_such_field", FakeRbw(), lambda: vw.get_item(SHOP, "uris", environ=self.env))
        # Unknown-field errors must use fixed text and never enumerate custom field names.
        with self.assertRaises(vw.VaultError) as caught:
            self.run_with(FakeRbw(), lambda: vw.get_item(SHOP, "missing_field", environ=self.env))
        self.assertEqual(caught.exception.reason, "no_such_field")
        self.assertNotIn("PIN", caught.exception.message)

    def test_missing_setup_is_reported(self):
        os.remove(Path(self.env["XDG_CONFIG_HOME"]) / "rbw" / "config.json")
        self.assert_refused("not_configured", FakeRbw(), lambda: vw.list_items(environ=self.env))
        self.write_config({"email": EMAIL, "base_url": SERVER})
        os.remove(Path(self.env["XDG_CACHE_HOME"]) / "rbw" / DB_NAME)
        self.assert_refused("not_configured", FakeRbw(), lambda: vw.get_item(SHOP, environ=self.env))

    def test_totp_matches_rfc_6238_vectors(self):
        vectors = [(59, "94287082", "46119246", "90693936"), (1111111109, "07081804", "68084774", "25091201"),
                   (20000000000, "65353130", "77737706", "47863826")]
        for now, sha1, sha256, sha512 in vectors:
            with self.subTest(now=now):
                self.assertEqual(vw.totp_code(f"otpauth://totp/x?secret={SHA1_KEY}&digits=8", now)[0], sha1)
                self.assertEqual(vw.totp_code(
                    f"otpauth://totp/x?secret={SHA256_KEY}&digits=8&algorithm=SHA256", now)[0], sha256)
                self.assertEqual(vw.totp_code(
                    f"otpauth://totp/x?secret={SHA512_KEY}&digits=8&algorithm=SHA512", now)[0], sha512)
        self.assertEqual(vw.totp_code(SHA1_KEY.lower(), 59), ("287082", 1))
        self.assertEqual(vw.totp_code("steam://" + SHA1_KEY, 59)[0], STEAM_AT_59)
        for spec in ("otpauth://hotp/x?secret=" + SHA1_KEY, "not base32!", "otpauth://totp/x?secret=", "",
                     f"otpauth://totp/x?secret={SHA1_KEY}&algorithm=MD5"):
            with self.subTest(spec=spec), self.assertRaises(vw.VaultError):
                vw.totp_code(spec, 59)

    def test_get_refuses_the_master_password_whatever_the_item_is_called(self):
        disguised = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        disguised["data"]["password"] = MASTER
        for field in ("password", "username", "notes", "totp"):
            with self.subTest(field=field):
                self.assert_refused("excluded", FakeRbw(get=disguised),
                                    lambda field=field: vw.get_item(SHOP, field, environ=self.env, now=59))
        vault = vw._Vault(self.env)
        self.assertTrue(vault.is_master_password(MASTER))
        self.assertFalse(vault.is_master_password(MASTER + " "))

    def test_get_refuses_every_field_of_an_item_holding_the_master_password_anywhere(self):
        def login(**changes):
            entry = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
            for key, value in changes.items():
                entry[key] = value
            return entry

        note = {"id": SHOP, "folder": None, "name": "Recovery", "data": None, "notes": None, "history": [],
                "fields": [{"name": "password", "value": MASTER, "type": "hidden"}]}
        identity = {**note, "data": {"title": None, "first_name": "Agent", "email": EMAIL}}
        holders = {
            "secure note field": note,
            "identity field": identity,
            "custom field": login(fields=[{"name": "Recovery", "value": MASTER, "type": "hidden"}]),
            "trailing newline": login(fields=[{"name": "Recovery", "value": MASTER + "\n", "type": "text"}]),
            "labelled note line": login(notes=f"Vault\nMaster password: {MASTER}\nRecovery codes follow"),
            "assignment": login(notes=f'pw="{MASTER}",'),
            "word in a sentence": login(notes=f"it is {MASTER} for now"),
            "spaced passphrase": login(notes="my master is correct horse battery staple ok"),
            "password history": login(history=[{"last_used_date": "2026-01-01T00:00:00Z", "password": MASTER}]),
        }
        for label, entry in holders.items():
            master = "correct horse battery staple" if label == "spaced passphrase" else MASTER
            self.write_db({SHOP: 0}, account={"protected_key": _protected_key(master)})
            for field in ("password", "username", "notes", "totp"):
                with self.subTest(holder=label, field=field):
                    self.assert_refused("excluded", FakeRbw(get=entry),
                                        lambda field=field: vw.get_item(SHOP, field, environ=self.env, now=59))
        self.write_db({SHOP: 0})
        kept = login(notes="Master password: not this one\nhint: dummy")
        self.assertEqual(self.run_with(FakeRbw(get=kept), lambda: vw.get_item(SHOP, environ=self.env))["value"], SECRET)

    def test_master_password_is_found_inside_punctuation_and_spacing(self):
        holders = {
            "Tr0ub4dor-sunrise": [
                "Master password: \u201cTr0ub4dor-sunrise\u201d", "vault pw is \u2018Tr0ub4dor-sunrise\u2019",
                "Mot de passe : \u00abTr0ub4dor-sunrise\u00bb", "Don't forget Tr0ub4dor-sunrise!",
                "Was it Tr0ub4dor-sunrise?", "Tr0ub4dor-sunrise: vault master", "**Master:** **Tr0ub4dor-sunrise**",
                "vault: _Tr0ub4dor-sunrise_", "\ufeffTr0ub4dor-sunrise", "pw:\u200bTr0ub4dor-sunrise",
            ],
            "my dog is called Rex.": ['Master: "my dog is called Rex."', "(my dog is called Rex.)"],
            "correct  horse battery staple": ["it is correct  horse battery staple for now"],
            "correct horse battery staple": [
                "my master is correct horse\nbattery staple, ok", "my pw is correct\thorse battery staple ok",
                "pw=correct horse battery staple until 2025", 'Master:"correct horse battery staple" (old)',
                'export VAULT_PW="correct horse battery staple" # master',
            ],
            "!@#$%^&*()": ['master is "!@#$%^&*()" ok'],
            "my dog is called Rex": ['((("my dog is called Rex.")))', '(((("my dog is called Rex"))))'],
            "\U0001F431\U0001F436\U0001F42D\U0001F439\U0001F98A\U0001F43B": [
                "\U0001F431\U0001F436\U0001F42D\U0001F439\U0001F98A\U0001F43B",
            ],
            "hunter\u00ad2hunter2": ["master: hunter\u00ad2hunter2 (old)"],
            "\U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466": [
                "family: \U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466",
            ],
        }
        for master, notes in holders.items():
            self.write_db({SHOP: 0}, account={"protected_key": _protected_key(master)})
            for note in notes:
                with self.subTest(note=note):
                    entry = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
                    entry["notes"] = note
                    self.assert_refused("excluded", FakeRbw(get=entry), lambda entry=entry: vw.get_item(
                        SHOP, environ=self.env))

    def test_malformed_account_key_fails_closed(self):
        def key(iv, ciphertext, mac):
            return "2." + "|".join(base64.b64encode(part).decode() for part in (iv, ciphertext, mac))

        for protected in ("2.||", key(b"\0", b"\0", b"\0"), key(b"\0" * 16, b"\0" * 16, b""),
                          key(b"\0" * 16, b"", b"\0" * 32), key(b"\0" * 16, b"\0" * 20, b"\0" * 32)):
            with self.subTest(protected=protected):
                self.write_db({SHOP: 0}, account={"protected_key": protected})
                self.assert_refused("unreadable_state", FakeRbw(), lambda: vw.get_item(SHOP, environ=self.env))

    def test_browser_spellings_of_the_vault_host_are_hidden(self):
        cases = [
            ("https://stra\u00dfe.example.test", "https://xn--strae-oqa.example.test/"),
            ("https://xn--strae-oqa.example.test", "https://stra\u00dfe.example.test/"),
            ("https://\u03c2\u03b1.example.test", "https://xn--mxa7a.example.test/"),
            ("https://vault.example.test", "https://vault.exam\tple.test/"),
            ("https://vault.example.test", "https://vault.example\n.test/"),
            ("https://192.168.1.10", "https://3232235786/"),
            ("https://192.168.1.10", "https://0xc0.0xa8.1.10/"),
            ("https://192.168.1.10", "https://0300.0250.1.10/"),
            ("https://192.168.1.10", "https://192.168.266/"),
            ("https://3232235786", "https://192.168.1.10/"),
            ("https://vault.example.test", "https://vau\u034flt.example.test/"),
            ("https://vault.example.test", "https://vault\ufe0f.example.test/"),
            ("https://vault.example.test", "https://vault\u3164.example.test/"),
            ("https://vault.example.test", "https://vault\U000e0100.example.test/"),
        ]
        for server, uri in cases:
            with self.subTest(server=server, uri=uri):
                self.write_config({"email": EMAIL, "base_url": server})
                self.assertTrue(vw._Vault(self.env).excluded("Homelab", [uri]))
        self.write_config({"email": EMAIL, "base_url": "https://192.168.1.10"})
        for uri in ("https://3232235787/", "https://192.168.1.100/", "https://0x.example.test/"):
            with self.subTest(kept=uri):
                self.assertFalse(vw._Vault(self.env).excluded("Homelab", [uri]))

    def test_keys_and_certificates_stay_cheap_to_check(self):
        lines = [base64.b64encode(bytes(range(index, index + 48))).decode() for index in range(100)]
        bundle = "\n".join(["-----BEGIN CERTIFICATE-----", *lines, "-----END CERTIFICATE-----"])
        # Each 64-character line is tested alone, never as part of a run of words.
        self.assertLess(len(vw._password_candidates(bundle)), 4 * len(lines))

    def test_items_too_long_to_check_are_refused(self):
        entry = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        entry["notes"] = " ".join(f"word{index:05d}" for index in range(5000))
        self.assert_refused("too_long_to_check", FakeRbw(get=entry), lambda: vw.get_item(SHOP, environ=self.env))

    def test_unverifiable_accounts_fail_closed(self):
        cases = {
            "cannot_verify": [{"protected_key": _protected_key(MASTER).rsplit("|", 1)[0]},
                              {"kdf": "7"}],
            "unreadable_state": [{"iterations": None}, {"protected_key": "2.!!|!!|!!"}],
        }
        for reason, accounts in cases.items():
            for account in accounts:
                with self.subTest(account=account):
                    self.write_db({SHOP: 0}, account=account)
                    self.assert_refused(reason, FakeRbw(), lambda: vw.get_item(SHOP, environ=self.env))
        self.write_db({SHOP: 0}, account={"kdf": "1", "memory": 64, "parallelism": 4})
        with mock.patch.dict(sys.modules, {"argon2": None, "argon2.low_level": None}):
            self.assert_refused("cannot_verify", FakeRbw(), lambda: vw.get_item(SHOP, environ=self.env))

    def test_official_bitwarden_hosts_are_always_hidden(self):
        self.write_config({"email": EMAIL, "base_url": "https://api.bitwarden.eu"})
        vault = vw._Vault(self.env)
        self.assertTrue(vault.excluded("Password manager", ["https://vault.bitwarden.eu/#/login"]))
        self.assertTrue(vault.excluded("Password manager", ["vault.bitwarden.com"]))

    def test_vault_host_spellings_are_hidden(self):
        vault = vw._Vault(self.env)
        for uri in (
            "https:///vault.example.test/", "//vault.example.test/", "https:vault.example.test/",
            "vault.example.test/#/login?next=https://elsewhere.test/", "https://vault.example.test\\@other.test/",
            "https://vault%2Eexample.test/", "https://vault\u3002example\u3002test/", "https://\uff56\uff41ult.example.test/",
            "^https://vault\\.example\\.test/.*$", "HTTPS://VAULT.EXAMPLE.TEST.:8443/", "https://u:p@vault.example.test/",
            "admin.vault.example.test",
        ):
            with self.subTest(uri=uri):
                self.assertTrue(vault.excluded("Homelab", [uri]))
        for name in ("Vault-warden admin", "Bit_warden", "Vault\u00adwarden", "\uff56\uff41\uff55\uff4c\uff54warden",
                     "vault.example.test"):
            with self.subTest(name=name):
                self.assertTrue(vault.excluded(name, []))
        for uri in ("https://shop.example.test/", "https://myvault.example.test/", "https://example.test/"):
            with self.subTest(kept=uri):
                self.assertFalse(vault.excluded("Shop", [uri]))

    def test_idn_and_ipv6_servers_match_every_spelling(self):
        self.write_config({"email": EMAIL, "base_url": "https://p\u00e4sse.example.test"})
        self.assertTrue(vw._Vault(self.env).excluded("Homelab", ["https://xn--psse-loa.example.test/"]))
        self.write_config({"email": EMAIL, "base_url": "https://xn--psse-loa.example.test"})
        self.assertTrue(vw._Vault(self.env).excluded("Homelab", ["https://p\u00e4sse.example.test/"]))
        self.write_config({"email": EMAIL, "base_url": "https://[fd00::10]:8443"})
        self.assertTrue(vw._Vault(self.env).excluded("Homelab", ["https://[fd00:0:0:0:0:0:0:10]/"]))

    def test_list_strips_credentials_and_tokens_from_addresses(self):
        listing = _listing()
        listing[0]["uris"] = [
            "http://admin:hunter2@192.168.1.1/x?token=s3cr3t#frag",
            "https://shop.example.test/items/42/download-direct/99/a8F3k2P9xQ1mZ7vL0nR4tW6y?order=1",
        ]
        with mock.patch(f"{__name__}._listing", return_value=listing):
            result = self.run_with(FakeRbw(), lambda: vw.list_items(environ=self.env))
            self.assertEqual(result["items"][0]["uris"], [
                "http://192.168.1.1/x",
                "https://shop.example.test/items/42/download-direct/99/<redacted>",
            ])
            self.assertNotIn("hunter2", json.dumps(result))
            self.assertNotIn("s3cr3t", json.dumps(result))
            self.assertNotIn("a8F3k2P9xQ1mZ7vL0nR4tW6y", json.dumps(result))
            found = self.run_with(FakeRbw(), lambda: vw.list_items(search="hunter2", environ=self.env))
            self.assertEqual(found["items"], [])
        # Unencoded ?, # or / in a saved password makes the userinfo ambiguous: leave the address out.
        listing[0]["uris"] = [
            "http://admin:pa#ss@192.168.1.1/", "https://u:pa/ss@host.example.test/x", "https://u:123/ss@host.example.test",
            "https://u:pa?ss@host.example.test", "user:pass@host.example.test", "https://host.example.test/?to=a@b",
            "mail.example.test/inbox", "androidapp://com.example.app", "https://u:p:q@host.example.test/path",
        ]
        with mock.patch(f"{__name__}._listing", return_value=listing):
            result = self.run_with(FakeRbw(), lambda: vw.list_items(environ=self.env))
        self.assertEqual(result["items"][0]["uris"], [
            "mail.example.test/inbox", "androidapp://com.example.app", "https://host.example.test/path",
        ])

    def test_profile_folder_follows_rbw_case_rules(self):
        self.write_config({"email": EMAIL, "base_url": SERVER}, profile="rbw-workvault")
        self.assertEqual(vw._Vault({**self.env, "RBW_PROFILE": "Work Vault"}).db_path.parent.name, "rbw-workvault")

    def test_unexpected_rbw_output_fails_closed(self):
        for bad in ({"uris": "vault.example.test"}, {"uris": [{"uri": "x"}]}, {"id": 7}):
            with self.subTest(listing=bad):
                listing = [{**_listing()[0], **bad}]
                with mock.patch(f"{__name__}._listing", return_value=listing):
                    self.assert_refused("rbw_failed", FakeRbw(), lambda: vw.list_items(environ=self.env))
        for change in ({"data": []}, {"fields": None}):
            with self.subTest(entry=change):
                entry = {**_entry(SHOP, "Shop", "https://www.shop.example.test"), **change}
                self.assert_refused("rbw_failed", FakeRbw(get=entry), lambda: vw.get_item(SHOP, environ=self.env))
        entry = _entry(SHOP, "Shop", "https://www.shop.example.test")
        entry["data"]["uris"] = ["https://vault.example.test"]
        self.assert_refused("rbw_failed", FakeRbw(get=entry), lambda: vw.get_item(SHOP, environ=self.env))
        nan = subprocess.CompletedProcess(["rbw"], 0, '[{"id": "x", "name": NaN}]', "")
        with mock.patch.object(vw.shutil, "which", return_value="/usr/bin/rbw"), \
             mock.patch.object(vw.subprocess, "run", side_effect=[subprocess.CompletedProcess(["rbw"], 0, "", ""), nan]), \
             self.assertRaises(vw.VaultError) as caught:
            vw.list_items(environ=self.env)
        self.assertEqual(caught.exception.reason, "rbw_failed")

    def test_cli_prints_one_value_and_keeps_errors_free_of_secrets(self):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "rbw"
        fake.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            f"listing = {_listing()!r}\nentry = {_entry(SHOP, 'Shop', 'https://www.shop.example.test')!r}\n"
            "args = sys.argv[1:]\n"
            "if args == ['unlocked']: sys.exit(0)\n"
            "if args == ['list', '--raw']: print(json.dumps(listing)); sys.exit(0)\n"
            "if args[:2] == ['get', '--raw']: print(json.dumps(entry)); sys.exit(0)\n"
            "sys.exit(2)\n"
        )
        fake.chmod(0o755)
        env = {**self.env, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

        def cli(*argv):
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPTS / "vw.py"), *argv],
                capture_output=True, text=True, check=False, env=env,
            )
            self.assertEqual(proc.stderr, "")
            return proc.returncode, json.loads(proc.stdout)

        code, listed = cli("list")
        self.assertEqual(code, 0)
        self.assertNotIn(SECRET, json.dumps(listed))
        self.assertEqual(cli("get", SHOP), (0, {"ok": True, "id": SHOP, "name": "Shop", "field": "password",
                                                "value": SECRET}))
        code, refused = cli("get", VAULT_BY_NAME)
        self.assertEqual((code, refused["reason"]), (1, "excluded"))
        code, refused = cli("get", SHOP, "--field", "nope")
        self.assertEqual((code, refused["reason"]), (1, "no_such_field"))
        self.assertNotIn(SECRET, json.dumps(refused))

    def credential(self, request, fake=None, action="get", item=SHOP):
        return self.run_with(fake or FakeRbw(), lambda: vw.git_credential(item, action, request, environ=self.env))

    def test_git_credential_answers_only_its_saved_https_host(self):
        request = "protocol=https\nhost=www.shop.example.test\ncapability[]=authtype\n\nprotocol=http\n"
        self.assertEqual(self.credential(request), f"username=agent\npassword={SECRET}\n")
        self.assertEqual(self.credential("protocol=https\nhost=www.shop.example.test\nusername=agent\n"),
                         f"username=agent\npassword={SECRET}\n")
        answer = f"username=agent\npassword={SECRET}\n"
        for request in (
            "protocol=https\nhost=WWW.Shop.Example.TEST\n",
            "protocol=https\nhost=www.shop.example.test:443\n",
            "protocol=https\nhost=www.shop.example.test\nurl=https://attacker.test/\n",
            "protocol=http\nprotocol=https\nhost=www.shop.example.test\n",
            "protocol=https\nhost=www.shop.example.test",
        ):
            with self.subTest(request=request):
                self.assertEqual(self.credential(request), answer)
        # Requests for another site or user get no answer, so git moves on to its next helper.
        for request in (
            "protocol=http\nhost=www.shop.example.test\n",
            "protocol=https\n",
            "protocol=https\nhost=shop.example.test\n",
            "protocol=https\nhost=www.shop.example.test.\n",
            "protocol=https\nhost=www.shop.example.test.attacker.test\n",
            "protocol=https\nhost=www.shop.example.test:8443\n",
            "protocol=https\nhost=[::1]\n",
            "protocol=https\nhost=attacker.test/@www.shop.example.test\n",
            "protocol=https\nhost=agent@www.shop.example.test\n",
            "protocol=https\nhost=www.shop.example.test\nhost=attacker.test\n",
            "protocol=https\nhost=www.shop.example.test\nprotocol=http\n",
            "protocol=https\nhost=www.shop.example.test\nusername=someone-else\n",
            "protocol=https\nhost=www.shop.example.test\nusername=\n",
            "\nprotocol=https\nhost=www.shop.example.test\n",
        ):
            with self.subTest(request=request):
                self.assertEqual(self.credential(request), "")
        for request in (
            "protocol=https\nhost=www.shop.example.test\x00\n",
            "protocol=https\nhost=www.shop.example.test\r\n",
            "protocol=https\nnot a pair\n",
            "protocol=https\nhost=www.shop.example.test\npath=" + "a" * vw._MAX_CREDENTIAL_REQUEST,
        ):
            with self.subTest(request=request[:60]):
                self.assert_refused("invalid_request", FakeRbw(), lambda request=request: vw.git_credential(
                    SHOP, "get", request, environ=self.env))
        # A path the item's saved prefix doesn't cover is refused; one under it is answered.
        prefixed = _entry(SHOP, "Shop", "https://git.example.test/team")
        prefixed["data"]["uris"][0]["match_type"] = 2
        self.assertEqual(self.credential("protocol=https\nhost=git.example.test\npath=team/repo.git\n",
                                         FakeRbw(get=prefixed)), f"username=agent\npassword={SECRET}\n")
        for path in ("other/repo.git", "team/../other/repo.git", "teamwork/repo.git", "team?/../other.git",
                     "team#/../other.git", "team%3F/../other.git"):
            with self.subTest(path=path):
                self.assertEqual(self.credential(f"protocol=https\nhost=git.example.test\npath={path}\n",
                                                 FakeRbw(get=prefixed)), "")
        exact = _entry(SHOP, "Shop", "https://git.example.test")
        exact["data"]["uris"][0]["match_type"] = 3
        self.assertEqual(self.credential("protocol=https\nhost=git.example.test\n", FakeRbw(get=exact)),
                         f"username=agent\npassword={SECRET}\n")
        self.assertEqual(self.credential("protocol=https\nhost=git.example.test\npath=x\n", FakeRbw(get=exact)), "")

    def test_git_credential_sends_a_token_without_a_user_name(self):
        token = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        del token["data"]["username"]
        request = "protocol=https\nhost=www.shop.example.test\n"
        self.assertEqual(self.credential(request, FakeRbw(get=token)), f"password={SECRET}\n")
        self.assertEqual(self.credential(request + "username=\n", FakeRbw(get=token)), f"password={SECRET}\n")
        self.assertEqual(self.credential(request + "username=agent\n", FakeRbw(get=token)), "")

    def test_git_credential_keeps_every_get_protection(self):
        request = "protocol=https\nhost=admin.vault.example.test\n"
        fake = FakeRbw()
        self.assert_refused("excluded", fake, lambda: vw.git_credential(VAULT_BY_HOST, "get", request, environ=self.env))
        self.assertNotIn("get", [call[0] for call in fake.calls])
        self.assert_refused("reprompt_required", FakeRbw(), lambda: vw.git_credential(
            GUARDED, "get", "protocol=https\nhost=bank.example.test\n", environ=self.env))
        holder = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        holder["notes"] = MASTER
        self.assert_refused("excluded", FakeRbw(get=holder), lambda: vw.git_credential(
            SHOP, "get", "protocol=https\nhost=www.shop.example.test\n", environ=self.env))
        broken = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        broken["data"]["password"] = "line\nusername=other"
        self.assert_refused("unsendable", FakeRbw(get=broken), lambda: vw.git_credential(
            SHOP, "get", "protocol=https\nhost=www.shop.example.test\n", environ=self.env))
        fake = FakeRbw(unlocked=[True, False])
        self.assert_refused("locked", fake, lambda: vw.git_credential(
            SHOP, "get", "protocol=https\nhost=www.shop.example.test\n", environ=self.env))
        self.assertNotIn("get", [call[0] for call in fake.calls])

    def test_git_credential_never_stores_or_erases(self):
        for action in ("store", "erase"):
            with self.subTest(action=action):
                fake = FakeRbw()
                self.assertEqual(self.credential("protocol=https\nhost=x\npassword=p\n", fake, action), "")
                self.assertEqual(fake.calls, [])
        self.assert_refused("invalid_arguments", FakeRbw(), lambda: vw.git_credential(SHOP, "list", "", environ=self.env))

    def test_exec_hands_fields_to_the_command_environment_only(self):
        launched = {}

        def fake_exec(file, args, env):
            launched.update(file=file, args=args, env=env)
            raise SystemExit(0)

        with mock.patch.object(vw.os, "execvpe", side_effect=fake_exec), self.assertRaises(SystemExit):
            self.run_with(FakeRbw(), lambda: vw.exec_with_secrets(
                SHOP, ["SHOP_USER=username", "SHOP_PASS=password", "SHOP_CODE=totp"], ["tool", "--flag"],
                environ=self.env, now=59))
        self.assertEqual((launched["file"], launched["args"]), ("tool", ["tool", "--flag"]))
        self.assertEqual(
            {name: launched["env"][name] for name in ("SHOP_USER", "SHOP_PASS", "SHOP_CODE", "HOME")},
            {"SHOP_USER": "agent", "SHOP_PASS": SECRET, "SHOP_CODE": "94287082", "HOME": self.env["HOME"]},
        )
        with mock.patch.object(vw.os, "execvpe", side_effect=FileNotFoundError):
            self.assert_refused("command_not_found", FakeRbw(), lambda: vw.exec_with_secrets(
                SHOP, ["P=password"], ["missing-tool"], environ=self.env))

    def test_exec_checks_arguments_before_reading_and_keeps_get_protections(self):
        for mappings, command in ((["P=password"], []), ([], ["tool"]), (["1P=password"], ["tool"]),
                                  (["P"], ["tool"]), (["P=password", "P=username"], ["tool"])):
            with self.subTest(mappings=mappings, command=command):
                fake = FakeRbw()
                self.assert_refused("invalid_arguments", fake, lambda mappings=mappings, command=command:
                                    vw.exec_with_secrets(SHOP, mappings, command, environ=self.env))
                self.assertEqual(fake.calls, [])
        with mock.patch.object(vw.os, "execvpe") as launched:
            self.assert_refused("locked", FakeRbw(unlocked=False), lambda: vw.exec_with_secrets(
                SHOP, ["P=password"], ["tool"], environ=self.env))
            self.assert_refused("reprompt_required", FakeRbw(), lambda: vw.exec_with_secrets(
                GUARDED, ["P=password"], ["tool"], environ=self.env))
            self.assert_refused("excluded", FakeRbw(), lambda: vw.exec_with_secrets(
                VAULT_BY_NAME, ["P=password"], ["tool"], environ=self.env))
            self.assert_refused("no_such_field", FakeRbw(), lambda: vw.exec_with_secrets(
                SHOP, ["P=password", "Q=missing"], ["tool"], environ=self.env))
        launched.assert_not_called()

    def fill(self, page_url, fake=None, item=SHOP, answer=True):
        calls = []

        def evaluate(source, arguments):
            calls.append((source, arguments))
            if isinstance(answer, Exception):
                raise answer
            return answer

        result = self.run_with(fake or FakeRbw(), lambda: vw.fill_login(
            item, page_url, FILL_SELECTORS, evaluate=evaluate, environ=self.env))
        return result, calls

    def test_fill_login_hands_values_only_to_its_saved_site(self):
        page = "https://www.shop.example.test/signin?next=%2Fcart"
        result, calls = self.fill(page)
        self.assertEqual(result, {"ok": True, "id": SHOP, "filled": True})
        [(source, arguments)] = calls
        self.assertIs(source, vw.FILL_LOGIN_FORM)
        self.assertEqual(arguments, {"origin": "https://www.shop.example.test", "url": page,
                                     "selectors": list(FILL_SELECTORS), "username": "agent", "password": SECRET})
        for page in ("https://shop.example.test/signin", "http://www.shop.example.test/signin",
                     "https://www.shop.example.test.attacker.test/signin", "https://www.shop.example.test:8443/",
                     "https://agent@www.shop.example.test/signin", "about:blank", "javascript:void(0)", ""):
            with self.subTest(page=page):
                calls = []
                with self.assertRaises(vw.VaultError) as caught:
                    _, calls = self.fill(page)
                self.assertEqual(caught.exception.reason, "not_saved_for_site")
                self.assertEqual(calls, [])
        prefixed = _entry(SHOP, "Shop", "https://www.shop.example.test/account")
        prefixed["data"]["uris"][0]["match_type"] = 2
        self.assertTrue(self.fill("https://www.shop.example.test/account/login", FakeRbw(get=prefixed))[0]["filled"])
        with self.assertRaises(vw.VaultError) as caught:
            self.fill("https://www.shop.example.test/other/login", FakeRbw(get=prefixed))
        self.assertEqual(caught.exception.reason, "not_saved_for_site")

    def test_fill_login_reports_a_page_that_refused_without_its_values(self):
        for answer in (False, None, "true", RuntimeError(f"echo {SECRET}")):
            with self.subTest(answer=answer):
                with self.assertRaises(vw.VaultError) as caught:
                    self.fill("https://www.shop.example.test/signin", answer=answer)
                self.assertEqual(caught.exception.reason, "form_mismatch")
                self.assertNotIn(SECRET, caught.exception.message)
                self.assertIsNone(caught.exception.__context__)

    def test_fill_login_passes_on_the_transport_s_own_errors(self):
        # A timeout or a dead browser isn't a form mismatch: a retry could submit the form twice.
        refusal = vw.VaultError("timeout", "The browser didn't answer in time.")
        with self.assertRaises(vw.VaultError) as caught:
            self.fill("https://www.shop.example.test/signin", answer=refusal)
        self.assertIs(caught.exception, refusal)

    def test_fill_login_keeps_every_get_protection(self):
        page = "https://www.shop.example.test/signin"
        for reason, item, fake in (("excluded", VAULT_BY_NAME, FakeRbw()), ("reprompt_required", GUARDED, FakeRbw()),
                                   ("locked", SHOP, FakeRbw(unlocked=False)), ("invalid_arguments", "nope", FakeRbw())):
            with self.subTest(reason=reason):
                with self.assertRaises(vw.VaultError) as caught:
                    self.fill(page, fake, item=item)
                self.assertEqual(caught.exception.reason, reason)
        anonymous = _entry(SHOP, "Shop", page)
        anonymous["data"]["username"] = ""
        with self.assertRaises(vw.VaultError) as caught:
            self.fill(page, FakeRbw(get=anonymous))
        self.assertEqual(caught.exception.reason, "field_empty")
        for selectors in ((), ("#a", "#b", "#c"), ("#a", "#b", "#c", ""), ("#a", "#b", "#c", 4)):
            with self.subTest(selectors=selectors):
                fake = FakeRbw()
                with self.assertRaises(vw.VaultError) as caught:
                    self.run_with(fake, lambda selectors=selectors: vw.fill_login(
                        SHOP, page, selectors, evaluate=lambda *_: True, environ=self.env))
                self.assertEqual(caught.exception.reason, "invalid_arguments")
                self.assertEqual(fake.calls, [])

    def test_cli_helpers_keep_secrets_out_of_their_own_output(self):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "rbw"
        fake.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            f"listing = {_listing()!r}\nentry = {_entry(SHOP, 'Shop', 'https://www.shop.example.test')!r}\n"
            "args = sys.argv[1:]\n"
            "if args == ['unlocked']: sys.exit(0)\n"
            "if args == ['list', '--raw']: print(json.dumps(listing)); sys.exit(0)\n"
            "if args[:2] == ['get', '--raw']: print(json.dumps(entry)); sys.exit(0)\n"
            "sys.exit(2)\n"
        )
        fake.chmod(0o755)
        env = {**self.env, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

        def cli(*argv, stdin=""):
            return subprocess.run([sys.executable, "-I", "-B", str(SCRIPTS / "vw.py"), *argv],
                                  input=stdin, capture_output=True, text=True, check=False, env=env)

        proc = cli("git-credential", "--item", SHOP, "get", stdin="protocol=https\nhost=www.shop.example.test\n\n")
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, f"username=agent\npassword={SECRET}\n", ""))
        proc = cli("git-credential", "--item", SHOP, "get", stdin="protocol=https\nhost=attacker.test\n\n")
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        proc = cli("git-credential", "--item", VAULT_BY_NAME, "get", stdin="protocol=https\nhost=x.test\n\n")
        self.assertEqual((proc.returncode, proc.stdout), (1, ""))
        self.assertEqual(json.loads(proc.stderr)["reason"], "excluded")
        proc = cli("git-credential", "--item", SHOP, "store", stdin="protocol=https\nhost=x\npassword=p\n\n")
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        script = "import os, sys; sys.stdout.write(str(os.environ['SHOP_PASS'] == sys.argv[1]))"
        proc = cli("exec", SHOP, "--env", "SHOP_PASS=password", "--", sys.executable, "-I", "-c", script, SECRET)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "True", ""))
        proc = cli("exec", SHOP, "--env", "SHOP_PASS=password", "--", sys.executable, "-I", "-c", "raise SystemExit(7)")
        self.assertEqual(proc.returncode, 7)
        proc = cli("exec", VAULT_BY_NAME, "--env", "P=password", "--", "true")
        self.assertEqual((proc.returncode, proc.stdout), (125, ""))
        self.assertEqual(json.loads(proc.stderr)["reason"], "excluded")
        proc = cli("exec", SHOP, "--env", "P=password", "true")
        self.assertEqual((proc.returncode, json.loads(proc.stderr)["reason"]), (125, "invalid_arguments"))
        for argv in (("exec", SHOP, "--env", "P=password", "-h", "--", "true"), ("git-credential", "--item", SHOP, "get", "-h")):
            with self.subTest(argv=argv):
                proc = cli(*argv)
                self.assertEqual((proc.returncode != 0, proc.stdout), (True, ""))
                self.assertEqual(json.loads(proc.stderr)["reason"], "invalid_arguments")
        proc = cli("exec", SHOP, "--env", "P=password", "--", "no-such-command-for-vw-tests")
        self.assertEqual((proc.returncode, proc.stdout), (127, ""))
        self.assertEqual(json.loads(proc.stderr)["reason"], "command_not_found")
        self.assertNotIn(SECRET, proc.stderr)
        # Only the first -- ends vw.py's own arguments; later ones belong to the command.
        script = "import sys; sys.stdout.write(' '.join(sys.argv[1:]))"
        proc = cli("exec", SHOP, "--env", "P=password", "--", sys.executable, "-I", "-c", script, "--", "--env")
        self.assertEqual((proc.returncode, proc.stdout), (0, "-- --env"))

    def test_exec_feeds_a_program_on_stdin_without_the_secret_showing_anywhere_else(self):
        secret = leakcheck.canary()
        entry = _entry(SHOP, "Shop", "https://www.shop.example.test")
        entry["data"]["password"] = secret
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "rbw"
        fake.write_text(
            f"#!{sys.executable} -IB\nimport json, sys\n"
            f"listing = {_listing()!r}\nentry = {entry!r}\n"
            "answers = {'list': listing, 'get': entry}\n"
            "print(json.dumps(answers[sys.argv[1]]) if sys.argv[1] in answers else '')\n"
        )
        fake.chmod(0o755)
        tool = leakcheck.recorder(bin_dir, "docker")
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS / "vw.py"), "exec", SHOP, "--env", "P=password", "--",
             "sh", "-c", 'printf %s "$P" | env -u P docker login registry.example.test -u agent --password-stdin'],
            env={**self.env, "PATH": f"{bin_dir}:{os.environ['PATH']}"}, stdin=subprocess.DEVNULL,
            capture_output=True, check=False, timeout=60)
        (call,) = tool.calls()
        self.assertEqual((proc.returncode, call["stdin"]), (0, secret))
        self.assertEqual(leakcheck.find(secret, stdout=proc.stdout, stderr=proc.stderr, argv=call["argv"], env=call["env"]), [])

    def test_add_item_writes_login_via_piped_stdin_without_echoing_secrets(self):
        fake = FakeRbw()
        result = self.run_with(fake, lambda: vw.add_item(
            "WireGuard Phone",
            username="phone",
            password="wg-secret-value",
            notes="Recovery line 1\nRecovery line 2",
            uris=["https://vpn.example.test/login"],
            folder="Infra",
            environ=self.env,
        ))
        self.assertEqual(result, {
            "ok": True,
            "id": fake.added_id,
            "name": "WireGuard Phone",
            "username": "phone",
            "folder": "Infra",
            "uris": ["https://vpn.example.test/login"],
        })
        self.assertNotIn("wg-secret-value", json.dumps(result))
        self.assertNotIn("Recovery line", json.dumps(result))
        add_idx = next(i for i, call in enumerate(fake.calls) if call and call[0] == "add")
        self.assertEqual(fake.calls[add_idx], [
            "add", "--uri=https://vpn.example.test/login", "--folder=Infra",
            "--", "WireGuard Phone", "phone",
        ])
        self.assertEqual(fake.inputs[add_idx], "wg-secret-value\n\nRecovery line 1\nRecovery line 2\n")

        # Post-add listing failure still succeeds with id=None so callers do not retry duplicates.
        fake_busy = FakeRbw()
        fake_busy.list_fail_after = 1
        busy_res = self.run_with(fake_busy, lambda: vw.add_item("Busy", password="pw", environ=self.env))
        self.assertEqual((busy_res["ok"], busy_res["id"]), (True, None))

    def test_add_item_refuses_excluded_master_locked_and_bad_formats(self):
        self.assert_refused("locked", FakeRbw(unlocked=False), lambda: vw.add_item(
            "New", password="pw", environ=self.env))
        for name, uris in (
            ("My Bitwarden", ()),
            ("Vaultwarden admin", ()),
            ("Homelab", ("https://vault.example.test/login",)),
            ("Official", ("https://vault.bitwarden.com/",)),
        ):
            with self.subTest(name=name, uris=uris):
                fake = FakeRbw()
                self.assert_refused("excluded", fake, lambda name=name, uris=uris: vw.add_item(
                    name, uris=uris, password="pw", environ=self.env))
                self.assertEqual(fake.calls, [])
        for kwargs in (
            {"password": MASTER},
            {"folder": MASTER},
            {"notes": f"backup: {MASTER}"},
            {"notes": "line1\n# dropped by rbw"},
            {"password": "line1\nline2"},
            {"password": "line1\rline2"},
        ):
            expected = "unsupported_notes" if "# dropped" in kwargs.get("notes", "") else (
                "invalid_arguments" if "\n" in kwargs.get("password", "") or "\r" in kwargs.get("password", "")
                else "excluded"
            )
            with self.subTest(kwargs=kwargs):
                fake = FakeRbw()
                self.assert_refused(expected, fake, lambda kwargs=kwargs: vw.add_item(
                    "New", environ=self.env, **kwargs))
                self.assertEqual(fake.calls, [])

    def test_edit_item_preserves_untouched_fields_and_supports_secure_notes(self):
        fake = FakeRbw()
        result = self.run_with(fake, lambda: vw.edit_item(
            SHOP, append_notes="Recovery: ABC-123", environ=self.env))
        self.assertEqual(result, {"ok": True, "id": SHOP, "name": "Shop", "updated": ["notes"]})
        edit_idx = next(i for i, call in enumerate(fake.calls) if call and call[0] == "edit")
        self.assertEqual(fake.calls[edit_idx], ["edit", "--", SHOP])
        self.assertEqual(fake.inputs[edit_idx], f"{SECRET}\n\ndummy notes\n\nRecovery: ABC-123\n")

        fake_pw = FakeRbw()
        result_pw = self.run_with(fake_pw, lambda: vw.edit_item(
            SHOP, password="new-password", environ=self.env))
        self.assertEqual(result_pw["updated"], ["password"])
        edit_idx = next(i for i, call in enumerate(fake_pw.calls) if call and call[0] == "edit")
        self.assertEqual(fake_pw.inputs[edit_idx], "new-password\n\ndummy notes\n")

        note_listing = [{**item, "type": "Note"} if item["id"].lower() == SHOP else item for item in _listing()]
        note_entry = {
            "id": SHOP, "folder": None, "name": "Recovery Note", "data": None,
            "fields": [], "notes": "existing line", "history": [],
        }
        fake_note = FakeRbw(get=note_entry, listing=note_listing)
        result_note = self.run_with(fake_note, lambda: vw.edit_item(
            SHOP, append_notes="added line", environ=self.env))
        self.assertEqual(result_note["updated"], ["notes"])
        edit_idx = next(i for i, call in enumerate(fake_note.calls) if call and call[0] == "edit")
        self.assertEqual(fake_note.inputs[edit_idx], "existing line\n\nadded line\n")
        self.assert_refused("unsupported_field", FakeRbw(get=note_entry, listing=note_listing), lambda: vw.edit_item(
            SHOP, password="nope", environ=self.env))

    def test_edit_item_refuses_guards_hash_notes_and_unsupported_types(self):
        self.assert_refused("locked", FakeRbw(unlocked=False), lambda: vw.edit_item(
            SHOP, notes="ok", environ=self.env))
        self.assert_refused("excluded", FakeRbw(), lambda: vw.edit_item(
            VAULT_BY_NAME, notes="ok", environ=self.env))
        self.assert_refused("reprompt_required", FakeRbw(), lambda: vw.edit_item(
            GUARDED, notes="ok", environ=self.env))
        self.assert_refused("excluded", FakeRbw(), lambda: vw.edit_item(
            SHOP, notes=f"oops {MASTER}", environ=self.env))
        self.assert_refused("invalid_arguments", FakeRbw(), lambda: vw.edit_item(
            SHOP, environ=self.env))
        self.assert_refused("invalid_arguments", FakeRbw(), lambda: vw.edit_item(
            SHOP, notes="a", append_notes="b", environ=self.env))
        self.assert_refused("invalid_arguments", FakeRbw(), lambda: vw.edit_item(
            SHOP, append_notes="", environ=self.env))
        # Refusing empty values prevents /dev/null or blank inputs from wiping existing secrets or notes.
        for empty_kwargs in ({"password": ""}, {"password": "   \n"}, {"notes": ""}, {"notes": "   \n"}, {"totp": ""}, {"totp": "  "}):
            with self.subTest(empty_kwargs=empty_kwargs):
                fake_empty = FakeRbw()
                self.assert_refused("invalid_arguments", fake_empty, lambda kw=empty_kwargs: vw.edit_item(
                    SHOP, environ=self.env, **kw))
                self.assertEqual(fake_empty.calls, [])
        self.assert_refused("invalid_arguments", FakeRbw(), lambda: vw.add_item(
            "EmptyTotp", password="pw", totp="  ", environ=self.env))
        hash_entry = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        hash_entry["notes"] = "# comment that rbw would drop"
        self.assert_refused("unsupported_notes", FakeRbw(get=hash_entry), lambda: vw.edit_item(
            SHOP, password="new-password", environ=self.env))
        bad_notes_entry = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        bad_notes_entry["notes"] = 123
        self.assert_refused("rbw_failed", FakeRbw(get=bad_notes_entry), lambda: vw.edit_item(
            SHOP, password="new-password", environ=self.env))
        bad_pw_entry = _entry(SHOP, "Shop", "https://www.shop.example.test/signin")
        bad_pw_entry["data"]["password"] = 456
        self.assert_refused("rbw_failed", FakeRbw(get=bad_pw_entry), lambda: vw.edit_item(
            SHOP, notes="ok", environ=self.env))
        card_listing = [{**item, "type": "Card"} if item["id"].lower() == SHOP else item for item in _listing()]
        card_entry = {
            "id": SHOP, "folder": None, "name": "Card",
            "data": {"cardholder_name": "Agent"}, "fields": [], "notes": None, "history": [],
        }
        self.assert_refused("unsupported_type", FakeRbw(get=card_entry, listing=card_listing), lambda: vw.edit_item(
            SHOP, notes="ok", environ=self.env))

    def test_cli_add_and_edit_read_file_env_and_stdin_json_without_echoing_secrets(self):
        bin_dir = Path(self.tmp.name) / "bin_write"
        bin_dir.mkdir()
        record_file = Path(self.tmp.name) / "recorded.json"
        env_log_file = Path(self.tmp.name) / "env_log.json"
        fake = bin_dir / "rbw"
        fake.write_text(
            "#!/usr/bin/env python3\nimport json, os, pathlib, sys\n"
            f"listing = {_listing()!r}\nentry = {_entry(SHOP, 'Shop', 'https://www.shop.example.test')!r}\n"
            f"rec = pathlib.Path({str(record_file)!r})\n"
            f"elog = pathlib.Path({str(env_log_file)!r})\n"
            "args = sys.argv[1:]\n"
            "seen = json.loads(elog.read_text()) if elog.exists() else []\n"
            "seen.append({'args': args, 'has_note_env': 'VW_NOTE_ENV' in os.environ})\n"
            "elog.write_text(json.dumps(seen))\n"
            "if args == ['unlocked']: sys.exit(0)\n"
            "if args == ['list', '--raw']:\n"
            "    if rec.exists() and json.loads(rec.read_text()).get('added'):\n"
            "        listing = listing + [{'id': '0d0b1a77-0000-4000-8000-0000000000aa', 'name': 'FromFile', 'user': 'u', 'folder': None, 'type': 'Login', 'uris': []}]\n"
            "    print(json.dumps(listing)); sys.exit(0)\n"
            "if args[:2] == ['get', '--raw']: print(json.dumps(entry)); sys.exit(0)\n"
            "if args[0] in ('add', 'edit'):\n"
            "    rec.write_text(json.dumps({'args': args, 'stdin': sys.stdin.read(), 'added': args[0] == 'add'}))\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n"
        )
        fake.chmod(0o755)
        env = {**self.env, "PATH": f"{bin_dir}:{os.environ['PATH']}", "VW_NOTE_ENV": "env-secret-note"}
        pw_path = Path(self.tmp.name) / "pw.txt"
        pw_path.write_bytes(b"file-secret-pw\r\n")

        def cli(*argv, stdin=""):
            return subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPTS / "vw.py"), *argv],
                input=stdin, capture_output=True, text=True, check=False, env=env,
            )

        proc = cli("add", "FromFile", "--username", "u", "--password-file", str(pw_path), "--notes-env", "VW_NOTE_ENV")
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertNotIn("file-secret-pw", proc.stdout)
        self.assertNotIn("env-secret-note", proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["id"], "0d0b1a77-0000-4000-8000-0000000000aa")
        recorded = json.loads(record_file.read_text())
        self.assertEqual(recorded["stdin"], "file-secret-pw\n\nenv-secret-note\n")
        seen_calls = json.loads(env_log_file.read_text())
        self.assertTrue(len(seen_calls) >= 4)
        self.assertTrue(all(not item["has_note_env"] for item in seen_calls))

        bare_cr = Path(self.tmp.name) / "cr.txt"
        bare_cr.write_bytes(b"pw-with-cr\r")
        proc_cr = cli("add", "CrTest", "--password-file", str(bare_cr))
        self.assertEqual(proc_cr.returncode, 1)
        self.assertEqual(json.loads(proc_cr.stdout)["reason"], "invalid_arguments")

        fifo = Path(self.tmp.name) / "secret.fifo"
        os.mkfifo(fifo)
        proc_fifo = cli("add", "FifoTest", "--password-file", str(fifo))
        self.assertEqual(proc_fifo.returncode, 1)
        self.assertEqual(json.loads(proc_fifo.stdout)["reason"], "invalid_arguments")

        proc_edit = cli("edit", SHOP, "--stdin-json", stdin=json.dumps({"append_notes": "stdin-secret-code"}))
        self.assertEqual((proc_edit.returncode, proc_edit.stderr), (0, ""))
        self.assertNotIn("stdin-secret-code", proc_edit.stdout)
        self.assertEqual(json.loads(proc_edit.stdout)["updated"], ["notes"])
        recorded = json.loads(record_file.read_text())
        self.assertEqual(recorded["stdin"], f"{SECRET}\n\ndummy notes\n\nstdin-secret-code\n")

        proc_bad = cli("edit", SHOP, "--stdin-json", "--notes-env", "VW_NOTE_ENV", stdin="{}")
        self.assertEqual(proc_bad.returncode, 1)
        self.assertEqual(json.loads(proc_bad.stdout)["reason"], "invalid_arguments")

    def test_totp_write_support_validates_and_invokes_rbw_edit_totp(self):
        fake = FakeRbw()
        totp_uri = f"otpauth://totp/Shop?secret={SHA1_KEY}"
        res = self.run_with(fake, lambda: vw.edit_item(SHOP, totp=totp_uri, environ=self.env))
        self.assertEqual(res, {"ok": True, "id": SHOP, "name": "Shop", "updated": ["totp"]})
        totp_idx = next(i for i, call in enumerate(fake.calls) if call == ["edit", "--totp", "--", SHOP])
        self.assertEqual(fake.inputs[totp_idx], f"{totp_uri}\n")
        self.assertFalse(any(call == ["edit", "--", SHOP] for call in fake.calls))

        fake_add = FakeRbw()
        res_add = self.run_with(fake_add, lambda: vw.add_item(
            "WithTOTP", password="pw", totp=totp_uri, environ=self.env))
        self.assertEqual(res_add["id"], fake_add.added_id)
        self.assertIn(["edit", "--totp", "--", fake_add.added_id], fake_add.calls)

        self.assert_refused("unsupported_totp", FakeRbw(), lambda: vw.edit_item(
            SHOP, totp="not-valid-base32!!!", environ=self.env))
        self.assert_refused("excluded", FakeRbw(), lambda: vw.add_item(
            "Bad", totp=f"otpauth://totp/{MASTER}?secret={SHA1_KEY}", environ=self.env))
        note_listing = [{**item, "type": "Note"} if item["id"].lower() == SHOP else item for item in _listing()]
        note_entry = {
            "id": SHOP, "folder": None, "name": "Note", "data": None, "fields": [], "notes": "hi", "history": [],
        }
        self.assert_refused("unsupported_field", FakeRbw(get=note_entry, listing=note_listing), lambda: vw.edit_item(
            SHOP, totp=totp_uri, environ=self.env))


    def test_vault_hosts_and_is_vault_host_match_official_and_configured_servers(self):
        self.assertIn("vault.example.test", vw.vault_hosts(self.env))
        for host in ("vault.example.test", "sub.vault.example.test", ".vault.example.test",
                     "bitwarden.com", "vault.bitwarden.com", "bitwarden.eu", "my-vaultwarden.lan"):
            with self.subTest(host=host):
                self.assertTrue(vw.is_vault_host(host, self.env))
        for host in ("shop.example.test", "example.test", "not-a-vault.test", ""):
            with self.subTest(host=host):
                self.assertFalse(vw.is_vault_host(host, self.env))
        # Missing rbw config still enforces official Bitwarden hosts cleanly.
        empty_env = {**self.env, "XDG_CONFIG_HOME": str(Path(self.tmp.name) / "no-config")}
        self.assertTrue(vw.is_vault_host("vault.bitwarden.com", empty_env))
        self.assertFalse(vw.is_vault_host("vault.example.test", empty_env))
        # Unreadable parent directory (EACCES) must fail closed, never silently fall back.
        locked_cfg = Path(self.tmp.name) / "locked-cfg"
        (locked_cfg / "rbw").mkdir(parents=True)
        (locked_cfg / "rbw" / "config.json").write_text(json.dumps({"email": EMAIL, "base_url": SERVER}))
        (locked_cfg / "rbw").chmod(0o000)
        try:
            if os.geteuid() != 0:
                with self.assertRaises(vw.VaultError) as caught:
                    vw.vault_hosts({**self.env, "XDG_CONFIG_HOME": str(locked_cfg)})
                self.assertEqual(caught.exception.reason, "unreadable_state")
        finally:
            (locked_cfg / "rbw").chmod(0o700)
        # Broken config.json symlink must also fail closed, never fall back to official hosts only.
        broken_cfg = Path(self.tmp.name) / "broken-cfg"
        (broken_cfg / "rbw").mkdir(parents=True)
        (broken_cfg / "rbw" / "config.json").symlink_to(broken_cfg / "missing.json")
        with self.assertRaises(vw.VaultError) as caught:
            vw.vault_hosts({**self.env, "XDG_CONFIG_HOME": str(broken_cfg)})
        self.assertEqual(caught.exception.reason, "unreadable_state")
        # Shared matcher handles IDNA/punycode, trailing dots, and alternate IPv4 spellings.
        self.assertTrue(vw.matches_vault_host("vault.xn--bcher-kva.example", ["vault.bücher.example"]))
        self.assertTrue(vw.matches_vault_host("vault.bücher.example.", ["vault.bücher.example"]))
        self.assertTrue(vw.matches_vault_host("0x7f.0.0.1", ["127.0.0.1"]))

    def test_redact_url_path_masks_tokens_and_preserves_routes(self):
        fake_tok = "a8F3k2P9" + "xQ1mZ7vL" + "0nR4tW6y"
        for path, expected in (
            (f"/dl/{fake_tok}.zip", "/dl/<redacted>"),
            (f"/dl/{fake_tok}==", "/dl/<redacted>"),
            (f"/dl/{fake_tok}%3D%3D", "/dl/<redacted>"),
            ("/dl/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc123def456==", "/dl/<redacted>"),
            ("/dl/" + "token=" + fake_tok, "/dl/<redacted>"),
            ("/dl/" + "token=" + fake_tok + "==", "/dl/<redacted>"),
            ("/download/550e8400-e29b-41d4-a716-446655440000", "/download/<redacted>"),
            ("/dl/sk-proj-AbCdEf12-GhIjKl34-MnOpQr56", "/dl/<redacted>"),
            ("/dl/a8F3k2P9-xQ1mZ7vL-0nR4tW6y", "/dl/<redacted>"),
            ("/dl/ABCDEFGHIJKLMNOPQRSTUVWXYZ", "/dl/<redacted>"),
            ("/api/CustomerAccountSettings", "/api/CustomerAccountSettings"),
            ("/en/mens-classic-boxer-brief-solid-black-123456", "/en/mens-classic-boxer-brief-solid-black-123456"),
            ("/dp/B07XJ8C8F5", "/dp/B07XJ8C8F5"),
        ):
            with self.subTest(path=path):
                self.assertEqual(vw.redact_url_path(path), expected)
        # Linear-time guarantee: long lowercase prefix + non-matching suffix must finish instantly (no ReDoS).
        started = time.monotonic()
        self.assertEqual(vw.redact_url_path("/" + "a" * 60 + "-x"), "/" + "<redacted>")
        self.assertLess(time.monotonic() - started, 0.5)


if __name__ == "__main__":
    unittest.main()
