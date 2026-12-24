"""Grok and Antigravity hook payloads, replies and registrations.

The payload fixtures are trimmed copies of what Grok Build 1.0.77 and Antigravity CLI 1.5.13 sent
to a logging hook, including from sessions T3 Code started.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parents[2]
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "hooks" / "tests"))
import _isolation
import behavior
import model_guard
import native
import register

needs_rtk = unittest.skipUnless(shutil.which("rtk"), "rtk is not installed")
needs_engine = unittest.skipUnless(behavior.impeccable_engine(ROOT / "skills" / "impeccable"),
                                   "the impeccable engine is not installed")

DENY = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                               "permissionDecisionReason": "fixture reason"}}


def setUpModule():
    # The hooks read the T3 thread the agent runs in; a test run inside a T3 thread must not see it.
    env = patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("T3CODE_THREAD_ID", None)
    _isolation.isolate_hook_module(native, "provider-hooks-test-")


def _seed_rates(home: Path) -> None:
    rates = home / ".t3/userdata/usage-model-rates.json"
    rates.parent.mkdir(parents=True, exist_ok=True)
    rates.write_text(json.dumps({"document": {
        "claude-fable-5-2": {"input_cost_per_token": 8e-6, "output_cost_per_token": 40e-6,
                             "cache_read_input_token_cost": 2e-7, "cache_creation_input_token_cost": 10e-6,
                             "max_input_tokens": 1_000_000},
        "claude-haiku-5-5": {"input_cost_per_token": 1e-7, "output_cost_per_token": 5e-7,
                             "cache_read_input_token_cost": 1e-8, "cache_creation_input_token_cost": 1.25e-7,
                             "max_input_tokens": 1_000_000},
        "gpt-6.2-astra": {"input_cost_per_token": 8e-6, "output_cost_per_token": 40e-6,
                          "cache_read_input_token_cost": 4e-7, "cache_creation_input_token_cost": 10e-6,
                          "max_input_tokens": 258_400},
    }}), encoding="utf-8")


def grok(tool: str, tool_input: dict, event: str = "PreToolUse", **extra) -> dict:
    snake = {"PreToolUse": "pre_tool_use", "PostToolUse": "post_tool_use", "Stop": "stop"}[event]
    payload = {"hookEventName": snake, "hook_event_name": event, "sessionId": "s", "session_id": "s",
               "cwd": "/tmp", "permissionMode": "bypassPermissions", **extra}
    if event != "Stop":
        payload.update(toolName=tool, tool_name=tool, toolInput=tool_input, tool_input=tool_input,
                       toolInputTruncated=False)
    return payload


def antigravity(name: str, args: dict, event: str = "PreToolUse", **extra) -> dict:
    payload = {"conversationId": "c", "cwd": "/tmp", "hookEventName": event, "modelName": "gemini-4-neon-high",
               "workspacePaths": ["/tmp"], "stepIdx": 2,
               "toolCall": {"id": "call_1", "name": name, "args": args}, **extra}
    return payload


class GrokTests(unittest.TestCase):
    def test_delegated_child_cannot_fork_with_wrapped_transfer_input(self):
        tool = "t3-code__t3_thread_transfer"
        payload = grok(tool, {"tool_name": tool, "tool_input": {"action": "fork"}}, last_user_input=(
            '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
            "Check the hook tests."
        ))
        denied = native.dispatch("grok", payload)
        self.assertEqual(denied.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_shell_calls_reach_the_route_guard_as_bash(self):
        payload = grok("run_terminal_command", {"command": "git push origin main", "description": "push"})
        with patch.object(native.vcs_guard, "guard", return_value=DENY) as guard:
            self.assertEqual(native.dispatch("grok", payload), DENY)
        seen = guard.call_args.args[0]
        self.assertEqual(seen["tool_name"], "Bash")
        self.assertEqual(seen["tool_input"]["command"], "git push origin main")

    def test_the_route_guard_judges_the_directory_the_command_runs_in(self):
        payload = grok("run_terminal_command", {"command": "git push origin main", "cwd": "repo"})
        with patch.object(native.vcs_guard, "guard", return_value=None) as guard:
            native.dispatch("grok", payload)
        self.assertEqual(guard.call_args.args[0]["cwd"], "/tmp/repo")
        with patch.object(native.vcs_guard, "guard", return_value=None) as guard:
            native.dispatch("grok", grok("run_terminal_command", {"command": "git status"}))
        self.assertEqual(guard.call_args.args[0]["cwd"], "/tmp")

    def test_claude_registrations_run_by_grok_do_nothing(self):
        # Grok's Claude compatibility runs ~/.claude/settings.json hooks too; it has its own.
        payload = grok("run_terminal_command", {"command": "git push origin main"})
        with patch.object(native.vcs_guard, "guard", return_value=DENY) as guard:
            self.assertEqual(native.dispatch("claude", payload), {})
            with patch.dict(os.environ, {"GROK_HOOK_EVENT": "pre_tool_use"}):
                self.assertEqual(native.dispatch("claude", {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                                            "tool_input": {"command": "x"}}), {})
        guard.assert_not_called()

    def test_ultra_delegates_require_opt_in_through_use_tool_nesting(self):
        # Grok calls a deferred MCP tool with its arguments nested one level down.
        with tempfile.TemporaryDirectory(prefix="grok-rates-") as td:
            home = Path(td)
            _seed_rates(home)
            nested = {"tool_name": "t3-code__delegate_task",
                      "tool_input": {"task": "x", "target": {"providerInstanceId": "claudeAgent", "model": "claude-fable-5-2"}}}
            healthy = {"mem_avail_gib": 32.0, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 24.0, "shm_total_gib": 46.0}
            with patch.object(Path, "home", return_value=home), \
                 patch.object(model_guard, "routing", None), \
                 patch.object(model_guard, "_host_resources", return_value=healthy):
                output = native.dispatch("grok", grok("t3-code__delegate_task", nested))
                self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("[ultra:", output["hookSpecificOutput"]["permissionDecisionReason"])
                output = native.dispatch("grok", grok("spawn_subagent", {"prompt": "x", "model": "fable"}))
                self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
                opted_in = {**nested, "tool_input": {"task": "[ultra: critical] x",
                                                     "target": {"providerInstanceId": "claudeAgent", "model": "claude-fable-5-2"}}}
                output = native.dispatch("grok", grok("t3-code__delegate_task", opted_in))
                self.assertNotIn("permissionDecision", output.get("hookSpecificOutput", {}))
                allowed = {**nested, "tool_input": {"task": "x", "target": {"model": "claude-haiku-5-5"}}}
                output = native.dispatch("grok", grok("t3-code__delegate_task", allowed))
                self.assertNotIn("permissionDecision", output.get("hookSpecificOutput", {}))
                send_nested = {"tool_name": "t3-code__t3_thread_send",
                               "tool_input": {"threadId": "thread:delegated-task:review-9-r1", "message": "Round 2 review"}}
                output = native.dispatch("grok", grok("t3-code__t3_thread_send", send_nested))
                self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("fresh delegate_task", output["hookSpecificOutput"]["permissionDecisionReason"])
                cfg_nested = {"tool_name": "t3-code__t3_thread_configure",
                              "tool_input": {"modelSelection": {"model": "claude-opus-5-5", "options": {"effort": "max"}}}}
                output = native.dispatch("grok", grok("t3-code__t3_thread_configure", cfg_nested))
                self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("xhigh", output["hookSpecificOutput"]["permissionDecisionReason"])

    @needs_rtk
    def test_rtk_rewrite_keeps_grok_arguments(self):
        payload = grok("run_terminal_command", {"command": "git status", "description": "status"})
        output = native.dispatch("grok", payload)["hookSpecificOutput"]
        self.assertEqual(output["updatedInput"], {"command": "rtk git status", "description": "status"})

    def test_truncated_shell_input_is_denied_because_its_end_is_unseen(self):
        payload = {**grok("run_terminal_command", {"command": "cat <<EOF\n... [truncated]"}), "toolInputTruncated": True}
        output = native.dispatch("grok", payload)["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertEqual(output["permissionDecisionReason"], native.GROK_TRUNCATED)
        # Without the field nothing is known: no denial, and no rewrite either.
        unknown = grok("run_terminal_command", {"command": "git status"})
        del unknown["toolInputTruncated"]
        with patch.object(native.vcs_guard, "guard", return_value=None):
            self.assertNotIn("permissionDecision", native.dispatch("grok", unknown).get("hookSpecificOutput", {}))
        with tempfile.TemporaryDirectory(prefix="grok-trunc-") as td:
            home = Path(td)
            _seed_rates(home)
            nested = {"tool_name": "t3-code__delegate_task", "tool_input": {"task": "x" * 5000, "target": {"model": "fable"}}}
            with patch.object(Path, "home", return_value=home), patch.object(model_guard, "routing", None):
                denied = native.dispatch("grok", {**grok("t3-code__delegate_task", nested), "toolInputTruncated": True})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[ultra:", denied["hookSpecificOutput"]["permissionDecisionReason"])

    def test_route_reminder_after_a_shell_call(self):
        payload = grok("run_terminal_command", {"command": "gh pr create"}, "PostToolUse", tool_response="url")
        context = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "carry it"}}
        with patch.object(native.vcs_guard, "remind", return_value=context) as remind:
            self.assertEqual(native.dispatch("grok", payload), context)
        self.assertEqual(remind.call_args.args[0]["tool_name"], "Bash")
        self.assertEqual(native.dispatch("grok", grok("read_file", {"path": "x"}, "PostToolUse")), {})

    def test_grok_usage_injected_once_per_main_session_after_guards_pass(self):
        with tempfile.TemporaryDirectory(prefix="grok-usage-") as td:
            root = Path(td)
            startup = unittest.mock.Mock(return_value="[Budget fixture]")
            with patch.object(native, "ROOT", root), \
                 patch.object(native, "budget", types.SimpleNamespace(startup=startup)), \
                 patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WPO_SESSION", None)
                # Denied call must NOT consume the one-shot usage marker.
                _seed_rates(root)
                denied_call = grok("spawn_subagent", {"prompt": "x", "model": "fable"}, session_id="s-1")
                with patch.object(Path, "home", return_value=root), patch.object(model_guard, "routing", None):
                    denied = native.dispatch("grok", denied_call)
                self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
                startup.assert_not_called()

                # Subagents skip usage injection.
                subagent = grok("read_file", {"path": "x"}, session_id="s-sub", subagentType="explore")
                self.assertEqual(native.dispatch("grok", subagent), {})
                startup.assert_not_called()

                # First allowed call in main session injects usage; second call does not.
                first = native.dispatch("grok", grok("read_file", {"path": "x"}, session_id="s-1"))
                self.assertEqual(first["hookSpecificOutput"]["hookEventName"], "PreToolUse")
                self.assertEqual(first["hookSpecificOutput"]["additionalContext"], "[Budget fixture]")
                startup.assert_called_once()

                second = native.dispatch("grok", grok("read_file", {"path": "y"}, session_id="s-1"))
                self.assertEqual(second, {})
                startup.assert_called_once()

                # WPO sessions skip injection.
                with patch.dict(os.environ, {"WPO_SESSION": "1"}):
                    self.assertEqual(native.dispatch("grok", grok("read_file", {"path": "z"}, session_id="s-wpo")), {})
                startup.assert_called_once()

                # Interrupted startup (e.g. timeout kill) does not permanently consume the marker.
                flaky = unittest.mock.Mock(side_effect=[KeyboardInterrupt("killed"), "[Budget recovered]"])
                with patch.object(native, "budget", types.SimpleNamespace(startup=flaky)):
                    with self.assertRaises(KeyboardInterrupt):
                        native.dispatch("grok", grok("read_file", {"path": "a"}, session_id="s-retry"))
                    recovered = native.dispatch("grok", grok("read_file", {"path": "b"}, session_id="s-retry"))
                self.assertEqual(recovered["hookSpecificOutput"]["additionalContext"], "[Budget recovered]")
                self.assertEqual(flaky.call_count, 2)

    @needs_rtk
    def test_grok_first_shell_call_combines_rtk_rewrite_and_usage_context(self):
        with tempfile.TemporaryDirectory(prefix="grok-rtk-usage-") as td:
            with patch.object(native, "ROOT", Path(td)), \
                 patch.object(native, "budget", types.SimpleNamespace(startup=lambda cwd: "[Budget fixture]")):
                out = native.dispatch("grok", grok("run_terminal_command", {"command": "git status"}, session_id="s-rtk"))
            specific = out["hookSpecificOutput"]
            self.assertEqual(specific["updatedInput"]["command"], "rtk git status")
            self.assertEqual(specific["additionalContext"], "[Budget fixture]")

    def test_grok_edit_tools_reach_design_hook_without_mutating_caller_payload(self):
        feedback = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "fix contrast"}}
        with tempfile.TemporaryDirectory(prefix="grok-design-") as td:
            with patch.object(native, "ROOT", Path(td)), \
                 patch.object(behavior, "design_hook", return_value=feedback) as design:
                for tool, tool_input, expected_tool, expected_key, expected_val in (
                    ("search_replace", {"file_path": "/tmp/a.html", "old_string": "a", "new_string": "b"},
                     "Edit", "file_path", "/tmp/a.html"),
                    ("search_replace", {"filePath": "/tmp/camel.html"}, "Edit", "file_path", "/tmp/camel.html"),
                    ("hashline_edit", {"file_path": "/tmp/h.css", "edits": []}, "Edit", "file_path", "/tmp/h.css"),
                    ("write", {"file_path": "/tmp/w.tsx", "content": "<div/>"}, "Write", "file_path", "/tmp/w.tsx"),
                    ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: a.html\n*** End Patch"},
                     "apply_patch", "command", "*** Begin Patch\n*** Update File: a.html\n*** End Patch"),
                ):
                    with self.subTest(tool=tool, tool_input=tool_input):
                        original_input = dict(tool_input)
                        payload = grok(tool, tool_input, "PostToolUse")
                        self.assertEqual(native.dispatch("grok", payload), feedback)
                        self.assertEqual(tool_input, original_input)
                        provider_arg, shaped_arg, _ = design.call_args.args
                        self.assertEqual(provider_arg, "grok")
                        self.assertEqual(shaped_arg["tool_name"], expected_tool)
                        self.assertEqual(shaped_arg["toolName"], tool)
                        self.assertEqual(shaped_arg["tool_input"][expected_key], expected_val)

                # Empty tool_name and null tool_input fall back cleanly to camelCase toolName / toolInput.
                camel_only = {"hookEventName": "post_tool_use", "sessionId": "s", "cwd": "/tmp",
                              "tool_name": "", "toolName": "search_replace",
                              "tool_input": None, "toolInput": {"filePath": "/tmp/empty-snake.html"}}
                self.assertEqual(native.dispatch("grok", camel_only), feedback)
                self.assertEqual((design.call_args.args[1]["tool_name"], design.call_args.args[1]["tool_input"]["file_path"]),
                                 ("Edit", "/tmp/empty-snake.html"))
                deleg = native.canonical("grok", {"hookEventName": "pre_tool_use", "tool_name": "spawn_subagent",
                                                  "tool_input": None, "toolInput": {"prompt": "hi", "model": "fable"}})
                self.assertEqual((deleg["tool_name"], deleg["tool_input"]["model"]), ("Task", "fable"))

                # Failed edit calls are skipped (both camelCase and snake_case error flags).
                design.reset_mock()
                self.assertEqual(native.dispatch("grok", grok("search_replace", {"file_path": "/tmp/a.html"},
                                                              "PostToolUse", error="no match")), {})
                self.assertEqual(native.dispatch("grok", grok("search_replace", {"file_path": "/tmp/a.html"},
                                                              "PostToolUse", isError=True)), {})
                self.assertEqual(native.dispatch("grok", grok("search_replace", {"file_path": "/tmp/a.html"},
                                                              "PostToolUse", is_error=True)), {})
                design.assert_not_called()

            # Marker write failure must not suppress design feedback.
            with patch.object(native, "ROOT", Path(td)), \
                 patch.object(behavior, "record_marker", side_effect=OSError("ro")), \
                 patch.object(behavior, "design_hook", return_value=feedback):
                self.assertEqual(native.dispatch("grok", grok("search_replace", {"file_path": "/tmp/a.html"},
                                                              "PostToolUse")), feedback)

    def test_grok_stop_filters_shutdown_and_subagents_and_maps_stop_hook_active(self):
        feedback = {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "deep finding"}}
        with tempfile.TemporaryDirectory(prefix="grok-stop-") as td:
            with patch.object(native, "ROOT", Path(td)), \
                 patch.object(behavior, "design_hook", return_value=feedback) as design:
                # Observe-only shutdown stop and subagent stops (camelCase and snake_case) are skipped.
                self.assertEqual(native.dispatch("grok", grok("", {}, "Stop", reason="shutdown", stopHookActive=False)), {})
                self.assertEqual(native.dispatch("grok", grok("", {}, "Stop", reason="end_turn", subagentType="explore")), {})
                self.assertEqual(native.dispatch("grok", grok("", {}, "Stop", reason="end_turn", subagent_type="explore")), {})
                design.assert_not_called()

                # Normal end_turn stop passes stop_hook_active=False and returns engine feedback verbatim.
                end_turn = grok("", {}, "Stop", reason="end_turn", stopHookActive=False)
                self.assertEqual(native.dispatch("grok", end_turn), feedback)
                self.assertIs(design.call_args.args[1]["stop_hook_active"], False)
                # Claude adapter ignores Grok Stop payloads (no double-firing through Claude compat).
                self.assertEqual(native.dispatch("claude", end_turn), {})

                # Continuation stop maps stopHookActive=True -> stop_hook_active=True and suppresses any block/context output.
                cont = grok("", {}, "Stop", reason="end_turn", stopHookActive=True)
                self.assertEqual(native.dispatch("grok", cont), {})
                self.assertIs(design.call_args.args[1]["stop_hook_active"], True)

            # Engine failure during continuation stop returns {} instead of a fallback systemMessage.
            with patch.object(native, "ROOT", Path(td)), \
                 patch.object(behavior, "design_hook", side_effect=OSError("boom")):
                self.assertEqual(native.dispatch("grok", grok("", {}, "Stop", reason="end_turn", stopHookActive=True)), {})
                err = native.dispatch("grok", grok("", {}, "Stop", reason="end_turn", stopHookActive=False))
                self.assertIn("systemMessage", err)

    @needs_engine
    def test_real_engine_grok_edits_apply_patch_and_stop_deep_pass(self):
        with tempfile.TemporaryDirectory(prefix="grok-engine-") as td:
            root = Path(td)
            fake_root = root / "agents"
            fake_root.mkdir()
            (fake_root / "skills").symlink_to(ROOT / "skills", target_is_directory=True)
            page = root / "page.html"
            page.write_text(
                '<!doctype html><html><head><style>'
                'body { font-family: "Inter", sans-serif; }'
                'h1 { background: linear-gradient(red, blue); background-clip: text; color: transparent; }'
                '</style></head><body><h1>Hello</h1></body></html>\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"HOME": td}), patch.object(native, "ROOT", fake_root):
                # search_replace triggers immediate gradient-text finding.
                ptu = native.dispatch("grok", grok(
                    "search_replace", {"file_path": "page.html", "old_string": "a", "new_string": "b"},
                    "PostToolUse", cwd=td, session_id="grok-e2e", sessionId="grok-e2e",
                ))
                self.assertIn("gradient-text", ptu["hookSpecificOutput"]["additionalContext"])
                # shutdown Stop is skipped and does not consume the deep pass.
                self.assertEqual(native.dispatch("grok", grok(
                    "", {}, "Stop", cwd=td, session_id="grok-e2e", sessionId="grok-e2e",
                    reason="shutdown", stopHookActive=False,
                )), {})
                # end_turn Stop runs the deep pass and surfaces overused-font (not duplicate gradient-text).
                stop = native.dispatch("grok", grok(
                    "", {}, "Stop", cwd=td, session_id="grok-e2e", sessionId="grok-e2e",
                    reason="end_turn", stopHookActive=False,
                ))
                self.assertIn("overused-font", stop["hookSpecificOutput"]["additionalContext"])
                self.assertNotIn("gradient-text", stop["hookSpecificOutput"]["additionalContext"])
                # stopHookActive=True stops cleanly with no repeat loop.
                again = native.dispatch("grok", grok(
                    "", {}, "Stop", cwd=td, session_id="grok-e2e", sessionId="grok-e2e",
                    reason="end_turn", stopHookActive=True,
                ))
                self.assertEqual(again, {})
                # Grok apply_patch sends `patch` (normalized to `command` for impeccable).
                patched = native.dispatch("grok", grok(
                    "apply_patch",
                    {"patch": f"*** Begin Patch\n*** Update File: {page}\n@@\n+x\n*** End Patch"},
                    "PostToolUse", cwd=td, session_id="grok-patch-e2e", sessionId="grok-patch-e2e",
                ))
                self.assertIn("gradient-text", patched["hookSpecificOutput"]["additionalContext"])


class AntigravityTests(unittest.TestCase):
    def run_cli(self, stdin: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", "-B", str(ROOT / "hooks/native.py"), "antigravity"],
                              check=False, input=stdin, capture_output=True, text=True, timeout=10)

    def test_denials_use_antigravity_decisions(self):
        payload = antigravity("run_command", {"CommandLine": "git push origin main", "WaitMsBeforeAsync": 5000})
        with patch.object(native.vcs_guard, "guard", return_value=DENY) as guard:
            self.assertEqual(native.dispatch("antigravity", payload), {"decision": "deny", "reason": "fixture reason"})
        seen = guard.call_args.args[0]
        self.assertEqual((seen["tool_name"], seen["tool_input"], seen["cwd"]), ("Bash", {"command": "git push origin main"}, "/tmp"))
        with patch.object(native.vcs_guard, "guard", return_value=None) as guard:
            native.dispatch("antigravity", antigravity("run_command", {"CommandLine": "git push", "Cwd": "/srv/repo"}))
        self.assertEqual(guard.call_args.args[0]["cwd"], "/srv/repo")
        with tempfile.TemporaryDirectory(prefix="agy-rates-") as td:
            home = Path(td)
            _seed_rates(home)
            delegate = antigravity("mcp_t3-code_delegate_task", {"task": "x", "toolSummary": "s",
                                                                 "target": {"model": "claude-fable-5-2"}})
            healthy = {"mem_avail_gib": 32.0, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 24.0, "shm_total_gib": 46.0}
            with patch.object(Path, "home", return_value=home), \
                 patch.object(model_guard, "routing", None), \
                 patch.object(model_guard, "_host_resources", return_value=healthy):
                res = native.dispatch("antigravity", delegate)
                self.assertEqual(res["decision"], "deny")
                self.assertIn("[ultra:", res["reason"])
                # Explicit [ultra: ...] opt-in is allowed.
                opted = antigravity("mcp_t3-code_delegate_task", {"task": "[ultra: hard bug] x", "toolSummary": "s",
                                                                  "target": {"model": "claude-fable-5-2"}})
                self.assertEqual(native.dispatch("antigravity", opted), {})

        # Antigravity 3p parent cannot inherit into invoke_subagent; Gemini parent or explicit flash is allowed.
        sub_3p = {**antigravity("invoke_subagent", {"Model": "inherit", "Prompt": "x"}), "modelName": "claude-opus-5-5"}
        res_3p = native.dispatch("antigravity", sub_3p)
        self.assertEqual(res_3p["decision"], "deny")
        self.assertIn("3p", res_3p["reason"])
        sub_3p_explicit = {**antigravity("invoke_subagent", {"Model": "flash", "Prompt": "x"}), "modelName": "claude-opus-5-5"}
        self.assertEqual(native.dispatch("antigravity", sub_3p_explicit), {})
        sub_gem = antigravity("invoke_subagent", {"Model": "inherit", "Prompt": "x"})
        self.assertEqual(native.dispatch("antigravity", sub_gem), {})

    def test_no_opinion_prints_nothing_because_an_empty_object_denies(self):
        result = self.run_cli(json.dumps(antigravity("run_command", {"CommandLine": "echo hi"})))
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        result = self.run_cli("secret-fixture-not-json")
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertNotIn("secret-fixture", result.stderr)

    def test_session_start_injects_usage_as_a_system_message(self):
        start = {**antigravity("x", {}, "SessionStart"), "toolCall": None}
        with tempfile.TemporaryDirectory(prefix="agy-start-") as td:
            with patch.object(native, "ROOT", Path(td)), \
                 patch.object(native, "budget", types.SimpleNamespace(startup=lambda cwd: "Usage: fixture")):
                self.assertEqual(native.dispatch("antigravity", start),
                                 {"injectSteps": [{"systemMessage": {"systemMessage": "Usage: fixture"}}]})
            with patch.object(native, "ROOT", Path(td)), patch.object(native, "budget", None):
                self.assertEqual(native.dispatch("antigravity", start), {})

    def test_pre_invocation_refreshes_antigravity_budget_only_when_stale(self):
        with tempfile.TemporaryDirectory(prefix="agy-mid-") as td:
            root = Path(td)
            startup = unittest.mock.Mock(side_effect=["[Budget start]", "[Budget refreshed]"])
            start = {**antigravity("x", {}, "SessionStart"), "conversationId": "agy-conv-1", "toolCall": None}
            pre_inv = {"conversationId": "agy-conv-1", "cwd": "/tmp", "hookEventName": "PreInvocation",
                       "modelName": "gemini-4-neon-high", "invocationNum": 2}
            with patch.object(native, "ROOT", root), \
                 patch.object(native, "budget", types.SimpleNamespace(startup=startup)):
                first = native.dispatch("antigravity", start)
                self.assertEqual(first, {"injectSteps": [{"systemMessage": {"systemMessage": "[Budget start]"}}]})
                # Fresh marker -> PreInvocation stays silent (no duplicate injection).
                self.assertEqual(native.dispatch("antigravity", pre_inv), {})
                self.assertEqual(startup.call_count, 1)
                # Expire marker -> PreInvocation injects refreshed budget snapshot.
                marker = native._session_budget_marker("antigravity", "agy-conv-1")
                marker.write_text(json.dumps({"at": 1.0}), encoding="utf-8")
                refreshed = native.dispatch("antigravity", pre_inv)
                self.assertEqual(refreshed, {"injectSteps": [{"systemMessage": {"systemMessage": "[Budget refreshed]"}}]})
                self.assertEqual(startup.call_count, 2)
                # Immediately after refresh, PreInvocation is quiet again.
                self.assertEqual(native.dispatch("antigravity", pre_inv), {})

    def test_antigravity_council_child_cannot_spawn_subagents_but_parent_can(self):
        child_input = (
            "<t3_code_instructions>As a subagent or child, do the work yourself. Start no subagents.</t3_code_instructions>\n"
            "<user_request>\n"
            '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
            "You are an independent Panel Council reviewer. Do NOT delegate to any subagent.\n"
            "</user_request>"
        )
        parent_input = (
            "<t3_code_instructions>As a subagent or child, do the work yourself. Start no subagents.</t3_code_instructions>\n"
            "<user_request>\nBuild the service and run a council review.\n</user_request>"
        )
        child_call = {**antigravity("invoke_subagent", {"Model": "flash", "Prompt": "check db"}), "lastUserInput": child_input}
        denied = native.dispatch("antigravity", child_call)
        self.assertEqual(denied["decision"], "deny")
        self.assertIn("must not spawn subagents", denied["reason"])

        parent_call = {**antigravity("invoke_subagent", {"Model": "flash", "Prompt": "check db"}), "lastUserInput": parent_input}
        self.assertEqual(native.dispatch("antigravity", parent_call), {})

        # Antigravity delegate_task with Claude effort=max and t3_thread_send to a review thread are both denied.
        max_call = antigravity("mcp_t3-code_delegate_task", {
            "task": "build feature", "toolSummary": "Build feature",
            "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "max"}},
        })
        denied_max = native.dispatch("antigravity", max_call)
        self.assertEqual(denied_max["decision"], "deny")
        self.assertIn("xhigh", denied_max["reason"])

        send_rev = antigravity("mcp_t3-code_t3_thread_send", {
            "threadId": "thread:delegated-task:review-105-r1",
            "message": "Round 2 review of #171", "toolSummary": "Send re-review",
        })
        denied_send = native.dispatch("antigravity", send_rev)
        self.assertEqual(denied_send["decision"], "deny")
        self.assertIn("fresh delegate_task", denied_send["reason"])

        # Direct T3 MCP tool aliases (Codex `mcp__t3_code_direct__*` / Claude `mcp__t3-code-direct__*`)
        # match `model_guard.MATCHER` and enforce identical guards through `native.dispatch`.
        for provider, tool_name in (
            ("codex", "mcp__t3_code_direct__delegate_task"),
            ("claude", "mcp__t3-code-direct__delegate_task"),
        ):
            self.assertRegex(tool_name, model_guard.MATCHER)
            denied_direct = native.dispatch(provider, {
                "hook_event_name": "PreToolUse",
                "tool_name": tool_name,
                "tool_input": {
                    "task": "build feature",
                    "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "max"}},
                },
            })
            self.assertEqual(denied_direct.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", (provider, tool_name))
        for provider, send_tool in (
            ("codex", "mcp__t3_code_direct__t3_thread_send"),
            ("claude", "mcp__t3-code-direct__t3_thread_send"),
        ):
            self.assertRegex(send_tool, model_guard.MATCHER)
            denied_direct_send = native.dispatch(provider, {
                "hook_event_name": "PreToolUse",
                "tool_name": send_tool,
                "tool_input": {"threadId": "thread:delegated-task:review-105-r1", "message": "Round 2 review of #171"},
            })
            self.assertEqual(denied_direct_send.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", (provider, send_tool))

        # Antigravity native send_message enforces the 5-round cap on spawned reviewer subagents,
        # while ignoring failed TOOL_RESPONSE status=ERROR turns so a retry of round 5 succeeds (R12).
        with tempfile.TemporaryDirectory(prefix="agy-rev-cont-") as td:
            home = Path(td)
            tr = home / "transcript.jsonl"
            steps = [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [
                    {"id": "c1", "name": "invoke_subagent", "arguments": {
                        "TypeName": "reviewer", "Role": "Review #42 R1", "Prompt": "Review #42.",
                    }}
                ]},
                {"step_index": 2, "type": "TOOL_RESPONSE", "tool_call_id": "c1",
                 "content": '{"conversationId": "conv-rev-42"}'},
            ]
            for idx in range(2, 5):  # turns 2, 3, 4 succeed (4 successful turns total)
                steps.append({"step_index": idx * 2, "type": "PLANNER_RESPONSE", "tool_calls": [
                    {"id": f"m{idx}", "name": "send_message", "arguments": {
                        "Recipient": "conv-rev-42", "Message": f"Re-review round {idx}.",
                    }}
                ]})
                steps.append({"step_index": idx * 2 + 1, "type": "TOOL_RESPONSE", "tool_call_id": f"m{idx}", "content": "ok"})
            # Round 5 attempt fails with TOOL_RESPONSE status=ERROR -> must NOT count against cap!
            steps.append({"step_index": 10, "type": "PLANNER_RESPONSE", "tool_calls": [
                {"id": "m5_err", "name": "send_message", "arguments": {
                    "Recipient": "conv-rev-42", "Message": "Re-review round 5.",
                }}
            ]})
            steps.append({"step_index": 11, "type": "TOOL_RESPONSE", "tool_call_id": "m5_err",
                          "status": "ERROR", "content": "transient timeout"})
            tr.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
            with patch.object(Path, "home", return_value=home):
                retry_r5 = {**antigravity("send_message", {"Recipient": "conv-rev-42", "Message": "Retry round 5."}),
                            "transcriptPath": str(tr)}
                self.assertEqual(native.dispatch("antigravity", retry_r5), {})
                # Once round 5 succeeds, round 6 is denied.
                steps.append({"step_index": 12, "type": "PLANNER_RESPONSE", "tool_calls": [
                    {"id": "m5_ok", "name": "send_message", "arguments": {
                        "Recipient": "conv-rev-42", "Message": "Retry round 5.",
                    }}
                ]})
                steps.append({"step_index": 13, "type": "TOOL_RESPONSE", "tool_call_id": "m5_ok", "content": "ok"})
                tr.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
                cont = {**antigravity("send_message", {"Recipient": "conv-rev-42", "Message": "Verify R5 fixes."}),
                        "transcriptPath": str(tr)}
                denied_cont = native.dispatch("antigravity", cont)
                self.assertEqual(denied_cont["decision"], "deny")
                self.assertIn("[extend-review:", denied_cont["reason"])

    def test_antigravity_edit_post_tool_use_queues_silently_and_delivers_on_pre_invocation(self):
        finding = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "[impeccable@1] Fix contrast"}}
        with tempfile.TemporaryDirectory(prefix="agy-design-") as td:
            root = Path(td)
            previous_umask = os.umask(0o000)
            try:
                with patch.object(native, "ROOT", root), \
                     patch.object(native, "budget", None), \
                     patch.object(behavior, "design_hook", return_value=finding) as design:
                    # edit_file with empty cwd falls back to workspacePaths[0] and maps Path -> file_path.
                    edit_payload = antigravity("edit_file", {"Path": "/ws/view.html"}, "PostToolUse",
                                               conversationId="conv-1", cwd="", workspacePaths=["/ws"])
                    self.assertEqual(native.dispatch("antigravity", edit_payload), {})
                    seen = design.call_args.args[1]
                    self.assertEqual((seen["tool_name"], seen["tool_input"]["file_path"], seen["cwd"]),
                                     ("Edit", "/ws/view.html", "/ws"))

                    # write_file with error is skipped.
                    design.reset_mock()
                    err_payload = antigravity("write_file", {"Path": "/ws/b.html"}, "PostToolUse",
                                              conversationId="conv-1", error="disk full")
                    self.assertEqual(native.dispatch("antigravity", err_payload), {})
                    design.assert_not_called()

                    # Missing conversationId does not write a shared queue file.
                    no_conv = antigravity("write_file", {"Path": "/ws/c.html"}, "PostToolUse", conversationId="")
                    self.assertEqual(native.dispatch("antigravity", no_conv), {})

                    # Verify private queue permissions even under permissive umask 0000.
                    qdir, qfile = native._antigravity_design_paths("conv-1")
                    self.assertEqual(qdir.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(qfile.stat().st_mode & 0o777, 0o600)
                    self.assertEqual((qdir / "queue.lock").stat().st_mode & 0o777, 0o600)

                    # Stale sibling queue file is pruned on next enqueue, while queue.lock stays intact.
                    stale = qdir / "stale-old-session.json"
                    stale.write_text('{"version": 1, "items": []}', encoding="utf-8")
                    os.utime(stale, (1.0, 1.0))
                    os.utime(qdir / "queue.lock", (1.0, 1.0))
                    with patch.object(behavior, "design_hook", return_value={
                        "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "[impeccable@1] Fix spacing"}
                    }):
                        self.assertEqual(native.dispatch("antigravity", antigravity(
                            "write_file", {"Path": "/ws/d.html"}, "PostToolUse", conversationId="conv-1")), {})
                    self.assertFalse(stale.exists())
                    self.assertTrue((qdir / "queue.lock").is_file())

                    # PreInvocation drains and merges queued findings into one systemMessage step, then is silent.
                    pre_inv = {"conversationId": "conv-1", "cwd": "/ws", "hookEventName": "PreInvocation"}
                    delivered = native.dispatch("antigravity", pre_inv)
                    self.assertEqual(len(delivered["injectSteps"]), 1)
                    msg = delivered["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("Fix contrast", msg)
                    self.assertIn("Fix spacing", msg)
                    self.assertEqual(native.dispatch("antigravity", pre_inv), {})

                    # Corrupt queue JSON recovers cleanly without raising.
                    qfile.write_text("{truncated", encoding="utf-8")
                    self.assertEqual(native.dispatch("antigravity", pre_inv), {})
                    self.assertFalse(qfile.exists())

                    # Infrastructure systemMessage error on PostToolUse is NOT enqueued.
                    with patch.object(behavior, "design_hook", return_value={"systemMessage": "engine missing"}):
                        self.assertEqual(native.dispatch("antigravity", antigravity(
                            "edit_file", {"Path": "/ws/a.py"}, "PostToolUse", conversationId="conv-1")), {})
                    self.assertEqual(native.dispatch("antigravity", pre_inv), {})

                    # Deduplication, item cap (16 newest), and byte-size cap (32 KiB) keep the queue bounded.
                    for idx in range(20):
                        native._enqueue_antigravity_design("conv-cap", f"finding-{idx}")
                        native._enqueue_antigravity_design("conv-cap", f"finding-{idx}")
                    drained = native._drain_antigravity_design("conv-cap")
                    self.assertEqual(len(drained), native.ANTIGRAVITY_DESIGN_MAX_ITEMS)
                    self.assertEqual(drained[0]["text"], "finding-4")
                    self.assertEqual(drained[-1]["text"], "finding-19")

                    for idx in range(4):
                        native._enqueue_antigravity_design("conv-bytes", f"{idx}:" + ("x" * 12_000))
                    drained_bytes = native._drain_antigravity_design("conv-bytes")
                    self.assertEqual(len(drained_bytes), 2)
                    self.assertTrue(drained_bytes[0]["text"].startswith("2:"))
                    self.assertTrue(drained_bytes[1]["text"].startswith("3:"))

                    # Lock TimeoutError degrades gracefully in both PostToolUse and PreInvocation.
                    with patch.object(native, "_antigravity_design_lock", side_effect=TimeoutError("busy")):
                        self.assertEqual(native.dispatch("antigravity", antigravity(
                            "edit_file", {"Path": "/ws/view.html"}, "PostToolUse", conversationId="conv-1")), {})
                        qfile.write_text('{"version": 1, "items": [{"kind": "finding", "text": "x"}]}', encoding="utf-8")
                        self.assertEqual(native.dispatch("antigravity", pre_inv), {})
                    qfile.unlink(missing_ok=True)

                    # Symlinks at the queue file, queue.lock, or antigravity-design directory are refused.
                    target_file = root / "outside.json"
                    target_file.write_text("UNTOUCHED", encoding="utf-8")
                    _, sym_qfile = native._antigravity_design_paths("conv-sym-file")
                    sym_qfile.symlink_to(target_file)
                    native._enqueue_antigravity_design("conv-sym-file", "should not write")
                    self.assertEqual(native._drain_antigravity_design("conv-sym-file"), [])
                    self.assertEqual(target_file.read_text(encoding="utf-8"), "UNTOUCHED")
                    sym_qfile.unlink()

                    sym_lock_root = root / "sym-lock-root"
                    (sym_lock_root / "hooks/state/antigravity-design").mkdir(parents=True)
                    (sym_lock_root / "hooks/state/antigravity-design/queue.lock").symlink_to(target_file)
                    with patch.object(native, "ROOT", sym_lock_root):
                        with self.assertRaises(OSError):
                            native._enqueue_antigravity_design("conv-sym-lock", "blocked")

                    sym_dir_root = root / "sym-dir-root"
                    (sym_dir_root / "hooks/state").mkdir(parents=True)
                    outside_dir = root / "outside-dir"
                    outside_dir.mkdir(mode=0o755)
                    (sym_dir_root / "hooks/state/antigravity-design").symlink_to(outside_dir)
                    with patch.object(native, "ROOT", sym_dir_root):
                        with self.assertRaises(OSError):
                            native._enqueue_antigravity_design("conv-sym-dir", "blocked")
                    self.assertEqual(outside_dir.stat().st_mode & 0o777, 0o755)
                    self.assertEqual(list(outside_dir.iterdir()), [])
            finally:
                os.umask(previous_umask)

    def test_parallel_antigravity_post_tool_use_edits_do_not_drop_findings(self):
        with tempfile.TemporaryDirectory(prefix="agy-parallel-") as td:
            root = Path(td)
            with patch.object(native, "ROOT", root):
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    list(pool.map(lambda i: native._enqueue_antigravity_design("conv-par", f"issue-{i}"), range(12)))
                drained = native._drain_antigravity_design("conv-par")
            self.assertEqual({item["text"] for item in drained}, {f"issue-{i}" for i in range(12)})

    def test_antigravity_stop_continues_only_on_actionable_findings_and_clears_stale_queue(self):
        with tempfile.TemporaryDirectory(prefix="agy-stop-") as td:
            root = Path(td)
            with patch.object(native, "ROOT", root), patch.object(native, "budget", None):
                # Abnormal Stop (USER_CANCELED, ERROR, error field) returns {} AND clears stale queue.
                for extra in ({"terminationReason": "USER_CANCELED"},
                              {"terminationReason": "MAX_INVOCATIONS"},
                              {"terminationReason": "NO_TOOL_CALL", "error": "network error"}):
                    native._enqueue_antigravity_design("conv-abort", "[impeccable@1] stale finding")
                    with patch.object(behavior, "design_hook") as design:
                        self.assertEqual(native.dispatch("antigravity", {
                            "conversationId": "conv-abort", "cwd": "/tmp", "hookEventName": "Stop", **extra,
                        }), {})
                        design.assert_not_called()
                    self.assertEqual(native._drain_antigravity_design("conv-abort"), [])

                # Normal Stop extracts findings from either hookSpecificOutput.additionalContext or decision=block/reason.
                for engine_reply, expected in (
                    ({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "deep ctx"}}, "deep ctx"),
                    ({"decision": "block", "reason": "blocked reason"}, "blocked reason"),
                ):
                    with patch.object(behavior, "design_hook", return_value=engine_reply):
                        out = native.dispatch("antigravity", {
                            "conversationId": "conv-s", "cwd": "/tmp", "hookEventName": "Stop",
                            "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
                        })
                    self.assertEqual(out, {"decision": "continue", "reason": expected})

                # continuationActive=True never returns decision: continue and clears any pending queue.
                native._enqueue_antigravity_design("conv-loop", "[impeccable@1] pending")
                with patch.object(behavior, "design_hook", return_value={
                    "hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "should not loop"}
                }) as design:
                    self.assertEqual(native.dispatch("antigravity", {
                        "conversationId": "conv-loop", "cwd": "/tmp", "hookEventName": "Stop",
                        "terminationReason": "NO_TOOL_CALL", "continuationActive": True,
                    }), {})
                    self.assertIs(design.call_args.args[1]["stop_hook_active"], True)
                self.assertEqual(native._drain_antigravity_design("conv-loop"), [])

                # Clean-file ack queued on PostToolUse never triggers Stop decision: continue,
                # nor does an infrastructure error on Stop.
                native._enqueue_antigravity_design("conv-ack", f"[impeccable@1] {native.ANTIGRAVITY_DESIGN_CLEAN_ACK}")
                with patch.object(behavior, "design_hook", side_effect=OSError("unavailable")):
                    self.assertEqual(native.dispatch("antigravity", {
                        "conversationId": "conv-ack", "cwd": "/tmp", "hookEventName": "Stop",
                        "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
                    }), {})

                # Still-pending actionable finding on Stop triggers decision: continue even if Stop engine is empty.
                native._enqueue_antigravity_design("conv-pend", "[impeccable@1] pending finding")
                with patch.object(behavior, "design_hook", return_value={}):
                    self.assertEqual(native.dispatch("antigravity", {
                        "conversationId": "conv-pend", "cwd": "/tmp", "hookEventName": "Stop",
                        "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
                    }), {"decision": "continue", "reason": "[impeccable@1] pending finding"})

    @needs_engine
    def test_real_engine_antigravity_edit_pre_invocation_stop_and_cli_silence(self):
        with tempfile.TemporaryDirectory(prefix="agy-engine-") as td:
            root = Path(td)
            fake_root = root / "agents"
            fake_root.mkdir()
            (fake_root / "skills").symlink_to(ROOT / "skills", target_is_directory=True)
            page = root / "page.html"
            page.write_text(
                '<!doctype html><html><head><style>'
                'body { font-family: "Inter", sans-serif; }'
                'h1 { background: linear-gradient(red, blue); background-clip: text; color: transparent; }'
                '</style></head><body><h1>Hello</h1></body></html>\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"HOME": td}), \
                 patch.object(native, "ROOT", fake_root), \
                 patch.object(native, "budget", None):
                # PostToolUse returns {} (no overwriteResult) and queues immediate gradient-text finding.
                ptu = native.dispatch("antigravity", antigravity(
                    "edit_file", {"Path": str(page)}, "PostToolUse", conversationId="agy-e2e", cwd=td,
                ))
                self.assertEqual(ptu, {})
                # PreInvocation delivers the queued finding once.
                pre = native.dispatch("antigravity", {
                    "conversationId": "agy-e2e", "cwd": td, "hookEventName": "PreInvocation",
                })
                self.assertIn("gradient-text", pre["injectSteps"][0]["systemMessage"]["systemMessage"])
                self.assertEqual(native.dispatch("antigravity", {
                    "conversationId": "agy-e2e", "cwd": td, "hookEventName": "PreInvocation",
                }), {})
                # Stop runs the deep pass and emits decision: continue with overused-font.
                stop = native.dispatch("antigravity", {
                    "conversationId": "agy-e2e", "cwd": td, "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
                })
                self.assertEqual(stop["decision"], "continue")
                self.assertIn("overused-font", stop["reason"])
                self.assertNotIn("gradient-text", stop["reason"])
                # Continuation Stop returns {} cleanly.
                self.assertEqual(native.dispatch("antigravity", {
                    "conversationId": "agy-e2e", "cwd": td, "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL", "continuationActive": True,
                }), {})

            # Subprocess CLI emits empty stdout on PostToolUse and clean Stop (isolated root copy).
            stage = root / "stage"
            (stage / "hooks").mkdir(parents=True)
            for name in ("native.py", "behavior.py", "model_guard.py", "rust_cache_guard.py", "tmp_guard.py",
                     "vcs_guard.py", "fix_route.py", "t3_folders.py"):
                shutil.copy2(ROOT / "hooks" / name, stage / "hooks" / name)
            cli_env = {**os.environ, "HOME": td, "IMPECCABLE_BIN": str(behavior.impeccable_engine(ROOT / "skills/impeccable"))}
            for cli_payload in (
                antigravity("edit_file", {"Path": str(page)}, "PostToolUse", conversationId="agy-cli", cwd=td),
                {"conversationId": "agy-cli", "cwd": td, "hookEventName": "Stop",
                 "terminationReason": "NO_TOOL_CALL", "continuationActive": True},
            ):
                res = subprocess.run([sys.executable, "-I", "-B", str(stage / "hooks/native.py"), "antigravity"],
                                     check=False, input=json.dumps(cli_payload), capture_output=True, text=True,
                                     timeout=10, env=cli_env)
                self.assertEqual((res.returncode, res.stdout), (0, ""))


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="provider-hooks-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        (self.home / ".gemini/config").mkdir(parents=True)
        (self.home / ".grok").mkdir()

    def test_grok_file_is_generated_and_owned(self):
        self.assertIn("grok", register.synchronize(self.home, apply=True))
        path = self.home / ".grok/hooks/agents.json"
        hooks = json.loads(path.read_text())["hooks"]
        self.assertEqual([group["matcher"] for group in hooks["PreToolUse"]], ["*"])
        self.assertEqual(hooks["PreToolUse"][0]["hooks"][0]["timeout"], 20)
        self.assertTrue(hooks["PreToolUse"][0]["hooks"][0]["command"].endswith(" grok || true"))
        self.assertEqual([group["matcher"] for group in hooks["PostToolUse"]],
                         [register.GROK_SHELL, register.GROK_EDITS])
        self.assertEqual(len(hooks["Stop"]), 1)
        self.assertNotIn("matcher", hooks["Stop"][0])
        self.assertEqual(hooks["Stop"][0]["hooks"][0]["timeout"], 30)
        self.assertEqual(register.synchronize(self.home), [])
        path.write_text(json.dumps({"hooks": {}}))
        with self.assertRaisesRegex(ValueError, "drift"):
            register.synchronize(self.home, apply=True)

    def test_foreign_files_are_not_replaced(self):
        grok_file = self.home / ".grok/hooks/agents.json"
        grok_file.parent.mkdir()
        grok_file.write_text('{"hooks": {"Stop": []}}')
        with self.assertRaisesRegex(ValueError, "not written by this script"):
            register.synchronize(self.home, apply=True)
        grok_file.unlink()
        agy_file = self.home / ".gemini/config/hooks.json"
        agy_file.write_text(json.dumps({register.ANTIGRAVITY_HOOK: {"Stop": []}}))
        with self.assertRaisesRegex(ValueError, "not written by this script"):
            register.synchronize(self.home, apply=True)

    def test_one_providers_refusal_leaves_the_others_registered(self):
        grok_file = self.home / ".grok/hooks/agents.json"
        grok_file.parent.mkdir()
        grok_file.write_text('{"hooks": {"Stop": []}}')
        problems = {}
        self.assertEqual(set(register.synchronize(self.home, apply=True, problems=problems)),
                         {"claude", "codex", "antigravity"})
        self.assertEqual(set(problems), {"grok"})
        self.assertEqual(grok_file.read_text(), '{"hooks": {"Stop": []}}')
        self.assertIn("SessionStart", json.loads((self.home / ".claude/settings.json").read_text())["hooks"])

    def test_malformed_settings_stay_inside_their_provider(self):
        (self.home / ".claude").mkdir()
        (self.home / ".claude/settings.json").write_text('{"hooks": []}')
        problems = {}
        register.synchronize(self.home, apply=True, problems=problems)
        self.assertEqual(set(problems), {"claude"})
        self.assertTrue((self.home / ".grok/hooks/agents.json").is_file())

    def test_an_unwritable_destination_fails_only_its_provider(self):
        (self.home / ".grok/hooks").write_text("a file where the folder belongs")
        problems = {}
        self.assertEqual(set(register.synchronize(self.home, apply=True, problems=problems)),
                         {"claude", "codex", "antigravity"})
        self.assertEqual(set(problems), {"grok"})
        state = json.loads((self.home / ".agents/hooks/state/registrations.json").read_text())
        self.assertEqual(set(state), {"claude", "codex", "antigravity"})
        with self.assertRaises(OSError):
            register.synchronize(self.home, apply=True)  # strict

    def test_a_value_json_cannot_write_refuses_before_anything_is_written(self):
        (self.home / ".gemini/config/hooks.json").write_text('{"foreign": NaN}')
        with self.assertRaises(ValueError):
            register.synchronize(self.home, apply=True)
        self.assertFalse((self.home / ".claude/settings.json").exists())
        problems = {}
        register.synchronize(self.home, apply=True, problems=problems)
        self.assertEqual(set(problems), {"antigravity"})
        self.assertTrue((self.home / ".claude/settings.json").exists())

    def test_a_symlinked_hook_file_stays_a_link_through_writes_and_rollback(self):
        target = self.home / "managed-hooks.json"
        target.write_text('{"lint": {}}')
        (self.home / ".gemini/config/hooks.json").symlink_to(target)
        (self.home / ".grok/hooks").write_text("a file where the folder belongs")
        with self.assertRaises(OSError):
            register.synchronize(self.home, apply=True)  # strict: Grok fails, everything is undone
        self.assertTrue((self.home / ".gemini/config/hooks.json").is_symlink())
        self.assertEqual(target.read_text(), '{"lint": {}}')
        (self.home / ".grok/hooks").unlink()
        register.synchronize(self.home, apply=True)
        self.assertTrue((self.home / ".gemini/config/hooks.json").is_symlink())
        self.assertIn(register.ANTIGRAVITY_HOOK, json.loads(target.read_text()))

    def test_rollback_through_a_dangling_link_removes_only_what_it_wrote(self):
        target = self.home / "managed-hooks.json"
        (self.home / ".gemini/config/hooks.json").symlink_to(target)  # dangling
        (self.home / ".grok/hooks").write_text("a file where the folder belongs")
        with self.assertRaises(OSError):
            register.synchronize(self.home, apply=True)
        self.assertTrue((self.home / ".gemini/config/hooks.json").is_symlink())
        self.assertFalse(target.exists())

    def test_rollback_continues_past_a_destination_it_cannot_read(self):
        first, second = self.home / "first.json", self.home / "second.json"
        first.write_bytes(b"new-1")
        second.mkdir()  # replaced by a folder after the write
        register.restore([("claude", first, b"old-1", b"new-1"), ("grok", second, b"old-2", b"new-2")])
        self.assertEqual(first.read_bytes(), b"old-1")

    def test_rollback_keeps_a_save_made_after_this_write(self):
        real = register.atomic_json
        saved = b'{"hooks": {}, "saved": "by the harness"}'

        def harness_saves_then_state_fails(path, value):
            if path.name == "registrations.json":
                (self.home / ".grok/hooks/agents.json").write_bytes(saved)
                raise OSError("disk full")
            real(path, value)

        with patch.object(register, "atomic_json", side_effect=harness_saves_then_state_fails), self.assertRaises(OSError):
            register.synchronize(self.home, apply=True)
        self.assertEqual((self.home / ".grok/hooks/agents.json").read_bytes(), saved)
        self.assertFalse((self.home / ".gemini/config/hooks.json").exists())

    def test_hook_backups_stay_private_whatever_the_umask(self):
        path = self.home / ".gemini/config/hooks.json"
        path.write_text('{"lint": {}}')
        for folder in (".agents/hooks/state", ".claude", ".codex", ".grok/hooks"):
            (self.home / folder).mkdir(parents=True)  # these exist on a real machine
        previous = os.umask(0o177)
        try:
            register.synchronize(self.home, apply=True)
        finally:
            os.umask(previous)
        backups = self.home / ".agents/hooks/backups"
        for item in [backups, *backups.rglob("*")]:
            if item.name == "manifest.json":
                continue
            self.assertEqual(item.stat().st_mode & 0o777, 0o700 if item.is_dir() else 0o600, item)

    def test_a_failed_state_write_rolls_the_registrations_back(self):
        real = register.atomic_json

        def fail_on_state(path, value):
            if path.name == "registrations.json":
                raise OSError("disk full")
            real(path, value)

        with patch.object(register, "atomic_json", side_effect=fail_on_state), self.assertRaises(OSError):
            register.synchronize(self.home, apply=True)
        self.assertFalse((self.home / ".grok/hooks/agents.json").exists())
        self.assertFalse((self.home / ".gemini/config/hooks.json").exists())
        self.assertEqual(set(register.synchronize(self.home, apply=True)), {"claude", "codex", "antigravity", "grok"})

    def test_antigravity_entry_sits_beside_other_named_hooks(self):
        path = self.home / ".gemini/config/hooks.json"
        other = {"lint": {"PostToolUse": [{"matcher": "edit_file", "hooks": [{"command": "./lint.sh"}]}]}}
        path.write_text(json.dumps(other))
        register.synchronize(self.home, apply=True)
        config = json.loads(path.read_text())
        self.assertEqual(config["lint"], other["lint"])
        entry = config[register.ANTIGRAVITY_HOOK]
        self.assertEqual([group["matcher"] for group in entry["PreToolUse"]], [
            "run_command", "invoke_subagent", "send_message", "mcp_t3-code_delegate_task",
            "mcp_t3-code_t3_thread_launch", "mcp_t3-code_create_threads",
            "mcp_t3-code_t3_thread_send", "mcp_t3-code_t3_thread_configure", "mcp_t3-code_t3_thread_transfer",
            "mcp_t3-code_tool_call", "mcp_t3-code_preview_open", "mcp_t3-code_preview_navigate",
            "mcp_t3-code_pull_request_create", "mcp_t3-code_pull_request_update",
        ])
        self.assertEqual([group["matcher"] for group in entry["PostToolUse"]], ["edit_file", "write_file"])
        self.assertTrue(all(group["hooks"][0]["timeout"] == 10 for group in entry["PostToolUse"]))
        self.assertTrue(entry["SessionStart"][0]["command"].endswith(" antigravity || true"))
        self.assertTrue(entry["PreInvocation"][0]["command"].endswith(" antigravity || true"))
        self.assertTrue(entry["Stop"][0]["command"].endswith(" antigravity || true"))
        self.assertEqual(entry["Stop"][0]["timeout"], 30)
        self.assertEqual(register.synchronize(self.home), [])

    def test_antigravity_command_passes_through_when_the_hook_script_is_missing(self):
        command = register.handlers(Path.home(), "antigravity")["SessionStart"][0]["command"]
        result = subprocess.run(["sh", "-c", command], check=False, input="{}", capture_output=True, text=True,
                                timeout=10, env={**os.environ, "HOME": str(self.home)})
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_absent_providers_get_no_registration(self):
        shutil.rmtree(self.home / ".gemini")
        shutil.rmtree(self.home / ".grok")
        self.assertEqual(register.synchronize(self.home, apply=True), ["claude", "codex"])
        self.assertFalse((self.home / ".grok").exists())


if __name__ == "__main__":
    unittest.main()
