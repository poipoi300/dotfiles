"""Codex trust for the generated hooks, against a fake `codex app-server` that skips untrusted hooks."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest import mock

HOOKS = Path(os.path.abspath(__file__)).parents[1]
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(HOOKS.parent))

import codex_trust
import native
import register

FAKE_CODEX = r'''#!/usr/bin/env python3
import hashlib, json, os, re, subprocess, sys, tomllib
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
mode = Path(__file__).with_name("mode").read_text() if Path(__file__).with_name("mode").exists() else ""
def state():
    try:
        return tomllib.loads((home / "config.toml").read_text()).get("hooks", {}).get("state", {})
    except FileNotFoundError:
        return {}
def hooks():
    trusted, found = state(), []
    path = Path(os.path.realpath(home)) / "hooks.json"
    # A repository and a plugin that ship the very same hooks.
    sources = [(path, "user", None), (Path("/repo/.codex/hooks.json"), "project", None), (path, "plugin", "p@market")]
    for source_path, source, plugin in sources:
      for event, groups in json.loads(path.read_text())["hooks"].items():
        for g, group in enumerate(groups):
            for h, handler in enumerate(group["hooks"]):
                snake = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
                key = f"{plugin or source_path}:{snake}:{g}:{h}"
                digest = "sha256:" + hashlib.sha256(json.dumps([group.get("matcher"), handler]).encode()).hexdigest()
                saved = trusted.get(key, {}).get("trusted_hash")
                found.append({"key": key, "command": handler["command"], "sourcePath": str(source_path), "currentHash": digest,
                              "source": source, "pluginId": plugin, "handlerType": "command", "matcher": group.get("matcher"),
                              "eventName": event[0].lower() + event[1:], "timeoutSec": handler.get("timeout", 600),
                              "async": handler.get("async", False),
                              "trustStatus": "trusted" if saved == digest else "modified" if saved else "untrusted"})
    return found
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    print(json.dumps({"method": "some/notification", "params": {}}), flush=True)
    result = {}
    if mode == "broken":
        sys.exit(1)
    if mode == "null":
        print("null", flush=True)
    if mode == "chatty":
        while True:
            print("{}", flush=True)
    if mode == "clingy":  # a child that keeps stdout open after this process is gone
        subprocess.Popen(["sleep", "30"])
    if request["method"] == "hooks/list":
        result = {"data": [{"hooks": [] if mode in ("off", "errors") else hooks(),
                            "errors": [{"message": "unclosed array"}] if mode == "errors" else []}]}
    elif request["method"] == "config/batchWrite" and mode != "forgetful":
        records = state()
        for edit in request["params"]["edits"]:
            assert (edit["keyPath"], edit["mergeStrategy"]) == ("hooks.state", "upsert")
            records.update(edit["value"])
        (home / "config.toml").write_text("".join(
            f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(value['trusted_hash'])}\n"
            for key, value in records.items()))
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
'''


class CodexTrustTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="codex-trust-test-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name) / "home"
        self.bin = Path(scratch.name) / "bin"
        self.bin.mkdir()
        (self.home / ".claude").mkdir(parents=True)
        codex = self.bin / "codex"
        codex.write_text(FAKE_CODEX, encoding="utf-8")
        codex.chmod(0o755)
        for patcher in (mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}/usr/bin"}),
                        mock.patch.object(register.Path, "home", return_value=self.home)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_register(self, action: str) -> tuple[int, str]:
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            try:
                register.main([action])
            except SystemExit as stop:
                return int(stop.code or 0), output.getvalue()
        return 0, output.getvalue()

    def records(self) -> dict:
        return tomllib.loads((self.home / ".codex/config.toml").read_text())["hooks"]["state"]

    def test_sync_trusts_what_it_generated_and_check_fails_while_codex_skips_a_hook(self):
        self.assertEqual(self.run_register("sync")[0], 0)
        generated = sum(len(group["hooks"]) for groups in register.handlers(self.home, "codex").values() for group in groups)
        self.assertEqual(len(self.records()), generated)
        self.assertEqual(self.run_register("check")[0], 0)

        (self.home / ".codex/config.toml").write_text("")
        code, output = self.run_register("check")
        self.assertEqual(code, 1)
        self.assertIn(f"Codex skips {generated} shared hooks", output)

    def generated(self) -> dict:
        return register.handlers(self.home, "codex")

    def edit_hooks(self, change) -> None:
        path = self.home / ".codex/hooks.json"
        config = json.loads(path.read_text())
        change(config["hooks"])
        path.write_text(json.dumps(config))

    def test_only_the_generated_hooks_are_trusted(self):
        path = self.home / ".codex/hooks.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"hooks": {"Interrupt": [{"hooks": [{"type": "command", "command": "other"}]}]}}))
        self.run_register("sync")
        # Same command as ours, on another event; the fake adds copies from a repository and a plugin.
        command = register.hook_command(self.home, "codex")
        self.edit_hooks(lambda hooks: hooks["Interrupt"].append({"hooks": [{"type": "command", "command": command, "timeout": 5}]}))
        (self.home / ".codex/config.toml").write_text("")
        codex_trust.trust(self.home, self.generated())
        expected = sum(len(group["hooks"]) for groups in self.generated().values() for group in groups)
        self.assertEqual(len(self.records()), expected)
        self.assertTrue(all(key.startswith(f"{path}:") and ":interrupt:" not in key for key in self.records()))

    def test_an_edited_generated_hook_is_reported_and_not_trusted(self):
        for edit in (lambda hooks: hooks["PreToolUse"][0].update(matcher="^Nothing$"),
                     lambda hooks: hooks["PreToolUse"][0]["hooks"][0].update({"async": True}),
                     lambda hooks: hooks["PreToolUse"][0]["hooks"][0].update(timeout=1)):
            (self.home / ".codex/hooks.json").unlink(missing_ok=True)
            (self.home / ".agents/hooks/state/registrations.json").unlink(missing_ok=True)
            self.run_register("sync")
            (self.home / ".codex/config.toml").write_text("")
            self.edit_hooks(edit)
            with self.assertRaisesRegex(codex_trust.CodexTrustError, "did not load 1 of"):
                codex_trust.trust(self.home, self.generated())
            self.assertEqual((self.home / ".codex/config.toml").read_text(), "")

    def test_moved_home_is_healed_at_a_session_start(self):
        self.run_register("sync")
        command = register.hook_command(self.home, "codex")
        self.edit_hooks(lambda hooks: hooks.setdefault("Interrupt", []).append(
            {"hooks": [{"type": "command", "command": "untrusted by choice"}]}))
        self.assertFalse(codex_trust.lapsed(self.home, command))
        # Codex files records under the resolved folder, whatever link $HOME goes through.
        link = self.home.with_name("Linked")
        link.symlink_to(self.home)
        self.assertFalse(codex_trust.lapsed(link, command))
        config = self.home / ".codex/config.toml"
        config.write_text(config.read_text().replace(str(self.home), "/home/Old"))
        self.assertTrue(codex_trust.lapsed(self.home, command))
        with mock.patch.object(native, "ROOT", self.home / ".agents"), mock.patch.object(native, "budget", None):
            self.assertEqual(native.dispatch("claude", {"hook_event_name": "SessionStart"}), {})
        self.assertFalse(codex_trust.lapsed(self.home, command))

    def test_hooks_that_stay_off_are_reported_quickly_and_leave_nothing_behind(self):
        self.run_register("sync")
        (self.home / ".codex/config.toml").write_text("")
        for mode in ("broken", "forgetful", "off", "errors", "null", "chatty", "clingy"):
            (self.bin / "mode").write_text(mode)
            began = time.monotonic()
            with self.subTest(mode=mode), mock.patch.object(codex_trust, "TIMEOUT_SECONDS", 1.5), \
                 mock.patch.object(native, "ROOT", self.home / ".agents"), mock.patch.object(native, "budget", None):
                output = native.dispatch("claude", {"hook_event_name": "SessionStart"})
                if mode == "clingy":  # slow to let go, but it did its job
                    self.assertEqual(output, {})
                else:
                    self.assertIn("Tell the user", output["hookSpecificOutput"]["additionalContext"])
                    self.assertEqual(self.run_register("check")[0], 1)
                self.assertLess(time.monotonic() - began, 6)
        self.assertEqual(subprocess.run(["pgrep", "-f", str(self.bin / "codex")], capture_output=True).stdout, b"")

    def test_hooks_register_before_arcus_links_this_module(self):
        with mock.patch.object(register, "codex_trust", None):
            self.assertEqual(self.run_register("sync")[0], 0)
            self.assertEqual(self.run_register("check")[0], 0)
            self.assertIsNone(register.heal_codex_trust(self.home))

    def test_a_machine_without_codex_syncs_and_checks_cleanly(self):
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            self.assertEqual(self.run_register("sync")[0], 0)
            self.assertEqual(self.run_register("check")[0], 0)


if __name__ == "__main__":
    unittest.main()
