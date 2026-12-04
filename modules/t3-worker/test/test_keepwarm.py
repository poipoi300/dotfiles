"""Unit tests for home/.local/bin/t3-provider-keepwarm Antigravity and Codex probes.

Stubs `agy` and `codex` on PATH inside a temporary HOME; nothing touches the real system
or network.
Run from the repo root: python3 -I -B -m unittest discover -s modules/t3-worker/test
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "home/.local/bin/t3-provider-keepwarm"

FAKE_AGY = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    import os
    import pathlib
    import sys
    import time

    log_path = os.environ.get("AGY_STUB_LOG")
    if os.environ.get("AGY_STUB_EXIT_IMMEDIATELY") == "1":
        raise SystemExit(1)

    record = {
        "argv": sys.argv[1:],
        "force_file": os.environ.get("AGY_ACP_FORCE_FILE_STORAGE"),
        "wsl": os.environ.get("WSL_DISTRO_NAME"),
        "tmpdir": os.environ.get("TMPDIR"),
        "stripped_seen": {
            k: os.environ.get(k)
            for k in (
                "GEMINI_API_KEY",
                "GOOGLE_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "GOOGLE_CLOUD_PROJECT",
                "AGY_ACP_ENABLE_OAUTH",
                "AGY_ACP_CCPA_PROJECT",
                "GEMINI_HOME",
                "ELECTRON_RUN_AS_NODE",
                "CHROME_CRASHPAD_PIPE_NAME",
            )
            if k in os.environ
        },
        "methods": [],
        "closed_session": None,
    }

    def _flush() -> None:
        if log_path:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\\n")

    # Non-ACP subcommands (including `models`) must never be called by _probe_agy.
    if len(sys.argv) >= 2 and sys.argv[1] == "acp":
        gemini_dir = None
        app_data_dir = "antigravity-cli"
        i = 2
        while i < len(sys.argv):
            arg = sys.argv[i]
            if arg == "--gemini-dir" and i + 1 < len(sys.argv):
                gemini_dir = pathlib.Path(sys.argv[i + 1])
                i += 2
            elif arg == "--app-data-dir" and i + 1 < len(sys.argv):
                app_data_dir = sys.argv[i + 1]
                i += 2
            else:
                i += 1
        token_file = (gemini_dir or (pathlib.Path.home() / ".gemini")) / app_data_dir / "antigravity-oauth-token"
        authenticated = token_file.is_file() and token_file.read_text(encoding="utf-8").strip() == "valid"

        # Simulate unpacked files in TMPDIR to confirm caller reclaims them.
        if os.environ.get("TMPDIR"):
            (pathlib.Path(os.environ["TMPDIR"]) / "unpacked.bin").write_bytes(b"x" * 64)

        if os.environ.get("AGY_STUB_SPAWN_SLEEPER") == "1":
            import subprocess
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])

        if os.environ.get("AGY_STUB_HANG") == "1":
            _flush()
            time.sleep(10)
            raise SystemExit(0)

        for raw in sys.stdin:
            msg = json.loads(raw)
            req_id = msg.get("id")
            method = msg.get("method")
            record["methods"].append(method)
            if method == "initialize":
                reply = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}}
            elif method == "session/new":
                if authenticated:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "sessionId": "stub-session-42",
                            "models": {"availableModels": [{"modelId": "gemini-4-neon-high"}]},
                        },
                    }
                else:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": "Authentication required"},
                    }
            elif method == "session/close":
                record["closed_session"] = msg.get("params", {}).get("sessionId")
                reply = {"jsonrpc": "2.0", "id": req_id, "result": {}}
            else:
                continue
            print(json.dumps(reply), flush=True)
        _flush()
        raise SystemExit(0)

    _flush()
    raise SystemExit(2)
""")


