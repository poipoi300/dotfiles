"""Offline tests for the scripted Zen helper: no browser, synthetic profiles and sockets only."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPTS = Path(os.path.abspath(__file__)).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bidi
import zen

# Close to Firefox's moz_cookies table; the copy reads the schema from the source, whatever it is.
COOKIE_SCHEMA = """CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, originAttributes TEXT NOT NULL DEFAULT '',
name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, lastAccessed INTEGER, creationTime INTEGER,
isSecure INTEGER, isHttpOnly INTEGER, inBrowserElement INTEGER DEFAULT 0, sameSite INTEGER DEFAULT 0,
schemeMap INTEGER DEFAULT 0, isPartitionedAttributeSet INTEGER DEFAULT 0,
CONSTRAINT moz_uniqueid UNIQUE (name, host, path, originAttributes))"""
COOKIES = {
    ".example.test": "kept-dot-domain-value",
    "example.test": "kept-host-value",
    "www.example.test": "kept-subdomain-value",
    "evilexample.test": "dropped-lookalike-value",
    "example.test.evil.test": "dropped-suffix-value",
    ".bank.test": "dropped-bank-value",
}


def _cookie_db(path: Path, cookies=COOKIES, *, wal=False) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(COOKIE_SCHEMA)
    connection.execute("CREATE INDEX moz_basedomain ON moz_cookies (host)")
    connection.execute("PRAGMA user_version = 16")
    connection.executemany(
        "INSERT INTO moz_cookies (name, value, host, path, expiry, isSecure, isHttpOnly) VALUES (?, ?, ?, '/', 0, 1, 1)",
        [(f"c{index}", value, host) for index, (host, value) in enumerate(cookies.items())],
    )
    connection.commit()
    return connection


class DomainTests(unittest.TestCase):
    def test_domains_are_multi_label_host_names(self):
        for text, expected in (("example.test", "example.test"), ("Sub.Example.TEST.", "sub.example.test"),
                               ("app.localhost", "app.localhost"), ("xn--bcher-kva.example", "xn--bcher-kva.example")):
            with self.subTest(text=text):
                self.assertEqual(zen.validate_domain(text), expected)
        for text in ("", "com", "localhost", "127.0.0.1", "[::1]", "::1", "a..test", "-a.test", "a-.test",
                     "exa mple.test", "*.example.test", ".example.test", "example.test/path", "user@example.test",
                     "co.uk", "com.au", "github.io", "x" * 64 + ".test", "a." * 128 + "test", "bücher.example"):
            with self.subTest(text=text):
                with self.assertRaises(zen.ZenError) as caught:
                    zen.validate_domain(text)
                self.assertEqual(caught.exception.reason, "invalid_domain")

    def test_hosts_match_on_label_boundaries(self):
        domains = ["example.test"]
        for host in (".example.test", "example.test", "www.example.test", ".a.b.example.test", "EXAMPLE.TEST"):
            with self.subTest(host=host):
                self.assertTrue(zen.host_in_domains(host, domains))
        for host in ("evilexample.test", "example.test.evil.test", "", ".", "test", None, 3):
            with self.subTest(host=host):
                self.assertFalse(zen.host_in_domains(host, domains))
        self.assertFalse(zen.host_in_domains("example.test", []))


class CookieCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_copies_only_the_named_domains_and_leaves_no_trace_of_others(self):
        source = self.root / "source.sqlite"
        _cookie_db(source).close()
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        source.chmod(0o400)
        dest = self.root / "profile" / "cookies.sqlite"
        dest.parent.mkdir()
        self.assertEqual(zen.copy_cookies(source, dest, ["example.test"]), 3)
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)
        copied = sqlite3.connect(dest)
        self.assertEqual(sorted(value for (value,) in copied.execute("SELECT value FROM moz_cookies")),
                         ["kept-dot-domain-value", "kept-host-value", "kept-subdomain-value"])
        self.assertEqual(copied.execute("PRAGMA user_version").fetchone()[0], 16)
        self.assertIn("moz_basedomain", [name for (name,) in copied.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")])
        copied.close()
        written = b"".join(path.read_bytes() for path in dest.parent.iterdir())
        for host, value in COOKIES.items():
            if value.startswith("dropped"):
                self.assertNotIn(value.encode(), written, host)
        self.assertEqual(oct(dest.stat().st_mode & 0o777), oct(0o600))

    def _copy_containers(self, rows, domains):
        source, dest = self.root / "source.sqlite", self.root / "cookies.sqlite"
        db = _cookie_db(source, {})
        db.executemany("INSERT INTO moz_cookies (originAttributes, name, value, host, path, lastAccessed) "
                       "VALUES (?, ?, ?, ?, '/', ?)", rows)
        db.commit()
        db.close()
        zen.copy_cookies(source, dest, domains)
        copy = sqlite3.connect(dest)
        try:
            return copy.execute("SELECT host, name, value, originAttributes FROM moz_cookies ORDER BY host, name").fetchall()
        finally:
            copy.close()

    def test_cookies_of_the_last_used_container_work_outside_containers(self):
        ambiguous: dict[str, list[str]] = {}
        source, dest = self.root / "source.sqlite", self.root / "cookies.sqlite"
        db = _cookie_db(source, {})
        db.executemany("INSERT INTO moz_cookies (originAttributes, name, value, host, path, lastAccessed) "
                       "VALUES (?, ?, ?, ?, '/', ?)",
                       [("", "sid", "stale", "example.test", 10),
                        ("", "extra", "stale-only", "example.test", 11),
                        ("^userContextId=1", "sid", "current", "example.test", 30),
                        ("^userContextId=1&partitionKey=%28https%2Cexample.test%29", "part", "p", "example.test", 20),
                        ("^userContextId=2", "sid", "other-account", "example.test", 25),
                        ("", "sid", "plain", "other.test", 5)])
        db.commit()
        db.close()
        zen.copy_cookies(source, dest, ["example.test", "other.test"], ambiguous=ambiguous)
        copy = sqlite3.connect(dest)
        try:
            rows = copy.execute("SELECT host, name, value, originAttributes FROM moz_cookies ORDER BY host, name").fetchall()
        finally:
            copy.close()
        self.assertEqual(rows, [("example.test", "part", "p", "^partitionKey=%28https%2Cexample.test%29"),
                                ("example.test", "sid", "current", ""), ("other.test", "sid", "plain", "")])
        self.assertEqual(ambiguous, {"example.test": ["default", "1", "2"]})
        # Container IDs sort numerically ("2" before "10"), and empty --container is rejected.
        source_num, dest_num = self.root / "source-num.sqlite", self.root / "cookies-num.sqlite"
        db_num = _cookie_db(source_num, {})
        db_num.executemany("INSERT INTO moz_cookies (originAttributes, name, value, host, path, lastAccessed) "
                           "VALUES (?, ?, ?, ?, '/', ?)",
                           [("^userContextId=10", "sid", "ten", "example.test", 10),
                            ("^userContextId=2", "sid", "two", "example.test", 20),
                            ("", "sid", "def", "example.test", 5)])
        db_num.commit()
        db_num.close()
        amb_num: dict[str, list[str]] = {}
        zen.copy_cookies(source_num, dest_num, ["example.test"], ambiguous=amb_num)
        self.assertEqual(amb_num, {"example.test": ["default", "2", "10"]})
        for bad_container in ("", "   ", "0", "abc"):
            with self.subTest(container=bad_container), self.assertRaises(zen.ZenError) as caught:
                zen._normalize_container(bad_container)
            self.assertEqual(caught.exception.reason, "invalid_arguments")
        # Pinning --container chooses that exact container and reports no ambiguity.
        pinned_dest = self.root / "cookies-pinned.sqlite"
        pinned_ambiguous: dict[str, list[str]] = {}
        zen.copy_cookies(source, pinned_dest, ["example.test"], container="2", ambiguous=pinned_ambiguous)
        copy2 = sqlite3.connect(pinned_dest)
        try:
            rows2 = copy2.execute("SELECT value FROM moz_cookies").fetchall()
        finally:
            copy2.close()
        self.assertEqual(rows2, [("other-account",)])
        self.assertEqual(pinned_ambiguous, {})
        # Pinning --container default round-trips cleanly through _Supervisor -> copy_cookies().
        sup_default = zen._Supervisor({
            "run_dir": str(self.root / "r-def"), "domains": ["example.test"], "source_profile": None,
            "cap_bytes": 64 * zen.MiB, "idle_seconds": 60.0, "max_seconds": 60.0,
            "container": zen._normalize_container("default"),
        })
        def_dest = self.root / "cookies-default.sqlite"
        zen.copy_cookies(source, def_dest, ["example.test"], container=sup_default.container)
        copy_def = sqlite3.connect(def_dest)
        try:
            rows_def = sorted(v for (v,) in copy_def.execute("SELECT value FROM moz_cookies"))
        finally:
            copy_def.close()
        self.assertEqual(rows_def, ["stale", "stale-only"])

    def test_excluded_vault_hosts_are_never_copied_even_under_parent_domain(self):
        source = self.root / "vault-source.sqlite"
        _cookie_db(source, {
            "shop.example.test": "keep-shop",
            "vault.example.test": "drop-vault",
            ".vault.example.test": "drop-dot-vault",
            "sub.vault.example.test": "drop-sub-vault",
            "vault.bitwarden.com": "drop-bw",
            "my-vaultwarden.example.test": "drop-vw-name",
        }).close()
        dest = self.root / "vault-copy.sqlite"
        count = zen.copy_cookies(source, dest, ["example.test"], excluded_hosts=["vault.example.test", "bitwarden.com"])
        self.assertEqual(count, 1)
        written = dest.read_bytes()
        self.assertIn(b"keep-shop", written)
        for dropped in (b"drop-vault", b"drop-dot-vault", b"drop-sub-vault", b"drop-bw", b"drop-vw-name"):
            self.assertNotIn(dropped, written)
        # IDNA/punycode, trailing dots, and alternate IPv4 spellings match vault hosts too.
        self.assertTrue(zen._is_excluded_cookie_host("vault.xn--bcher-kva.example", ["vault.bücher.example"]))
        self.assertTrue(zen._is_excluded_cookie_host("vault.bücher.example.", ["vault.bücher.example"]))
        self.assertTrue(zen._is_excluded_cookie_host("0x7f.0.0.1", ["127.0.0.1"]))

    def test_overlapping_domains_do_not_mix_containers(self):
        data = [("^userContextId=1", "a", "one", "example.test", 50),
                ("^userContextId=1", "sid", "one", "app.example.test", 10),
                ("^userContextId=2", "sid", "two", "app.example.test", 40)]
        rows = self._copy_containers(data, ["app.example.test", "example.test", "example.test"])
        self.assertEqual({row[2] for row in rows}, {"one"})
        self.assertEqual(len(rows), 2)

    def test_embedded_use_on_other_sites_does_not_pick_the_container(self):
        rows = self._copy_containers(
            [("^userContextId=1", "sid", "login", "example.test", 50),
             ("^partitionKey=%28https%2Cnews.test%29", "embed", "e", "example.test", 99)], ["example.test"])
        self.assertEqual(rows, [("example.test", "sid", "login", "")])

    def test_a_tie_prefers_pages_outside_containers(self):
        rows = self._copy_containers([("^userContextId=1", "sid", "one", "example.test", 5),
                                      ("", "sid", "plain", "example.test", 5)], ["example.test"])
        self.assertEqual(rows, [("example.test", "sid", "plain", "")])

    def test_no_domains_copies_no_cookies(self):
        source = self.root / "source.sqlite"
        _cookie_db(source).close()
        dest = self.root / "cookies.sqlite"
        self.assertEqual(zen.copy_cookies(source, dest, []), 0)
        self.assertNotIn(b"kept-host-value", dest.read_bytes())

    def test_reads_committed_rows_still_in_the_write_ahead_log(self):
        source = self.root / "source.sqlite"
        writer = _cookie_db(source, {}, wal=True)
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO moz_cookies (name, value, host, path) VALUES ('w', 'wal-value', 'example.test', '/')")
        writer.commit()
        try:
            dest = self.root / "cookies.sqlite"
            self.assertEqual(zen.copy_cookies(source, dest, ["example.test"]), 1)
        finally:
            writer.close()

    def test_reads_a_database_another_process_holds_exclusively(self):
        # A running Zen keeps cookies.sqlite in exclusive locking mode; SQLite readers can't open it.
        source = self.root / "source.sqlite"
        holder = _cookie_db(source, wal=True)
        holder.execute("PRAGMA locking_mode = EXCLUSIVE")
        holder.execute("INSERT INTO moz_cookies (name, value, host, path) VALUES ('x', 'held-value', 'example.test', '/')")
        holder.commit()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=0.1).execute(
                    "SELECT count(*) FROM moz_cookies").fetchone()
            dest = self.root / "cookies.sqlite"
            self.assertEqual(zen.copy_cookies(source, dest, ["example.test"]), 4)
        finally:
            holder.close()
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         ["cookies.sqlite", "source.sqlite"])

    def test_missing_damaged_or_changing_sources_fail_closed(self):
        damaged = self.root / "damaged.sqlite"
        damaged.write_bytes(b"SQLite format 3\0" + b"\xff" * 4000)
        for path in (self.root / "missing.sqlite", damaged):
            with self.subTest(path=path.name):
                dest = self.root / f"{path.stem}-copy.sqlite"
                with self.assertRaises(zen.ZenError) as caught:
                    zen.copy_cookies(path, dest, ["example.test"])
                self.assertEqual(caught.exception.reason, "cookies_unreadable")
                self.assertFalse(dest.exists())
        source = self.root / "busy.sqlite"
        _cookie_db(source).close()
        with mock.patch.object(zen, "_snapshot", return_value=False), mock.patch.object(zen.time, "sleep"):
            with self.assertRaises(zen.ZenError) as caught:
                zen.copy_cookies(source, self.root / "busy-copy.sqlite", ["example.test"])
        self.assertEqual(caught.exception.reason, "cookies_unreadable")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["busy.sqlite", "damaged.sqlite"])


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {"HOME": str(self.home)}

    def tearDown(self):
        self.tmp.cleanup()

    def write_ini(self, root: Path, text: str) -> None:
        root.mkdir(parents=True, exist_ok=True)
        (root / "profiles.ini").write_text(text)

    def test_install_default_wins_then_the_default_profile(self):
        root = self.home / ".zen"
        self.write_ini(root, "[Profile1]\nName=other\nIsRelative=1\nPath=b.other\nDefault=1\n\n"
                             "[Profile0]\nName=main\nIsRelative=1\nPath=a.main\n\n"
                             "[InstallABC]\nDefault=a.main\nLocked=1\n")
        self.assertEqual(zen.default_profile(self.env), root / "a.main")
        self.write_ini(root, "[Profile0]\nName=main\nIsRelative=1\nPath=a.main\n\n"
                             "[Profile1]\nName=other\nIsRelative=0\nPath=/elsewhere/b\nDefault=1\n")
        self.assertEqual(zen.default_profile(self.env), Path("/elsewhere/b"))

    def test_several_installations_need_an_explicit_profile(self):
        self.write_ini(self.home / ".zen", "[Profile0]\nIsRelative=1\nPath=a\n\n[Profile1]\nIsRelative=1\nPath=b\n\n"
                                           "[InstallAAA]\nDefault=a\n\n[InstallBBB]\nDefault=b\n")
        with self.assertRaises(zen.ZenError) as caught:
            zen.default_profile(self.env)
        self.assertEqual(caught.exception.reason, "no_profile")

    def test_xdg_location_is_preferred_and_missing_ini_is_an_error(self):
        with self.assertRaises(zen.ZenError) as caught:
            zen.default_profile(self.env)
        self.assertEqual(caught.exception.reason, "no_profile")
        self.write_ini(self.home / ".zen", "[Profile0]\nIsRelative=1\nPath=old\nDefault=1\n")
        config = self.home / "config"
        self.write_ini(config / "zen", "[Profile0]\nIsRelative=1\nPath=new\nDefault=1\n")
        self.assertEqual(zen.default_profile({**self.env, "XDG_CONFIG_HOME": str(config)}), config / "zen" / "new")
        self.write_ini(self.home / ".zen", "[Profile0]\nIsRelative=1\nPath=../escape\nDefault=1\n")
        with self.assertRaises(zen.ZenError) as caught:
            zen.default_profile(self.env)
        self.assertEqual(caught.exception.reason, "no_profile")


class LaunchSettingsTests(unittest.TestCase):
    def _dirty_env(self) -> dict[str, str]:
        return {
            "PATH": "/usr/bin", "LANG": "fr_CA.UTF-8", "LC_TIME": "C", "TZ": "America/Toronto",
            "HOME": "/home/someone", "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-1",
            "SWAYSOCK": "/run/user/1000/sway-ipc.sock", "NIRI_SOCKET": "/run/user/1000/niri.sock",
            "XDG_RUNTIME_DIR": "/run/user/1000", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "MOZ_LOG": "cookie:5", "MOZ_LOG_FILE": "/tmp/log", "SSLKEYLOGFILE": "/tmp/keys", "LD_PRELOAD": "x.so",
            "PULSE_SERVER": "unix:/run/user/1000/pulse/native", "MOZ_DISABLE_CONTENT_SANDBOX": "1",
            "NSPR_LOG_MODULES": "all:5", "XDG_CONFIG_HOME": "/home/someone/.config",
        }

    def test_compositor_environment_is_built_from_an_allowlist(self):
        state = Path("/scratch/state")
        env = zen.compositor_environment(state, self._dirty_env(), renderer="gles2")
        for name in ("DISPLAY", "WAYLAND_DISPLAY", "SWAYSOCK", "NIRI_SOCKET", "LD_PRELOAD", "MOZ_LOG"):
            self.assertNotIn(name, env)
        for value in env.values():
            self.assertNotIn("/run/user/1000", value)
            self.assertNotIn("/home/someone", value)
        self.assertEqual(env["XDG_RUNTIME_DIR"], str(state / "runtime"))
        self.assertEqual(env["WLR_BACKENDS"], "headless")
        self.assertEqual(env["WLR_RENDERER"], "gles2")
        self.assertEqual(env["WLR_LIBINPUT_NO_DEVICES"], "1")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "disabled:")
        with self.assertRaises(zen.ZenError) as caught:
            zen.compositor_environment(state, {}, renderer="bogus")
        self.assertEqual(caught.exception.reason, "invalid_arguments")

    def test_browser_environment_is_built_from_an_allowlist(self):
        state = Path("/scratch/state")
        user = self._dirty_env()
        gui_env = zen.browser_environment(state, user, wayland_display="wayland-1")
        for name in ("DISPLAY", "SWAYSOCK", "NIRI_SOCKET", "MOZ_HEADLESS", "MOZ_LOG", "MOZ_LOG_FILE",
                     "SSLKEYLOGFILE", "LD_PRELOAD", "MOZ_DISABLE_CONTENT_SANDBOX", "NSPR_LOG_MODULES"):
            self.assertNotIn(name, gui_env)
        for value in gui_env.values():
            self.assertNotIn("/run/user/1000", value)
            self.assertNotIn("/home/someone", value)
        self.assertEqual(gui_env["XDG_RUNTIME_DIR"], str(state / "runtime"))
        self.assertEqual(gui_env["HOME"], str(state / "home"))
        self.assertTrue(gui_env["XDG_CONFIG_HOME"].startswith(str(state)))
        self.assertEqual(gui_env["DBUS_SESSION_BUS_ADDRESS"], "disabled:")
        self.assertEqual(gui_env["ALSA_CONFIG_PATH"], str(state / "alsa.conf"))
        self.assertTrue(gui_env["PULSE_SERVER"].startswith(f"unix:{state}/"))
        self.assertEqual((gui_env["WAYLAND_DISPLAY"], gui_env["MOZ_ENABLE_WAYLAND"], gui_env["GDK_BACKEND"]),
                         ("wayland-1", "1", "wayland"))
        self.assertEqual(gui_env["MOZ_CRASHREPORTER_DISABLE"], "1")
        self.assertEqual((gui_env["LANG"], gui_env["LC_TIME"], gui_env["TZ"]), ("fr_CA.UTF-8", "C", "America/Toronto"))

        headless_env = zen.browser_environment(state, user)
        self.assertNotIn("WAYLAND_DISPLAY", headless_env)
        self.assertNotIn("MOZ_ENABLE_WAYLAND", headless_env)
        self.assertEqual((headless_env["MOZ_HEADLESS"], headless_env["MOZ_CRASHREPORTER_DISABLE"]), ("1", "1"))

        for bad in ("", "../wayland-1", "a/b", "..", "."):
            with self.subTest(bad=bad), self.assertRaises(zen.ZenError) as caught:
                zen.browser_environment(state, user, wayland_display=bad)
            self.assertEqual(caught.exception.reason, "invalid_arguments")

    def test_prefs_keep_typed_values_audio_and_downloads_in_check(self):
        downloads = Path("/scratch/run/downloads")
        prefs = zen.user_prefs(downloads)
        expected = {
            "remote.active-protocols": 1, "browser.download.dir": str(downloads), "browser.download.folderList": 2,
            "browser.download.useDownloadDir": True, "signon.rememberSignons": False,
            "browser.formfill.enable": False, "browser.sessionstore.privacy_level": 2,
            "places.history.enabled": False, "browser.cache.disk.enable": False, "media.autoplay.default": 5, "media.cubeb.backend": "alsa",
            "pdfjs.disabled": True, "permissions.default.camera": 2, "permissions.default.microphone": 2,
            "permissions.default.geo": 2, "permissions.default.desktop-notification": 2,
            "browser.crashReports.unsubmittedCheck.autoSubmit2": False,
        }
        for name, value in expected.items():
            self.assertEqual(prefs.get(name), value, name)
        with tempfile.TemporaryDirectory() as tmp:
            zen.write_prefs(Path(tmp), {"a.b": "quote\"and\\slash", "c": 1, "d": False})
            self.assertEqual((Path(tmp) / "user.js").read_text(),
                             'user_pref("a.b", "quote\\"and\\\\slash");\nuser_pref("c", 1);\nuser_pref("d", false);\n')

    def test_alsa_default_is_a_null_device(self):
        self.assertIn("type null", zen.ALSA_CONFIG)
        self.assertNotIn("hw", zen.ALSA_CONFIG.replace("!default", ""))


class UploadTests(unittest.TestCase):
    def test_attach_one_document_on_expected_origin(self):
        sup = mock.Mock()
        sup._resolve.return_value = ("tab", "https://campus.example.test/course")
        sup._call.return_value = {"node": "field"}
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "dummy.docx"
            doc.write_bytes(b"dummy")
            req = dict(path=str(doc), selector="input[type=file]", origin="https://campus.example.test")
            for bad in [dict(origin="https://other.example.test"), dict(path=tmp)]:
                with self.assertRaises(zen.ZenError):
                    zen._Supervisor._op_upload(sup, req | bad)
            sup.session.command.assert_not_called()
            result = zen._Supervisor._op_upload(sup, req)
            self.assertEqual(result, {"ok": True, "context": "tab"})
            sup.session.command.assert_called_once_with("input.setFiles", {
                "context": "tab", "element": {"sharedId": "field"}, "files": [str(doc)],
            })


class NamedProfileTests(unittest.TestCase):
    def test_profile_conflicts_fail_before_import_or_launch(self):
        for opts in (dict(source_profile=Path("/unused")), dict(container="default"),
                     dict(domains=["example.test"])):
            with tempfile.TemporaryDirectory() as tmp:
                run = Path(tmp) / "run"
                with self.assertRaises(zen.ZenError) as err:
                    zen.start_session(run, profile_name="shop", zen_binary=Path("/unused"), **opts)
                self.assertEqual(err.exception.reason, "profile_conflict")
                self.assertFalse(run.exists())

    def test_private_directory_and_invalid_names(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, XDG_STATE_HOME=tmp):
            for name in ("", ".", "..", "/outside", "a/b", "two words", "x" * 64):
                with self.assertRaises(zen.ZenError):
                    zen._named_profile(name)
            profile = zen._named_profile("shop.example")
            self.assertEqual(profile.stat().st_mode & 0o777, 0o700)
            (profile.parent / "link").symlink_to(profile)
            with self.assertRaises(zen.ZenError):
                zen._named_profile("link")
            profile.chmod(0o755)
            with self.assertRaises(zen.ZenError):
                zen._named_profile("shop.example")


class UrlTests(unittest.TestCase):
    def test_printed_urls_drop_credentials_query_values_and_fragments(self):
        cases = {
            "https://user:pw@x.test:8443/a/b?code=abc&state=xyz#access_token=t": "https://x.test:8443/a/b?code=&state=",
            "https://x.test/cb?" + "X" * 160 + "=": "https://x.test/cb?<redacted>=",
            "https://x.test/cb?token": "https://x.test/cb?token=",
            "https://x.test/": "https://x.test/",
            "https://x.test/items/42/download-direct/99/a8F3k2P9xQ1mZ7vL0nR4tW6y?order=1":
                "https://x.test/items/42/download-direct/99/<redacted>?order=",
            "https://x.test/reset/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc123def456":
                "https://x.test/reset/<redacted>",
            "https://x.test/en/mens-classic-boxer-brief-solid-black-123456":
                "https://x.test/en/mens-classic-boxer-brief-solid-black-123456",
            "https://x.test/dp/B07XJ8C8F5": "https://x.test/dp/B07XJ8C8F5",
            "about:blank": "about:blank",
            "http://127.0.0.1:8080/p": "http://127.0.0.1:8080/p",
            "data:text/html,secret": "data:",
            "https://[": "",
            "": "",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(zen.redact_url(url), expected)

    def test_only_web_pages_can_be_opened(self):
        for url in ("https://x.test/a", "http://x.test", "about:blank", "HTTPS://X.TEST"):
            self.assertTrue(zen.allowed_navigation(url), url)
        for url in ("javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "view-source:https://x.test",
                    "about:config", "chrome://browser/content/browser.xhtml", "moz-extension://x", "blob:https://x",
                    "https://x.test/\n", " https://x.test", "", "ftp://x.test"):
            self.assertFalse(zen.allowed_navigation(url), url)


class StateDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_parent_must_be_a_private_directory_of_ours(self):
        parent = zen.state_parent(self.root)
        self.assertEqual(parent, self.root / f"zen-agent-{os.getuid()}")
        self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(zen.state_parent(self.root), parent)
        parent.chmod(0o755)
        with self.assertRaises(zen.ZenError) as caught:
            zen.state_parent(self.root)
        self.assertEqual(caught.exception.reason, "unsafe_state_dir")
        parent.rmdir()
        target = self.root / "elsewhere"
        target.mkdir(mode=0o700)
        parent.symlink_to(target)
        with self.assertRaises(zen.ZenError):
            zen.state_parent(self.root)

    def test_sweep_removes_only_dead_old_sessions(self):
        parent = zen.state_parent(self.root)
        old = time.time() - 3600
        names = ("zen-dead", "zen-live", "zen-young", "other", "zen-odd")
        dead, live, young, foreign, odd = (parent / name for name in names)
        for path in (dead, live, young, foreign, odd):
            path.mkdir(mode=0o700)
            (path / "profile").mkdir()
            if path is odd:
                (path / "lock").symlink_to(path / "profile")  # not a lock zen.py made
            else:
                (path / "lock").touch()
        for path in (dead, live, foreign, odd):
            os.utime(path, (old, old))
        held = open(live / "lock", "rb")
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertEqual(zen.sweep(parent), 1)
        finally:
            held.close()
        self.assertEqual(sorted(path.name for path in parent.iterdir()), ["other", "zen-live", "zen-odd", "zen-young"])


@contextlib.contextmanager
def _ws_server(behaviour):
    """Accept one WebSocket client on loopback and run ``behaviour(conn, read_frame)``."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    errors = []

    def serve():
        conn, _ = server.accept()
        with conn:
            try:
                request = b""
                while b"\r\n\r\n" not in request:
                    request += conn.recv(4096)
                key = next(line.split(b":", 1)[1].strip() for line in request.split(b"\r\n")
                           if line.lower().startswith(b"sec-websocket-key"))
                accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                             b"Sec-WebSocket-Accept: " + behaviour.get("accept", accept) + b"\r\n\r\n")
                behaviour["run"](conn, lambda: _read_client_frame(conn))
            except Exception as error:  # surfaced to the test below
                errors.append(error)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        thread.join(5)
        server.close()
    if errors:
        raise errors[0]


