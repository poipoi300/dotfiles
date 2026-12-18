"""Offline tests for keyprobe: classification, Alpaca pairing, probe verdicts and secret-free output."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

SCRIPTS = Path(os.path.abspath(__file__)).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import keyprobe

UPPER = string.ascii_uppercase + string.digits
ALNUM = string.ascii_letters + string.digits
_STATE = tempfile.TemporaryDirectory(prefix="keyprobe-state-")


def setUpModule():
    # Fingerprint keys go to a throwaway state folder, never the user's.
    patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": _STATE.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(_STATE.cleanup)
    keyprobe._hmac_key.cache_clear()


def _rand(alphabet: str, n: int) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _keys() -> dict[str, str]:
    """Fresh synthetic keys per test run, so no key-shaped literal lives in this file."""
    return {
        "openrouter": "sk-or-v1-" + secrets.token_hex(32),
        "anthropic": "sk-ant-api03-" + _rand(ALNUM, 93) + "AA",
        "anthropic_admin": "sk-ant-admin01-" + _rand(ALNUM, 93) + "AA",
        "claude_oauth": "sk-ant-oat01-" + _rand(ALNUM, 93) + "AA",
        "openai": "sk-proj-" + _rand(ALNUM, 120),
        "xai": "xai-" + _rand(ALNUM, 80),
        "google": "AIza" + _rand(ALNUM, 35),
        "hf": "hf_" + _rand(string.ascii_letters, 34),
        "npm": "npm_" + _rand(ALNUM, 36),
        "aws": "AKIA" + _rand(UPPER, 16),
        "av": _rand(UPPER, 16),
        "alpaca_id": "PK" + _rand(UPPER, 18),
        "alpaca_secret": _rand(ALNUM, 40),
        "other_secret": _rand(ALNUM, 40),
        "unknown": _rand(ALNUM, 32),
    }


def _finding(secret: str, match: str, *, file: str = "cfg.py", line: int = 1, commit: str = "abc123", rule: str = "generic-api-key") -> dict:
    return {"Secret": secret, "Match": match, "File": file, "StartLine": line, "Commit": commit, "RuleID": rule}


def _leak(service: str, secret: str, **kwargs) -> keyprobe.Leak:
    (leak,) = keyprobe.group(keyprobe.to_rows("/repo", [_finding(secret, "x", **kwargs)]))
    assert leak.service == service, leak.service
    return leak


class FakeHttp:
    def __init__(self, responses: dict[str, tuple[int, bytes]]):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, headers):
        self.calls.append((url, dict(headers)))
        for prefix, response in self.responses.items():
            if url.startswith(prefix):
                return response(headers) if callable(response) else response
        raise AssertionError(f"unexpected url {url}")


class ClassificationTests(unittest.TestCase):
    def test_rule_decides_then_shape_then_surrounding_words(self):
        k = _keys()
        rows = keyprobe.to_rows("/repo", [
            _finding(k["hf"], f"token: {k['hf']}", rule="huggingface-access-token"),
            _finding(k["openrouter"], f'OPENAI_API_KEY="{k["openrouter"]}"'),
            _finding(k["google"], f"maps = '{k['google']}'"),
            _finding(k["av"], f"ALPHA_VANTAGE_API_KEY={k['av']}"),
            _finding(k["unknown"], f"api_key = {k['unknown']}"),
        ])
        self.assertEqual([(r.service, r.basis) for r in rows], [
            ("hugging-face", "rule"), ("openrouter", "shape"), ("google-cloud", "shape"), ("alpha-vantage", "context"), (None, "none"),
        ])
        self.assertEqual([r.probeable for r in rows], [True, True, True, False, False])
        self.assertTrue(all(k["openrouter"] not in r.context for r in rows))

    def test_other_vendors_keys_never_land_on_a_lookalike_service(self):
        k = _keys()
        rows = keyprobe.to_rows("/repo", [
            _finding(k["aws"], f"AWS_ACCESS_KEY_ID={k['aws']}", rule="aws-access-token"),
            _finding(k["aws"], f"key = {k['aws']}"),
            _finding(k["claude_oauth"], f"token = {k['claude_oauth']}"),
            _finding(k["unknown"], f"api_key = {k['unknown']}", file="claude/huggingface_settings.py"),
            _finding(k["other_secret"], f"x = {k['other_secret']}", rule="slack-bot-token"),
            _finding(k["other_secret"], f"openai_secret = {k['other_secret']}"),
        ])
        self.assertEqual([r.service for r in rows], [None, None, None, None, None, "openai"])
        self.assertFalse(any(r.probeable for r in rows))
        leaks = keyprobe.group(rows, include_unclassified=True)
        self.assertEqual(sorted(l.service or "-" for l in leaks), ["-", "-", "-", "-"])

    def test_admin_and_oauth_keys_are_classified_but_never_probed(self):
        k = _keys()
        for service, secret, rule in (
            ("anthropic", k["anthropic_admin"], "anthropic-admin-api-key"),
            ("openai", "sk-admin-" + _rand(ALNUM, 60), "openai-api-key"),
            ("anthropic", k["claude_oauth"], "anthropic-api-key"),
        ):
            with self.subTest(rule=rule):
                http = FakeHttp({})
                status, detail = keyprobe.probe(_leak(service, secret, rule=rule), http)
                self.assertEqual((status, http.calls), ("unknown", []))
                self.assertIn("admin", detail)

    def _pair(self, *secret_lines: tuple[str, str], include_unclassified: bool = False):
        k = _keys()
        rows = keyprobe.to_rows("/repo", [_finding(k["alpaca_id"], f'API_KEY = "{k["alpaca_id"]}"', line=10)]
                                + [_finding(s, f'{name} = "{s}"', line=11 + n) for n, (name, s) in enumerate(secret_lines)])
        return keyprobe.group(rows, include_unclassified=include_unclassified)

    def test_alpaca_key_id_sends_only_secrets_named_as_its_own(self):
        a, b = _rand(ALNUM, 40), _rand(ALNUM, 40)
        cases = [
            ([("API_SECRET_KEY", a)], {a}),                           # the only secret, vendor-neutral name
            ([("API_SECRET_KEY", a), ("OTHER_SECRET", b)], set()),    # two candidates: neither is sent
            ([("ALPACA_SECRET_KEY", a), ("API_SECRET", b)], {a}),     # a line naming Alpaca wins
            ([("binance.secret", a)], set()),                         # the whole name counts
            ([("APCA_API_SECRET_KEY", a), ("AWS_SECRET_ACCESS_KEY", b)], {a}),
        ]
        for lines, sent in cases:
            with self.subTest(names=[name for name, _ in lines]):
                (leak, *_) = self._pair(*lines)
                self.assertEqual((leak.service, leak.partners, leak.others), ("alpaca", sent, {s for _, s in lines} - sent))

    def test_secrets_not_sent_with_a_key_id_are_still_listed_under_all(self):
        a, b = _rand(ALNUM, 40), _rand(ALNUM, 40)
        leaks = self._pair(("API_SECRET_KEY", a), ("GITHUB_WEBHOOK_SECRET", b), include_unclassified=True)
        self.assertEqual(sorted((l.service or "-", l.secret) for l in leaks if l.service != "alpaca"), sorted([("-", a), ("-", b)]))
        leaks = self._pair(("API_SECRET_KEY", a), include_unclassified=True)
        self.assertEqual([l.service for l in leaks], ["alpaca"])

    def test_alpaca_secret_without_its_key_id_is_reported(self):
        k = _keys()
        rows = keyprobe.to_rows("/repo", [_finding(k["alpaca_secret"], f"ALPACA_SECRET_KEY={k['alpaca_secret']}")])
        (leak,) = keyprobe.group(rows)
        self.assertEqual((leak.service, leak.secret_only), ("alpaca", True))
        self.assertTrue(keyprobe.report(leak, None)["secret_only"])
        http = FakeHttp({})
        self.assertEqual(keyprobe.probe(leak, http)[0], "unknown")
        self.assertEqual(http.calls, [])

    def test_sources_merge_per_secret_and_are_capped(self):
        k = _keys()
        rows = keyprobe.to_rows("/repo", [_finding(k["hf"], "HF_TOKEN=x", line=n) for n in range(1, 9)])
        (leak,) = keyprobe.group(rows)
        record = keyprobe.report(leak, None)
        self.assertEqual(len(record["sources"]), keyprobe.MAX_SOURCES)
        self.assertEqual(record["more_sources"], 8 - keyprobe.MAX_SOURCES)
        self.assertNotIn(k["hf"], json.dumps(record))

    def test_fingerprints_are_keyed_private_and_stable(self):
        k = _keys()
        leak = _leak("hugging-face", k["hf"])
        self.assertEqual(leak.fingerprint, _leak("hugging-face", k["hf"]).fingerprint)
        plain = hashlib.sha256(f"hugging-face\0{k['hf']}".encode()).hexdigest()[:12]
        self.assertNotEqual(leak.fingerprint, plain)
        key_file = Path(_STATE.name) / "keyprobe" / "fingerprint.key"
        self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
        self.assertEqual(len(key_file.read_bytes()), 32)


class ProbeTests(unittest.TestCase):
    def _verdict(self, service: str, secret: str, responses: dict):
        http = FakeHttp(responses)
        return keyprobe.probe(_leak(service, secret), http), http

    def test_status_based_services(self):
        k = _keys()
        cases = {
            "openrouter": (k["openrouter"], "https://openrouter.ai/", {200: "live", 401: "dead", 500: "unknown"}),
            "anthropic": (k["anthropic"], "https://api.anthropic.com/", {200: "live", 401: "dead", 403: "unknown"}),
            "openai": (k["openai"], "https://api.openai.com/", {200: "live", 429: "live", 401: "dead"}),
            "hugging-face": (k["hf"], "https://huggingface.co/", {200: "live", 401: "dead"}),
            "npm": (k["npm"], "https://registry.npmjs.org/", {200: "live", 401: "dead", 302: "unknown"}),
        }
        for service, (secret, prefix, expected) in cases.items():
            for status, verdict in expected.items():
                with self.subTest(service=service, status=status):
                    (got, _), http = self._verdict(service, secret, {prefix: (status, b"")})
                    self.assertEqual(got, verdict)
                    self.assertEqual(len(http.calls), 1)

    def test_google_and_xai_read_the_response(self):
        k = _keys()
        g = "https://generativelanguage.googleapis.com/"
        self.assertEqual(self._verdict("google-cloud", k["google"], {g: (400, b'{"reason":"API_KEY_INVALID"}')})[0][0], "dead")
        self.assertEqual(self._verdict("google-cloud", k["google"], {g: (403, b"SERVICE_DISABLED")})[0][0], "live")
        self.assertEqual(self._verdict("google-cloud", k["google"], {g: (400, b"other")})[0][0], "unknown")
        x = "https://api.x.ai/"
        self.assertEqual(self._verdict("xai", k["xai"], {x: (200, b'{"api_key_disabled": true}')})[0][0], "disabled")
        self.assertEqual(self._verdict("xai", k["xai"], {x: (200, b'{"api_key_blocked": true}')})[0][0], "disabled")
        self.assertEqual(self._verdict("xai", k["xai"], {x: (200, b'{"api_key_disabled": false}')})[0][0], "live")
        self.assertEqual(self._verdict("xai", k["xai"], {x: (400, b"")})[0][0], "dead")
        self.assertEqual(self._verdict("xai", k["xai"], {x: (200, b"not json")})[0], ("unknown", "probe failed (JSONDecodeError)"))

    def _alpaca(self, partners: list[str], live_secret: str | None, others: dict[str, str] | None = None):
        k = _keys()
        rows = keyprobe.to_rows("/repo", [_finding(k["alpaca_id"], "API_KEY = x")]
                                + [_finding(p, "ALPACA_SECRET_KEY = x", line=n + 2) for n, p in enumerate(partners)]
                                + [_finding(s, f"{name} = x", line=90) for name, s in (others or {}).items()])
        (leak,) = keyprobe.group(rows)
        accept = lambda headers: (200 if headers["APCA-API-SECRET-KEY"] == live_secret else 401, b"")  # noqa: E731
        http = FakeHttp({"https://paper-api.alpaca.markets/": (403, b""), "https://api.alpaca.markets/": accept})
        return keyprobe.probe(leak, http), http

    def test_alpaca_is_live_if_any_candidate_works_and_dead_only_when_all_are_rejected(self):
        partners = sorted(_rand(ALNUM, 40) for _ in range(3))
        self.assertEqual(self._alpaca(partners, live_secret=partners[-1])[0], ("live", "live account"))
        (verdict, detail), http = self._alpaca(partners, live_secret=None)
        self.assertEqual((verdict, len(http.calls)), ("dead", 6))
        self.assertIn("tried 3 of 3", detail)
        many = [_rand(ALNUM, 40) for _ in range(keyprobe.MAX_PARTNERS + 1)]
        (verdict, detail), http = self._alpaca(many, live_secret=None)
        self.assertEqual((verdict, len(http.calls)), ("unknown", 2 * keyprobe.MAX_PARTNERS))
        (verdict, _), http = self._alpaca([], live_secret=None)
        self.assertEqual((verdict, http.calls), ("unknown", []))

    def test_alpaca_never_receives_secrets_named_for_something_else(self):
        partner = _rand(ALNUM, 40)
        others = {"AWS_SECRET_ACCESS_KEY": _rand(ALNUM, 40), "GITHUB_WEBHOOK_SECRET": _rand(ALNUM, 40)}
        (verdict, detail), http = self._alpaca([partner], live_secret=None, others=others)
        sent = {headers["APCA-API-SECRET-KEY"] for _, headers in http.calls}
        self.assertEqual(sent, {partner})
        self.assertEqual(verdict, "unknown")
        self.assertIn("2 other secret(s) beside it were not sent", detail)
        (verdict, _), http = self._alpaca([], live_secret=None, others=others)
        self.assertEqual((verdict, http.calls), ("unknown", []))

    def test_any_probe_failure_is_reported_by_type_only(self):
        k = _keys()
        for error in (urllib.error.URLError("down"), ValueError(f"Invalid header value {k['npm']!r}"), OSError(k["npm"])):
            def broken(url, headers, error=error):
                raise error

            with self.subTest(error=type(error).__name__):
                verdict = keyprobe.probe(_leak("npm", k["npm"]), broken)
                self.assertEqual(verdict, ("unknown", f"probe failed ({type(error).__name__})"))

    def test_manual_services_and_keys_stay_out_of_urls(self):
        k = _keys()
        self.assertEqual(keyprobe.probe(_leak("alpha-vantage", k["av"], rule="alpha-vantage-api-key"), FakeHttp({})),
                         ("unknown", keyprobe.SERVICES["alpha-vantage"].manual))
        _, http = self._verdict("google-cloud", k["google"], {"https://generativelanguage": (200, b"")})
        url, headers = http.calls[0]
        self.assertNotIn(k["google"], url)
        self.assertEqual(headers, {"x-goog-api-key": k["google"]})


class _Redirector(BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self):  # noqa: N802
        type(self).hits.append(self.path)
        self.send_response(302)
        self.send_header("Location", "/elsewhere")
        self.end_headers()

    def log_message(self, *args):
        pass


class HttpTests(unittest.TestCase):
    def test_redirects_are_not_followed(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Redirector)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        status, _ = keyprobe.http_get(f"http://127.0.0.1:{server.server_port}/start", {"Authorization": "Bearer s"})
        self.assertEqual(status, 302)
        self.assertEqual(_Redirector.hits, ["/start"])


def _lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines()]


class CliTests(unittest.TestCase):
    def _run(self, argv, findings_by_mode, http=None, problems=None):
        out, err = StringIO(), StringIO()
        scanned: list[tuple[str, str]] = []

        def scan(mode, target):
            scanned.append((mode, str(target)))
            return findings_by_mode.get(mode, []), (problems or {}).get(mode)

        with redirect_stdout(out), redirect_stderr(err):
            code = keyprobe.main(argv, http=http or FakeHttp({}), scan=scan)
        return code, _lines(out.getvalue()), out.getvalue(), scanned

    def test_one_line_per_scope_without_secrets_and_each_key_probed_once(self):
        k = _keys()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".git").mkdir()
            (Path(tmp) / ".git/config").write_text("[core]\n")
            findings = {"git": [_finding(k["hf"], f"HF_TOKEN={k['hf']}")], "dir": [_finding(k["hf"], "x"), _finding(k["unknown"], "api_key = x")]}
            code, lines, _, _ = self._run(["scan", tmp], findings)
            self.assertEqual(code, 0)
            self.assertEqual([l["scope"] for l in lines], ["history", "git config", "files"])
            self.assertEqual([[f["service"] for f in l["findings"]] for l in lines], [["hugging-face"]] * 3)
            self.assertNotIn("status", lines[0]["findings"][0])
            http = FakeHttp({"https://huggingface.co/": (401, b"")})
            _, lines, out, _ = self._run(["scan", tmp, "--probe", "--all"], findings, http)
        self.assertEqual([(f["service"], f.get("status")) for f in lines[2]["findings"]], [("hugging-face", "dead"), ("unclassified", None)])
        self.assertEqual(len(http.calls), 1)
        for secret in (k["hf"], k["unknown"]):
            self.assertNotIn(secret, out)

    def test_relative_paths_scan_the_folder_they_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "proj").mkdir()
            cwd = os.getcwd()
            os.chdir(root)
            try:
                _, _, _, scanned = self._run(["scan", "proj", "."], {})
            finally:
                os.chdir(cwd)
        self.assertEqual(scanned, [("dir", str(root / "proj")), ("dir", str(root))])

    def test_folders_of_repos_get_every_history_scanned_and_ignore_files_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for repo in ("a", "group/b", "a/node_modules/dep", "deep/1/2/3/4/c"):
                (root / repo / ".git").mkdir(parents=True)
            (root / "group/b/.gitleaksignore").write_text("x\n")
            _, lines, _, scanned = self._run(["scan", tmp], {})
        self.assertEqual(scanned, [("git", str(root / "a")), ("git", str(root / "group/b")), ("dir", str(root))])
        warned = [(l["target"], l["scope"]) for l in lines if l.get("warnings")]
        self.assertEqual(warned, [(str(root / "group/b"), "history")])

    def test_a_failed_scope_keeps_its_findings_and_fails_the_run(self):
        k = _keys()
        problem = "gitleaks dir logged errors: results may be incomplete"
        with tempfile.TemporaryDirectory() as tmp:
            code, lines, _, _ = self._run(["scan", tmp], {"dir": [_finding(k["hf"], "x")]}, problems={"dir": problem})
        self.assertEqual(code, 1)
        self.assertEqual((lines[-1]["error"], len(lines[-1]["findings"])), (problem, 1))

    def test_a_damaged_fingerprint_key_stops_the_run(self):
        with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as tmp:
            (Path(state) / "keyprobe").mkdir()
            (Path(state) / "keyprobe/fingerprint.key").write_bytes(b"short")
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": state}):
                code, lines, _, scanned = self._run(["scan", tmp], {})
        self.assertEqual((code, scanned), (1, []))
        self.assertIn("delete it", lines[0]["error"])

    def test_missing_paths_and_bad_arguments_never_echo_values(self):
        code, lines, _, _ = self._run(["scan", "/nonexistent/keyprobe"], {})
        self.assertEqual((code, lines), (1, [{"target": "/nonexistent/keyprobe", "error": "not a folder"}]))
        pasted = _keys()["openai"]
        for argv in (["scan"], ["scan", ".", f"--{pasted}"], [pasted]):
            err = StringIO()
            with self.subTest(argv=len(argv)), self.assertRaises(SystemExit) as raised, redirect_stderr(err):
                keyprobe.main(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertNotIn(pasted, err.getvalue())
            self.assertIn("invalid arguments", err.getvalue())


@unittest.skipIf(shutil.which("gitleaks") is None, "gitleaks is not installed")
class GitleaksIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="keyprobe-it-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.k = _keys()
        self.k["oauth"] = self.k["claude_oauth"]

    def _git(self, repo: Path, *args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)

    def _scan(self, *paths: str) -> tuple[int, list[dict]]:
        out = StringIO()
        with redirect_stdout(out):
            code = keyprobe.main(["scan", *paths])
        for secret in self.k.values():
            self.assertNotIn(secret, out.getvalue())
        return code, _lines(out.getvalue())

    def test_histories_reflog_remotes_notebooks_big_files_and_relative_paths(self):
        k = self.k
        repo = self.root / "projects" / "bot"
        repo.mkdir(parents=True)
        self._git(repo, "init", "-q")
        (repo / "config.yaml").write_text(f"openrouter:\n  api_key: {k['openrouter']}\n")
        (repo / "gvars.py").write_text(f'API_KEY = "{k["alpaca_id"]}"\nAPI_SECRET_KEY = "{k["alpaca_secret"]}"\n')
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "add")
        (repo / "config.yaml").write_text("openrouter: {}\n")
        self._git(repo, "commit", "-qam", "remove")
        (repo / "draft.py").write_text(f'ANTHROPIC_API_KEY = "{k["anthropic"]}"\n')
        self._git(repo, "add", "draft.py")
        self._git(repo, "commit", "-qm", "draft")
        self._git(repo, "rm", "-q", "draft.py")
        self._git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", "draft gone")
        self._git(repo, "remote", "add", "origin", f"https://u:{k['hf']}@huggingface.co/x/y")
        (repo / "nb.ipynb").write_text(json.dumps({"cells": [{"source": [f'os.environ["GEMINI_API_KEY"] = "{k["google"]}"\n']}]}))
        (repo / "credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": k["oauth"]}}))
        (repo / "big.txt").write_text("filler line without secrets\n" * 220_000 + f"NPM_TOKEN={k['npm']}\n")
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            code, lines = self._scan("projects")
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0)
        self.assertEqual([(l["scope"], l.get("error")) for l in lines], [("history", None), ("git config", None), ("files", None)])
        services = [sorted(f["service"] for f in l["findings"]) for l in lines]
        self.assertEqual(services, [
            ["alpaca", "anthropic", "openrouter"],
            ["hugging-face"],
            ["alpaca", "anthropic", "google-cloud", "npm"],
        ])

    def test_repository_diff_programs_never_run(self):
        repo = self.root / "planted"
        repo.mkdir()
        marker = self.root / "ran"
        hook = self.root / "hook.sh"
        hook.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat "$1" 2>/dev/null\n')
        hook.chmod(0o700)
        self._git(repo, "init", "-q")
        (repo / "a.txt").write_text("one\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "one")
        (repo / "a.txt").write_text("two\n")
        self._git(repo, "commit", "-qam", "two")
        with (repo / ".git/config").open("a") as config:
            config.write(f'[diff "planted"]\n\ttextconv = {hook}\n[diff]\n\texternal = {hook}\n')
        (repo / ".git/info").mkdir(exist_ok=True)
        (repo / ".git/info/attributes").write_text("* diff=planted\n")
        code, _ = self._scan(str(repo))
        self.assertEqual(code, 0)
        self.assertFalse(marker.exists())

    def test_partial_clones_never_fetch_through_repository_settings(self):
        source, clone = self.root / "source", self.root / "clone"
        source.mkdir()
        self._git(source, "init", "-q")
        for n in range(3):
            (source / "a.txt").write_text(f"v{n}\n")
            self._git(source, "add", ".")
            self._git(source, "commit", "-qm", f"c{n}")
        self._git(source, "config", "uploadpack.allowFilter", "true")
        subprocess.run(["git", "-c", "protocol.file.allow=always", "clone", "-q", "--no-local", "--filter=blob:none",
                        f"file://{source}", str(clone)], check=True, capture_output=True)
        missing = subprocess.run(["git", "-C", str(clone), "rev-list", "--all", "--objects", "--missing=print"],
                                 check=True, capture_output=True, text=True).stdout
        self.assertTrue(any(line.startswith("?") for line in missing.splitlines()), "the clone must lack blobs")
        marker, hook = self.root / "ran", self.root / "hook.sh"
        hook.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
        hook.chmod(0o700)
        self._git(clone, "config", "remote.origin.url", "ssh://example.invalid/x")
        self._git(clone, "config", "core.sshCommand", str(hook))
        code, lines = self._scan(str(clone))
        self.assertFalse(marker.exists())
        self.assertEqual(code, 1)
        self.assertIn("logged problems", lines[0]["error"])

    def test_stashed_edits_merge_resolutions_and_sdk_named_alpaca_pairs(self):
        k, repo = self.k, self.root / "r"
        k["npm2"] = "npm_" + _rand(ALNUM, 36)
        k["alpaca_id2"] = "PK" + _rand(UPPER, 18)
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        (repo / "config.py").write_text("x = 1\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "base")
        with (repo / "config.py").open("a") as config:
            config.write(f'HF_TOKEN = "{k["hf"]}"\n')
        self._git(repo, "stash", "-q")
        self._git(repo, "checkout", "-q", "-b", "side")
        (repo / "side.txt").write_text("y\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "side")
        self._git(repo, "checkout", "-q", "main")
        (repo / "main.txt").write_text("z\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "main")
        self._git(repo, "merge", "-q", "--no-commit", "side")
        (repo / "merge.env").write_text(f"NPM_TOKEN={k['npm2']}\n")
        self._git(repo, "add", "merge.env")
        self._git(repo, "commit", "-qm", "merge")
        self._git(repo, "rm", "-q", "merge.env")
        self._git(repo, "commit", "-qm", "cleanup")
        (repo / ".env").write_text(f"APCA_API_KEY_ID={k['alpaca_id2']}\nAPCA_API_SECRET_KEY={k['alpaca_secret']}\n")
        code, lines = self._scan(str(repo))
        self.assertEqual(code, 0)
        history, _, files = lines
        self.assertEqual(sorted(f["service"] for f in history["findings"]), ["hugging-face", "npm"])
        self.assertEqual([(f["service"], f.get("secret_only")) for f in files["findings"]], [("alpaca", None)])

    def test_unreadable_files_and_broken_repositories_fail_their_scope(self):
        folder = self.root / "locked"
        (folder / "sub").mkdir(parents=True)
        (folder / "secret.env").write_text("x\n")
        (folder / "secret.env").chmod(0)
        (folder / "sub").chmod(0)
        self.addCleanup((folder / "sub").chmod, 0o700)
        code, lines = self._scan(str(folder))
        self.assertEqual(code, 1)
        self.assertIn("logged problems", lines[-1]["error"])
        (self.root / "broken/.git").mkdir(parents=True)
        code, lines = self._scan(str(self.root / "broken"))
        self.assertEqual(code, 1)
        self.assertIn("logged problems", lines[0]["error"])


if __name__ == "__main__":
    unittest.main()