def _load_module():
    loader = importlib.machinery.SourceFileLoader("t3_provider_keepwarm", str(SCRIPT))
    spec = importlib.util.spec_from_loader("t3_provider_keepwarm", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class KeepwarmProbeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="keepwarm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.log_file = self.tmp / "agy.log"
        self.agy = self.bin_dir / "agy"
        self.agy.write_text(FAKE_AGY, encoding="utf-8")
        self.agy.chmod(self.agy.stat().st_mode | stat.S_IXUSR)
        self.mod = _load_module()

    def _env(self, **extra: str) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.bin_dir), str(pathlib.Path(sys.executable).parent)]),
            "AGY_STUB_LOG": str(self.log_file),
            **extra,
        }

    def test_probes_t3_profile_via_acp_strips_api_keys_closes_session_and_cleans_tmpdir(self) -> None:
        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        (t3_profile / "antigravity-oauth-token").write_text("valid", encoding="utf-8")

        env = self._env(
            GEMINI_API_KEY="should-be-stripped",
            GOOGLE_API_KEY="should-be-stripped",
            WSL_DISTRO_NAME="Ubuntu",
        )
        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            status = self.mod._probe_agy(env)

        self.assertEqual(status, "ok")
        calls = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["argv"][:2], ["acp", "--stdio"])
        self.assertIn(str(t3_profile.parent), call["argv"])
        self.assertIn("antigravity-acp", call["argv"])
        self.assertEqual(call["force_file"], "1")
        self.assertIsNone(call["wsl"])
        self.assertEqual(call["stripped_seen"], {})
        self.assertEqual(call["methods"], ["initialize", "session/new", "session/close"])
        self.assertEqual(call["closed_session"], "stub-session-42")
        self.assertIsNotNone(call["tmpdir"])
        self.assertFalse(pathlib.Path(call["tmpdir"]).exists())

    def test_unauthenticated_profile_returns_unauthenticated(self) -> None:
        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        (t3_profile / "antigravity-oauth-token").write_text("expired", encoding="utf-8")

        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            status = self.mod._probe_agy(self._env())

        self.assertEqual(status, "unauthenticated")

    def test_hung_agy_reports_timeout(self) -> None:
        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        (t3_profile / "antigravity-oauth-token").write_text("valid", encoding="utf-8")

        with (
            mock.patch.object(pathlib.Path, "home", return_value=self.home),
            mock.patch.object(self.mod, "TIMEOUT_S", 0.3),
        ):
            status = self.mod._probe_agy(self._env(AGY_STUB_HANG="1"))

        self.assertEqual(status, "timeout")

    def test_early_exit_does_not_crash_agy_or_codex(self) -> None:
        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        (t3_profile / "antigravity-oauth-token").write_text("valid", encoding="utf-8")

        codex = self.bin_dir / "codex"
        codex.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        codex.chmod(codex.stat().st_mode | stat.S_IXUSR)

        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            self.assertEqual(self.mod._probe_agy(self._env(AGY_STUB_EXIT_IMMEDIATELY="1")), "unauthenticated")
            self.assertEqual(self.mod._probe_codex(self._env()), "unauthenticated")

    def test_deduplicates_symlinked_openbot_and_t3_tokens(self) -> None:
        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        token = t3_profile / "antigravity-oauth-token"
        token.write_text("valid", encoding="utf-8")

        openbot_profile = self.home / ".gemini/antigravity-acp"
        openbot_profile.mkdir(parents=True)
        (openbot_profile / "antigravity-oauth-token").symlink_to(token)

        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            status = self.mod._probe_agy(self._env())

        self.assertEqual(status, "ok")
        calls = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)

    def test_probes_multiple_independent_profiles(self) -> None:
        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        (t3_profile / "antigravity-oauth-token").write_text("valid", encoding="utf-8")

        cli_profile = self.home / ".gemini/antigravity-cli"
        cli_profile.mkdir(parents=True)
        (cli_profile / "antigravity-oauth-token").write_text("valid", encoding="utf-8")

        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            status = self.mod._probe_agy(self._env())

        self.assertEqual(status, "ok")
        calls = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 2)

    def test_missing_agy_returns_missing(self) -> None:
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        env = {"HOME": str(self.home), "PATH": str(empty_bin)}
        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            status = self.mod._probe_agy(env)
        self.assertEqual(status, "missing")

    def test_background_child_holding_stdout_does_not_hang_cleanup(self) -> None:
        import time

        t3_profile = self.home / ".t3/userdata/providers/antigravity/abc123/antigravity-acp"
        t3_profile.mkdir(parents=True)
        (t3_profile / "antigravity-oauth-token").write_text("valid", encoding="utf-8")

        start = time.monotonic()
        with mock.patch.object(pathlib.Path, "home", return_value=self.home):
            status = self.mod._probe_agy(self._env(AGY_STUB_SPAWN_SLEEPER="1"))
        elapsed = time.monotonic() - start

        self.assertEqual(status, "ok")
        self.assertLess(elapsed, 4.0)


if __name__ == "__main__":
    unittest.main()