def _read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    def exact(size):
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    first, second = exact(2)
    assert second & 0x80, "client frames must be masked"
    length = second & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", exact(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", exact(8))
    mask = exact(4)
    payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(exact(length)))
    return first & 0x0F, payload


def _frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    length = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if length < 126:
        return head + bytes([length]) + payload
    if length < 65536:
        return head + bytes([126]) + struct.pack("!H", length) + payload
    return head + bytes([127]) + struct.pack("!Q", length) + payload


class WebSocketTests(unittest.TestCase):
    def test_messages_of_every_length_round_trip_and_pings_are_answered(self):
        seen = []

        def run(conn, read):
            for _ in range(3):
                opcode, payload = read()
                seen.append((opcode, len(payload)))
                conn.sendall(_frame(0x9, b"ping!"))
                conn.sendall(_frame(0x1, payload[:3], fin=False) + _frame(0x0, payload[3:]))
                self.assertEqual(read(), (0xA, b"ping!"))
            self.assertEqual(read()[0], 0x8)

        with _ws_server({"run": run}) as port:
            client = bidi.WebSocket(port, "/session")
            for size in (5, 300, 70000):
                text = "é" * (size // 2) + "x" * (size % 2)
                client.send_text(text)
                self.assertEqual(client.recv_text(5), text)
            client.close()
        self.assertEqual([opcode for opcode, _ in seen], [1, 1, 1])

    def test_a_timeout_part_way_through_a_message_loses_nothing(self):
        release = threading.Event()

        def run(conn, read):
            first = _frame(0x1, b"first-half ", fin=False)
            second = _frame(0x0, b"second-half")
            conn.sendall(first + second[:3])  # the second frame's header and nothing more
            release.wait(5)
            conn.sendall(second[3:] + _frame(0x1, b"next"))
            read()

        with _ws_server({"run": run}) as port:
            client = bidi.WebSocket(port, "/session")
            with self.assertRaises(TimeoutError):
                client.recv_text(0.2)
            release.set()
            self.assertEqual(client.recv_text(5), "first-half second-half")
            self.assertEqual(client.recv_text(5), "next")
            client.close()

    def test_broken_peers_are_refused(self):
        with self.assertRaises(bidi.ProtocolError):
            with _ws_server({"accept": b"wrong", "run": lambda conn, read: None}) as port:
                bidi.WebSocket(port, "/session")
        cases = (
            _frame(0x1, b"x")[:1] + bytes([0x81, 0, 0, 0, 0]) + b"x",  # masked server frame
            _frame(0x0, b"orphan continuation"),
            _frame(0x8, struct.pack("!H", 1000)),
            bytes([0x81, 127]) + struct.pack("!Q", bidi.MAX_MESSAGE + 1),
        )
        for raw in cases:
            with self.subTest(raw=raw[:12]):
                with _ws_server({"run": lambda conn, read, raw=raw: conn.sendall(raw)}) as port:
                    client = bidi.WebSocket(port, "/session")
                    with self.assertRaises(bidi.ProtocolError):
                        client.recv_text(5)
                    client.close()

    def test_bidi_commands_skip_events_and_report_only_the_error_code(self):
        def run(conn, read):
            for answer in ({"type": "success", "id": 1, "result": {"contexts": []}},
                           {"type": "error", "id": 2, "error": "no such frame", "message": "dummy-secret in message"}):
                _, payload = read()
                self.assertEqual(json.loads(payload)["id"], answer["id"])
                conn.sendall(_frame(0x1, json.dumps({"type": "event", "method": "log.entryAdded"}).encode()))
                conn.sendall(_frame(0x1, json.dumps(answer).encode()))

        with _ws_server({"run": run}) as port:
            session = bidi.BiDi(bidi.WebSocket(port, "/session"))
            self.assertEqual(session.command("browsingContext.getTree", {}), {"contexts": []})
            with self.assertRaises(bidi.BiDiError) as caught:
                session.command("script.callFunction", {})
            self.assertEqual(str(caught.exception), "no such frame")
            session.close()

    def test_values_convert_both_ways(self):
        value = {"origin": "https://x.test", "selectors": ["#a", "#b"], "n": 2, "ok": True, "none": None}
        local = bidi.local_value(value)
        self.assertEqual(local["type"], "object")
        self.assertEqual(dict(local["value"])["selectors"],
                         {"type": "array", "value": [{"type": "string", "value": "#a"}, {"type": "string", "value": "#b"}]})
        with self.assertRaises(TypeError):
            bidi.local_value(object())
        remote = {"type": "object", "value": [["a", {"type": "array", "value": [{"type": "number", "value": 1}]}],
                                              ["n", {"type": "node", "sharedId": "s-1"}], ["u", {"type": "undefined"}]]}
        self.assertEqual(bidi.remote_value(remote), {"a": [1], "n": {"node": "s-1"}, "u": None})


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = zen.main(list(argv))
        self.assertEqual(err.getvalue(), "")
        return code, json.loads(out.getvalue())

    def test_bad_arguments_are_never_echoed(self):
        for argv in (("open",), ("bogus", "dummy-secret-arg"), ("text", "--run-dir", str(self.root), "--max-chars", "x"),
                     ("start", "--run-dir", str(self.root / "r"), "--cap-mb", "1"),
                     ("start", "--run-dir", str(self.root / "r"), "--idle-minutes", "0")):
            with self.subTest(argv=argv):
                code, report = self.run_cli(*argv, "--dummy-secret-flag")
                self.assertEqual((code, report["reason"]), (1, "invalid_arguments"))
                self.assertNotIn("dummy-secret", json.dumps(report))

    def test_run_dir_can_come_from_the_environment(self):
        with mock.patch.dict(zen.os.environ, {"ZEN_RUN_DIR": str(self.root)}):
            self.assertEqual(self.run_cli("contexts")[1], self.run_cli("contexts", "--run-dir", str(self.root))[1])
            self.assertNotEqual(self.run_cli("contexts")[1]["reason"], "invalid_arguments")
        with mock.patch.dict(zen.os.environ):
            zen.os.environ.pop("ZEN_RUN_DIR", None)
            self.assertEqual(self.run_cli("contexts")[1]["reason"], "invalid_arguments")

    def test_start_checks_domains_and_run_dir_before_launching(self):
        with mock.patch.object(zen.subprocess, "Popen") as launched:
            code, report = self.run_cli("start", "--run-dir", str(self.root / "r"), "--domain", "co.uk")
            self.assertEqual((code, report["reason"]), (1, "invalid_domain"))
            code, report = self.run_cli("start", "--run-dir", str(self.root / "r"), "--domain", "vault.bitwarden.com")
            self.assertEqual((code, report["reason"]), (1, "excluded_domain"))
            repo = self.root / "repo"
            (repo / ".git").mkdir(parents=True)
            code, report = self.run_cli("start", "--run-dir", str(repo / "scratch"))
            self.assertEqual((code, report["reason"]), (1, "run_dir_in_repo"))
            self.assertFalse((repo / "scratch").exists())
            busy = self.root / "busy"
            busy.mkdir()
            (busy / "file").touch()
            code, report = self.run_cli("start", "--run-dir", str(busy), "--domain", "example.test")
            self.assertEqual((code, report["reason"]), (1, "run_dir_not_empty"))
            code, report = self.run_cli("start", "--run-dir", str(self.root / "no" / "parent"))
            self.assertEqual((code, report["reason"]), (1, "run_dir_unusable"))
        launched.assert_not_called()

    def test_commands_without_a_session_say_so(self):
        for argv in (("open", "--run-dir", str(self.root), "https://x.test"), ("contexts", "--run-dir", str(self.root)),
                     ("select", "--run-dir", str(self.root), "#s", "v"), ("stop", "--run-dir", str(self.root))):
            with self.subTest(argv=argv[0]):
                code, report = self.run_cli(*argv)
                self.assertEqual((code, report["reason"]), (1, "no_session"))
        code, report = self.run_cli("open", "--run-dir", str(self.root), "javascript:alert(1)")
        self.assertEqual((code, report["reason"]), (1, "url_not_allowed"))


class CompositorLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_script(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)
        return path

    def _supervisor(self, *, sway_binary: Path, zen_binary: Path | None = None, headless: bool = False) -> zen._Supervisor:
        run_dir = self.root / f"run-{time.monotonic_ns()}"
        run_dir.mkdir(mode=0o700)
        state = self.root / f"state-{time.monotonic_ns()}"
        for sub in ("profile", "home", "runtime", "tmp"):
            (state / sub).mkdir(parents=True, mode=0o700)
        sup = zen._Supervisor({
            "run_dir": str(run_dir), "domains": [], "source_profile": None,
            "cap_bytes": 64 * zen.MiB, "idle_seconds": 60.0, "max_seconds": 60.0,
            "zen_binary": str(zen_binary or (self.root / "fake-zen")),
            "sway_binary": str(sway_binary), "headless": headless,
        })
        sup.state = state
        return sup

    def test_launch_checks_sway_binary_before_creating_state_or_copying_cookies(self):
        fake_zen = self._make_script("fake-zen", "exit 0\n")
        run_dir = self.root / "run-nosway"
        run_dir.mkdir(mode=0o700)
        sup = zen._Supervisor({
            "run_dir": str(run_dir), "domains": ["example.test"], "source_profile": str(self.root / "missing-prof"),
            "cap_bytes": 64 * zen.MiB, "idle_seconds": 60.0, "max_seconds": 60.0,
            "zen_binary": str(fake_zen), "sway_binary": str(self.root / "no-such-sway"), "headless": False,
        })
        with mock.patch.object(zen, "state_parent") as state_parent, mock.patch.object(zen, "copy_cookies") as copy:
            with self.assertRaises(zen.ZenError) as caught:
                sup.launch()
        self.assertEqual(caught.exception.reason, "sway_not_installed")
        state_parent.assert_not_called()
        copy.assert_not_called()

    def test_renderer_fallback_from_gles2_to_pixman_and_clean_stop(self):
        # Stub compositor fails on gles2, binds a real Unix socket on pixman, and stays alive.
        stub = self._make_script("stub-sway", f"""
if [ "$WLR_RENDERER" = "gles2" ]; then exit 1; fi
exec {sys.executable} -c '
import os, socket, time
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.bind(os.path.join(os.environ["XDG_RUNTIME_DIR"], "wayland-1"))
s.listen(1)
time.sleep(30)
'
""")
        sup = self._supervisor(sway_binary=stub)
        log = os.open(self.root / "sway.log", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            sock = sup._launch_compositor(log)
            self.assertEqual(sock, "wayland-1")
            self.assertIsNotNone(sup.compositor)
            self.assertIsNotNone(sup._compositor_guard)
            comp_pid, guard_pid = sup.compositor.pid, sup._compositor_guard.pid
            sup._stop_compositor()
            self.assertFalse(Path(f"/proc/{comp_pid}").exists())
            self.assertFalse(Path(f"/proc/{guard_pid}").exists())
        finally:
            os.close(log)
            sup._stop_compositor()

    def test_both_renderers_failing_raises_start_failed(self):
        # Stub exits right after creating a socket so the post-socket liveness check rejects it too.
        stub = self._make_script("dead-sway", f"""
{sys.executable} -c '
import os, socket
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.bind(os.path.join(os.environ["XDG_RUNTIME_DIR"], "wayland-1"))
'
exit 1
""")
        sup = self._supervisor(sway_binary=stub)
        log = os.open(self.root / "dead.log", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            with self.assertRaises(zen.ZenError) as caught:
                sup._launch_compositor(log)
            self.assertEqual(caught.exception.reason, "start_failed")
            self.assertIsNone(sup.compositor)
            self.assertIsNone(sup._compositor_guard)
        finally:
            os.close(log)

    def test_pipe_eof_guard_kills_compositor_on_pipe_close(self):
        stub = self._make_script("hold-sway", "exec sleep 30\n")
        sup = self._supervisor(sway_binary=stub)
        proc = subprocess.Popen([str(stub)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        sup.compositor = proc
        sup._start_compositor_guard(proc.pid)
        try:
            os.close(sup._compositor_guard_fd)
            sup._compositor_guard_fd = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and zen._exited(proc) is None:
                time.sleep(0.05)
            self.assertEqual(zen._exited(proc), -signal.SIGKILL)
        finally:
            sup._stop_compositor()

    def test_serve_reports_compositor_exited_even_when_browser_also_exits(self):
        sup = self._supervisor(sway_binary=Path("/usr/bin/true"))
        sup.compositor = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"], start_new_session=True)
        sup.proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(0)"], start_new_session=True)
        try:
            self.assertTrue(zen._wait_zombie(sup.compositor, 5.0))
            self.assertTrue(zen._wait_zombie(sup.proc, 5.0))
            self.assertEqual(sup.serve(), "compositor_exited")
            # Neither child should have been reaped by serve() before cleanup().
            self.assertIsNone(sup.compositor.returncode)
            self.assertIsNone(sup.proc.returncode)
        finally:
            sup._stop_group(sup.proc)
            sup._stop_group(sup.compositor)

    def test_headless_flag_skips_compositor_and_passes_headless_to_zen(self):
        seen_argv = []
        fake_zen = self._make_script("fake-zen", "exit 0\n")
        run_dir = self.root / "run-hl"
        run_dir.mkdir(mode=0o700)
        sup = zen._Supervisor({
            "run_dir": str(run_dir), "domains": [], "source_profile": None,
            "cap_bytes": 64 * zen.MiB, "idle_seconds": 60.0, "max_seconds": 60.0,
            "zen_binary": str(fake_zen), "sway_binary": str(self.root / "no-such-sway"), "headless": True,
        })

        def fake_popen(cmd, **kwargs):
            seen_argv.append((cmd, kwargs["env"]))
            raise zen.ZenError("stop_here", "captured")

        orig_cwd = os.getcwd()
        try:
            with mock.patch.object(zen, "state_parent", return_value=self.root), \
                 mock.patch.object(zen, "sweep"), \
                 mock.patch.object(zen.subprocess, "Popen", side_effect=fake_popen):
                with self.assertRaises(zen.ZenError) as caught:
                    sup.launch()
            self.assertEqual(caught.exception.reason, "stop_here")
            self.assertIsNone(sup.compositor)
            self.assertIn("--headless", seen_argv[0][0])
            self.assertEqual(seen_argv[0][1].get("MOZ_HEADLESS"), "1")
            self.assertNotIn("WAYLAND_DISPLAY", seen_argv[0][1])
        finally:
            sup.cleanup("start_failed")
            os.chdir(orig_cwd)

    def test_bwrap_masks_system_policies_when_present(self):
        fake_zen = self._make_script("fake-zen", "exit 0\n")
        fake_bwrap = self._make_script("fake-bwrap", "exit 0\n")
        policies = self.root / "policies"
        policies.mkdir()
        sup = self._supervisor(sway_binary=Path("/usr/bin/true"), zen_binary=fake_zen, headless=True)
        sup.bwrap_binary = fake_bwrap
        with mock.patch.object(zen, "ZEN_POLICIES_DIR", policies):
            cmd = sup._browser_command(self.root / "prof")
        self.assertEqual(cmd[:7], [str(fake_bwrap), "--die-with-parent", "--dev-bind", "/", "/", "--tmpfs", str(policies)])
        self.assertEqual(cmd[7:10], ["--", str(fake_zen), "--headless"])

    def test_cleanup_verifies_profile_deletion_and_prunes_artifacts_on_clean_stop(self):
        sup = self._supervisor(sway_binary=Path("/usr/bin/true"))
        (sup.run_dir / "zen.log").write_text("diagnostic output\n")
        (sup.run_dir / "screenshots").mkdir()
        (sup.run_dir / "screenshots" / "shot-001.png").write_bytes(b"png")
        (sup.run_dir / "downloads").mkdir()
        (sup.run_dir / "downloads" / "invoice.pdf").write_bytes(b"pdf")
        orig_cwd = os.getcwd()
        try:
            sup.cleanup("stopped")
        finally:
            os.chdir(orig_cwd)
        info = json.loads((sup.run_dir / "session.json").read_text())
        self.assertEqual(info, {"stopped": "stopped", "profile_deleted": True})
        self.assertFalse((sup.run_dir / "zen.log").exists())
        self.assertFalse((sup.run_dir / "screenshots").exists())
        self.assertTrue((sup.run_dir / "downloads" / "invoice.pdf").exists())

        # If rmtree fails, profile_deleted honestly reports False.
        sup2 = self._supervisor(sway_binary=Path("/usr/bin/true"))
        sup2.keep_artifacts = True
        (sup2.run_dir / "zen.log").write_text("kept\n")
        orig_cwd = os.getcwd()
        try:
            with mock.patch.object(zen.shutil, "rmtree"):
                sup2.cleanup("stopped")
        finally:
            os.chdir(orig_cwd)
        info2 = json.loads((sup2.run_dir / "session.json").read_text())
        self.assertEqual(info2, {"stopped": "stopped", "profile_deleted": False})
        self.assertTrue((sup2.run_dir / "zen.log").exists())

    def test_sweep_kills_stray_process_holding_sway_conf(self):
        parent = zen.state_parent(self.root)
        dead = parent / "zen-stray-sway"
        dead.mkdir(mode=0o700)
        conf = dead / "sway.conf"
        conf.write_text("xwayland disable\n")
        (dead / "lock").touch()
        stray = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(conf)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertEqual(zen.sweep(parent, min_age=0), 1)
            self.assertEqual(stray.wait(timeout=5), -signal.SIGKILL)
            self.assertFalse(dead.exists())
        finally:
            if stray.poll() is None:
                stray.kill()
                stray.wait()


if __name__ == "__main__":
    unittest.main()
