"""Native hook protocol, shell rewrite, design hook, and registration fixtures."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import sqlite3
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
import journal
import model_guard
import native
import register

needs_rtk = unittest.skipUnless(shutil.which("rtk"), "rtk is not installed")
needs_engine = unittest.skipUnless(behavior.impeccable_engine(ROOT / "skills" / "impeccable"),
                                   "the impeccable engine is not installed")


def setUpModule():
    # The hooks read the T3 thread the agent runs in; a test run inside a T3 thread must not see it.
    env = patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("T3CODE_THREAD_ID", None)
    _isolation.isolate_hook_module(native, "native-hooks-test-")


def usage(**kwargs):
    """Stand-in for the private usage/budget.py module the SessionStart hook optionally uses."""
    return patch.object(native, "budget", types.SimpleNamespace(**kwargs))


class ModelGuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="model-guard-")
        self.home = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        rates_path = self.home / ".t3/userdata/usage-model-rates.json"
        rates_path.parent.mkdir(parents=True)
        rates_path.write_text(json.dumps({"document": {
            "claude-fable-5-2": {"input_cost_per_token": 8e-6, "output_cost_per_token": 40e-6,
                                 "cache_read_input_token_cost": 2e-7, "cache_creation_input_token_cost": 10e-6,
                                 "max_input_tokens": 1_000_000},
            "claude-opus-5-5": {"input_cost_per_token": 4e-6, "output_cost_per_token": 20e-6,
                                "cache_read_input_token_cost": 2e-7, "cache_creation_input_token_cost": 5e-6,
                                "max_input_tokens": 1_000_000},
            "gpt-6.2-sol": {"input_cost_per_token": 2e-6, "output_cost_per_token": 10e-6,
                            "cache_read_input_token_cost": 1e-7, "cache_creation_input_token_cost": 2.5e-6,
                            "max_input_tokens": 475_000},
            "gpt-6.2-astra": {"input_cost_per_token": 8e-6, "output_cost_per_token": 40e-6,
                              "cache_read_input_token_cost": 4e-7, "cache_creation_input_token_cost": 10e-6,
                              "max_input_tokens": 258_400},
        }}), encoding="utf-8")

    def decide(self, tool, tool_input, **extra):
        payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input, **extra}
        healthy = {"mem_avail_gib": 32.0, "root_free_gib": 50.0, "shm_free_gib": 24.0, "shm_total_gib": 46.0}
        with patch.object(Path, "home", return_value=self.home), \
             patch.object(native, "ROOT", self.home), \
             patch.object(native, "budget", None), \
             patch.object(model_guard, "routing", None), \
             patch.object(model_guard, "_host_resources", return_value=healthy):
            return native.dispatch("claude", payload).get("hookSpecificOutput", {})

    def _seed_statev2(self, threads: list[tuple], *, extra_runs: list[tuple] = ()) -> None:
        """Create a T3 statev2.sqlite projection matching live thread/run/message columns.

        An extra run's optional sixth value is the `creationSource` of the message that started it.
        """
        db = self.home / ".t3/userdata/statev2.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.unlink(missing_ok=True)
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "CREATE TABLE orchestration_v2_projection_threads "
                "(thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT)"
            )
            conn.execute(
                "CREATE TABLE orchestration_v2_projection_runs "
                "(run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT, requested_at TEXT, completed_at TEXT, "
                "payload_json TEXT)"
            )
            conn.execute(
                "CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, payload_json TEXT)"
            )
            for idx, row in enumerate(threads):
                tid, title, wt, rel, status = row[:5]
                provider = row[5] if len(row) > 5 else None
                model = row[6] if len(row) > 6 else None
                updated_at = row[7] if len(row) > 7 else None
                archived_at = row[8] if len(row) > 8 else None
                parent_id = row[9] if len(row) > 9 else None
                lineage: dict[str, object] = {"relationshipToParent": rel}
                if parent_id is not None:
                    lineage["parentThreadId"] = parent_id
                payload = {"worktreePath": wt, "lineage": lineage}
                if provider:
                    payload["providerInstanceId"] = provider
                if model or provider:
                    payload["modelSelection"] = {"provider": provider, "model": model}
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?)",
                    (tid, title, updated_at, archived_at, None, json.dumps(payload)),
                )
                completed_at = "2026-11-26T00:00:00Z" if status not in ("running", "starting", "preparing", "queued") else None
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (f"run:{idx}", tid, 1, status, updated_at, completed_at, "{}"),
                )
            for ridx, (tid, ordinal, status, req_at, comp_at, *source) in enumerate(extra_runs):
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?)",
                    (f"message:{ridx}", json.dumps({"creationSource": source[0] if source else "mcp"})),
                )
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (f"extra:{ridx}", tid, ordinal, status, req_at, comp_at,
                     json.dumps({"userMessageId": f"message:{ridx}"})),
                )
            conn.commit()
        finally:
            conn.close()

    def test_ultra_tier_delegates_and_launches_require_opt_in_without_blanket_ban(self):
        for tool, tool_input in (
            ("Agent", {"prompt": "x", "subagent_type": "reviewer", "model": "fable"}),
            ("Agent", {"prompt": "x", "subagent_type": "reviewer", "model": "Claude-Fable-5-2"}),
            ("spawn_agent", {"prompt": "x", "model": "GPT-6.2-Astra"}),
            ("mcp__t3-code__delegate_task", {"task": "x", "target": {"provider": "claude", "model": "claude-fable-5-2"}}),
            ("mcp__t3-code__t3_thread_launch", {"prompt": "x", "target": {"model": "gpt-6.2-astra"}}),
            ("mcp__t3-code__create_threads", {"threads": [{"prompt": "x", "target": {"model": "gpt-6.2-astra"}}]}),
        ):
            output = self.decide(tool, tool_input)
            self.assertEqual(output["permissionDecision"], "deny", tool)
            self.assertIn("[ultra:", output["permissionDecisionReason"])

        # Explicit [ultra: <reason>] opt-in is allowed (no permanent blanket block).
        allowed = self.decide("mcp__t3-code__delegate_task", {
            "task": "[ultra: stuck concurrency deadlock] diagnose race",
            "target": {"model": "claude-fable-5-2"},
        })
        self.assertNotIn("permissionDecision", allowed)

    def test_standard_and_flagship_models_are_allowed(self):
        self.assertEqual(self.decide("Agent", {"prompt": "compare fable and opus", "subagent_type": "Explore", "model": "opus"}), {})
        self.assertEqual(self.decide("mcp__t3-code__delegate_task", {"task": "x", "target": {"model": "gpt-6.2-sol"}}), {})

    def test_claude_native_fork_is_denied_above_150k_context_and_allowed_below(self):
        transcript = self.home / "session.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant",
            "message": {"usage": {"input_tokens": 500, "cache_read_input_tokens": 180_000, "cache_creation_input_tokens": 1000}},
        }) + "\n", encoding="utf-8")
        fork = {"prompt": "do work", "subagent_type": "fork"}
        out = self.decide("Agent", fork, transcript_path=str(transcript))
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("150k", out["permissionDecisionReason"])
        # Over 150k, a fresh agent is allowed: a named type, or no type (Claude Code then starts general-purpose).
        for fresh in ({"prompt": "do work", "subagent_type": "Explore"}, {"prompt": "do work"},
                      {"prompt": "do work", "subagent_type": " "}):
            self.assertEqual(self.decide("Agent", fresh, transcript_path=str(transcript)), {}, fresh)
        # Large >128 KiB tool_result at transcript tail does not hide an earlier >150k assistant usage entry.
        assistant_line = json.dumps({
            "type": "assistant",
            "message": {"usage": {"input_tokens": 500, "cache_read_input_tokens": 180_000, "cache_creation_input_tokens": 1000}},
        })
        huge_tail = json.dumps({"type": "user", "content": "x" * 200_000})
        transcript.write_text(assistant_line + "\n" + huge_tail + "\n", encoding="utf-8")
        out = self.decide("Agent", fork, transcript_path=str(transcript))
        self.assertEqual(out["permissionDecision"], "deny")
        # Under 150k -> fork allowed.
        transcript.write_text(json.dumps({
            "type": "assistant",
            "message": {"usage": {"input_tokens": 500, "cache_read_input_tokens": 80_000, "cache_creation_input_tokens": 0}},
        }) + "\n", encoding="utf-8")
        self.assertEqual(self.decide("Agent", fork, transcript_path=str(transcript)), {})

    def test_mid_session_budget_refreshes_on_stale_delegation_only(self):
        startup = unittest.mock.Mock(return_value="[Budget fresh]")
        healthy = {"mem_avail_gib": 32.0, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 24.0, "shm_total_gib": 46.0}
        with patch.object(native, "ROOT", self.home), \
             patch.object(Path, "home", return_value=self.home), \
             patch.object(model_guard, "routing", None), \
             patch.object(model_guard, "_host_resources", return_value=healthy), \
             patch.object(behavior, "design_hook", return_value={}), \
             usage(startup=startup):
            # SessionStart records the fresh marker.
            native.dispatch("claude", {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(self.home)})
            self.assertEqual(startup.call_count, 1)
            # Immediate delegation sees fresh marker -> no redundant refresh.
            out = native.dispatch("claude", {
                "hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(self.home),
                "tool_name": "mcp__t3-code__delegate_task", "tool_input": {"task": "x", "target": {"model": "gpt-6.2-sol"}},
            })
            self.assertEqual(out, {})
            self.assertEqual(startup.call_count, 1)
            # Backdate marker past refresh interval -> next delegation injects refreshed snapshot.
            marker = native._session_budget_marker("claude", "s1")
            marker.write_text(json.dumps({"at": 1.0}), encoding="utf-8")
            out2 = native.dispatch("claude", {
                "hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(self.home),
                "tool_name": "mcp__t3-code__delegate_task", "tool_input": {"task": "x", "target": {"model": "gpt-6.2-sol"}},
            })
            self.assertEqual(out2["hookSpecificOutput"]["additionalContext"], "[Budget fresh]")
            self.assertEqual(startup.call_count, 2)

    def test_decide_stays_isolated_from_live_budget(self):
        for label, startup in (
            ("raising", unittest.mock.Mock(side_effect=AssertionError("live budget called"))),
            ("snapshot", unittest.mock.Mock(return_value="[Budget · live snapshot]")),
        ):
            with self.subTest(label=label), usage(startup=startup):
                self.assertEqual(
                    self.decide(
                        "mcp__t3-code__delegate_task",
                        {"task": "x", "target": {"model": "gpt-6.2-sol"}},
                        session_id=f"isolated-{label}",
                    ),
                    {},
                )
            startup.assert_not_called()
        self.assertFalse((self.home / "hooks" / "state" / "session-budget").exists())

    def test_review_target_score_leak_is_denied_while_rubric_scales_pass(self):
        for leaky in (
            "You are a Panel Council reviewer. Evaluate the repo; target score is 9.5/10.",
            "Act as an independent reviewer and score the rubric until it reaches 9.0/10.",
            "Act as an independent reviewer; must score 9.0 and passing bar is 9.0.",
            "Council review: check if the candidate meets the 9.5/10 consensus bar.",
            "Adversarial audit: acceptance threshold >= 9.0 across all criteria.",
            "Council reviewer: aim for 9.5 on every criterion.",
        ):
            out = self.decide("mcp__t3-code__delegate_task", {"task": leaky, "target": {"model": "gpt-6.2-sol"}})
            self.assertEqual(out.get("permissionDecision"), "deny", leaky)
            self.assertIn("blind to target scores", out.get("permissionDecisionReason", ""))

        # Blind rubric scale definitions, code/config technical numbers, and ordinary non-review tasks pass.
        for clean in (
            "You are a Panel Council reviewer. Score each criterion on a 0-10 scale (9-10 = excellent, 6-7 = acceptable).",
            "Act as a reviewer for the Raft module: verify quorum consensus of 3 nodes and target: 3.12 compatibility.",
            "Council audit: check that migration target = 0 rows affected across target of 2 files.",
            "Implement the scoring function so test fixture reaches 9.5/10.",
        ):
            out = self.decide("mcp__t3-code__delegate_task", {"task": clean, "target": {"model": "gpt-6.2-sol"}})
            self.assertNotIn("permissionDecision", out, clean)

    def test_thread_transfer_blocks_child_forks_only(self):
        child_input = (
            '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
            "Check the hook tests."
        )
        for tool in ("mcp__t3-code__t3_thread_transfer", "mcp__t3_code__t3_thread_transfer"):
            with self.subTest(tool=tool):
                denied = self.decide(tool, {"action": "fork"}, last_user_input=child_input)
                self.assertEqual(denied.get("permissionDecision"), "deny")
                denied = self.decide(tool, {
                    "action": "fork", "tool_name": tool, "tool_input": {"action": "status"},
                }, last_user_input=child_input)
                self.assertEqual(denied.get("permissionDecision"), "deny")
                self.assertEqual(self.decide(tool, {"action": "fork"}), {})
                self.assertEqual(self.decide(tool, {"action": "status"}, last_user_input=child_input), {})
                self.assertEqual(self.decide(
                    tool, {"action": "merge_back", "targetThreadId": "parent-1"}, last_user_input=child_input,
                ), {})

    def test_council_child_cannot_spawn_nested_subagents_while_parents_and_authorized_children_can(self):
        # T3 delegated Claude council child transcript -> denied from calling Agent or delegate_task,
        # including negative phrasings like "Do not spawn subagents" or "not allowed to delegate".
        for prompt_body in (
            "Perform an independent Panel Council audit of the repo. Do NOT delegate.",
            "You are a Panel Council reviewer. Do not spawn subagents.",
            "Audit this commit read-only. You are not allowed to delegate to subagents.",
        ):
            child_tr = self.home / "child.jsonl"
            child_tr.write_text(json.dumps({
                "type": "user",
                "message": {"content": (
                    '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
                    + prompt_body
                )},
            }) + "\n", encoding="utf-8")
            out = self.decide("Agent", {"prompt": "probe sqlite", "subagent_type": "adversary"}, transcript_path=str(child_tr))
            self.assertEqual(out.get("permissionDecision"), "deny", prompt_body)
            self.assertIn("must not spawn subagents", out.get("permissionDecisionReason", ""))

        # Large >64 KiB developer preamble before first user message (e.g. Codex) is still detected.
        codex_tr = self.home / "codex-child.jsonl"
        preamble = json.dumps({"type": "response_item", "payload": {"role": "developer", "content": [{"text": "A" * 100_000}]}})
        user_row = json.dumps({"type": "response_item", "payload": {"role": "user", "content": (
            '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n'
            "Code council seat: do not spawn subagents."
        )}})
        codex_tr.write_text(preamble + "\n" + user_row + "\n", encoding="utf-8")
        out_codex = self.decide("spawn_agent", {"prompt": "helper"}, transcript_path=str(codex_tr))
        self.assertEqual(out_codex.get("permissionDecision"), "deny")

        # Top-level parent transcript containing T3 boilerplate is NOT blocked.
        parent_tr = self.home / "parent.jsonl"
        parent_tr.write_text(json.dumps({
            "type": "user",
            "message": {"content": (
                "<t3_code_instructions>As a subagent or child, start no subagents.</t3_code_instructions>\n"
                "Build this app and run a council review."
            )},
        }) + "\n", encoding="utf-8")
        self.assertEqual(
            self.decide("Agent", {"prompt": "probe sqlite", "subagent_type": "adversary"}, transcript_path=str(parent_tr)),
            {},
        )

        # A thread another agent opened with t3_thread_launch is top-level in T3 (no parent in
        # its lineage): the user works in it directly, so it may spawn subagents. A delegate_task
        # child of the same brief, and a native subagent inside the top-level thread, still may not.
        launched_tr = self.home / "launched.jsonl"
        launched_tr.write_text(json.dumps({
            "type": "user",
            "message": {"content": (
                '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
                "The user wants to work on their streaming tiles."
            )},
        }) + "\n", encoding="utf-8")
        self._seed_statev2([
            ("mcp:launch:top", "Tiles", None, None, "running"),
            ("thread:child", "Tiles", None, "subagent", "running", None, None, None, None, "parent-1"),
            ("thread:delegated-task:command%3Ax", "Tiles", None, None, "running"),
            ("mcp:top:fork", "Tiles", None, "fork", "running", None, None, None, None, "mcp:launch:top"),
            ("mcp:top:fork:fork", "Tiles", None, "fork", "running", None, None, None, None, "mcp:top:fork"),
            ("mcp:child:fork", "Tiles", None, "fork", "running", None, None, None, None, "thread:child"),
            ("mcp:loop:a", "Tiles", None, "fork", "running", None, None, None, None, "mcp:loop:b"),
            ("mcp:loop:b", "Tiles", None, "fork", "running", None, None, None, None, "mcp:loop:a"),
            *((f"mcp:chain:{n}", "Tiles", None, "fork", "running", None, None, None, None,
               f"mcp:chain:{n + 1}" if n < 20 else "mcp:launch:top") for n in range(21)),
            ("thread:codex-top", "Tiles", None, None, "running"),
        ])
        conn = sqlite3.connect(self.home / ".t3/userdata/statev2.sqlite")
        conn.execute("CREATE TABLE orchestration_v2_projection_provider_threads "
                     "(provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT)")
        for provider_thread, thread, native_id in (("pt:1", "thread:codex-top", "codex-session-1"),
                                                   ("pt:2", "thread:child", "child-session"),
                                                   ("pt:3", "mcp:launch:top", "shared-session"),
                                                   ("pt:4", "thread:codex-top", "shared-session")):
            conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?)",
                         (provider_thread, thread, json.dumps({"nativeThreadRef": {"nativeId": native_id}})))
        conn.commit()
        conn.close()
        agent_call = ("Agent", {"prompt": "critique icons", "subagent_type": "general-purpose"})
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "mcp:launch:top"}):
            self.assertEqual(self.decide(*agent_call, transcript_path=str(launched_tr)), {})
            # Claude Code fires a subagent's hooks with the main session's transcript and agent_id.
            for tool, tool_input in (agent_call, ("mcp__t3-code__delegate_task", {"task": "x"})):
                self.assertEqual(
                    self.decide(tool, tool_input, transcript_path=str(launched_tr), agent_id="a123",
                                agent_type="general-purpose").get("permissionDecision"),
                    "deny", tool)
        for thread_id in ("thread:child", "thread:unknown", "thread:delegated-task:command%3Ax"):
            with patch.dict(os.environ, {"T3CODE_THREAD_ID": thread_id}):
                self.assertEqual(
                    self.decide(*agent_call, transcript_path=str(launched_tr)).get("permissionDecision"),
                    "deny", thread_id)

        # A fork of a user thread (or of its fork) is a user thread too; a fork of a delegated
        # child is still a child, and a fork cycle never resolves to a user thread.
        for thread_id, allowed in (("mcp:top:fork", True), ("mcp:top:fork:fork", True),
                                   ("mcp:child:fork", False), ("mcp:loop:a", False),
                                   ("mcp:chain:15", True), ("mcp:chain:0", False)):  # depth cap 16
            with patch.dict(os.environ, {"T3CODE_THREAD_ID": thread_id}):
                out = self.decide(*agent_call, transcript_path=str(launched_tr))
                self.assertEqual(out.get("permissionDecision"), None if allowed else "deny", thread_id)
        # The session id names the thread before T3CODE_THREAD_ID, which a shared process may inherit.
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "mcp:launch:top"}):
            self.assertEqual(self.decide(*agent_call, transcript_path=str(launched_tr),
                                         session_id="child-session").get("permissionDecision"), "deny")
        # A session id that names two threads is ambiguous and decides nothing.
        self.assertEqual(self.decide(*agent_call, transcript_path=str(launched_tr),
                                     session_id="shared-session").get("permissionDecision"), "deny")
        # A top-level builder thread whose brief forbids subagents keeps that rule.
        builder_tr = self.home / "builder.jsonl"
        builder_tr.write_text(json.dumps({"type": "user", "message": {"content": (
            '[T3 Code: the agent in T3 thread "coord-1" sent this message, not the user.]\n\n'
            "Implement issue #95 and open a PR. Builders: no subagents."
        )}}) + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "mcp:launch:top"}):
            self.assertEqual(self.decide(*agent_call, transcript_path=str(builder_tr)).get("permissionDecision"),
                             "deny")
        # A Codex native subagent inside the top-level thread: its rollout header marks it.
        codex_sub = self.home / "codex-sub.jsonl"
        codex_sub.write_text(json.dumps({"type": "session_meta", "payload": {"source": {"subagent": "review"}}}) + "\n"
                             + json.dumps({"type": "response_item", "payload": {"role": "user", "content": "Review."}})
                             + "\n", encoding="utf-8")
        self.assertEqual(self.decide("spawn_agent", {"prompt": "helper"}, transcript_path=str(codex_sub),
                                     session_id="codex-session-1").get("permissionDecision"), "deny")
        # Codex runs one shared app-server without T3CODE_THREAD_ID: the session id finds the thread.
        self.assertEqual(self.decide(*agent_call, transcript_path=str(launched_tr), session_id="codex-session-1"), {})
        self.assertEqual(
            self.decide(*agent_call, transcript_path=str(launched_tr), session_id="other").get("permissionDecision"),
            "deny")

        # Delegated child explicitly authorized to spawn subagents is allowed.
        coord_tr = self.home / "coord.jsonl"
        coord_tr.write_text(json.dumps({
            "type": "user",
            "message": {"content": (
                '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
                "You are a review coordinator; you may delegate individual seats to subagents."
            )},
        }) + "\n", encoding="utf-8")
        self.assertEqual(
            self.decide("Agent", {"prompt": "audit auth", "subagent_type": "adversary"}, transcript_path=str(coord_tr)),
            {},
        )
        # The grant is the coordinator's: its own Claude subagents (agent_id) still may not delegate.
        self.assertEqual(
            self.decide("Agent", {"prompt": "audit auth", "subagent_type": "adversary"}, transcript_path=str(coord_tr),
                        agent_id="a123").get("permissionDecision"),
            "deny",
        )

        # A coordinator told to use delegate_task may delegate, even when the brief also limits
        # its delegates ("no subagents" there is about the builders, not the coordinator).
        for prompt_body in (
            "You run in the repo, so use `delegate_task` with `isolation: \"worktree\"` for every builder "
            "and reviewer. Next: one fix delegate (worktree; `git switch fork`; no subagents).",
            "You may delegate builders and reviewers; builders must not spawn subagents.",
        ):
            grant_tr = self.home / "grant.jsonl"
            grant_tr.write_text(json.dumps({
                "type": "user",
                "message": {"content": (
                    '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
                    + prompt_body
                )},
            }) + "\n", encoding="utf-8")
            self.assertEqual(
                self.decide("mcp__t3-code__delegate_task", {"task": "fix", "target": {"model": "gpt-6.2-sol"}},
                            transcript_path=str(grant_tr)),
                {},
                prompt_body,
            )

        # Negated mentions of delegate_task are no grant.
        for prompt_body in ("Do not use delegate_task; work directly.", "Never use `delegate_task` here."):
            deny_tr = self.home / "deny.jsonl"
            deny_tr.write_text(json.dumps({
                "type": "user",
                "message": {"content": (
                    '[T3 Code: the agent in T3 thread "parent-1" sent this message, not the user.]\n\n'
                    + prompt_body
                )},
            }) + "\n", encoding="utf-8")
            out_neg = self.decide("mcp__t3-code__delegate_task", {"task": "fix", "target": {"model": "gpt-6.2-sol"}},
                                  transcript_path=str(deny_tr))
            self.assertEqual(out_neg.get("permissionDecision"), "deny", prompt_body)

        # Native Claude subagent under /subagents/ running as a reviewer -> denied.
        sub_tr = self.home / "sess/subagents/agent-1.jsonl"
        sub_tr.parent.mkdir(parents=True)
        sub_tr.write_text(json.dumps({
            "type": "user",
            "message": {"content": "Act as the review sub-agent for this diff. Read-only audit."},
        }) + "\n", encoding="utf-8")
        out_sub = self.decide("Agent", {"prompt": "nested", "subagent_type": "Explore"}, transcript_path=str(sub_tr))
        self.assertEqual(out_sub["permissionDecision"], "deny")

        # Ordinary delegated implementation worker with no delegation wording -> default-DENIED.
        worker_tr = self.home / "worker-child.jsonl"
        worker_tr.write_text(json.dumps({
            "type": "user",
            "message": {"content": (
                '[T3 Code: the agent in T3 thread "coord-1" sent this message, not the user.]\n\n'
                "Implement GitHub issue #163 animated stills in this worktree and commit locally."
            )},
        }) + "\n", encoding="utf-8")
        for tool, inp in (
            ("Agent", {"prompt": "review my diff", "subagent_type": "reviewer"}),
            ("mcp__t3-code__delegate_task", {"task": "review #163", "target": {"model": "gemini-4-neon"}}),
        ):
            out_w = self.decide(tool, inp, transcript_path=str(worker_tr))
            self.assertEqual(out_w.get("permissionDecision"), "deny", tool)
            self.assertIn("must not spawn subagents", out_w.get("permissionDecisionReason", ""))

    def test_claude_max_and_ultrathink_effort_are_blocked_while_xhigh_and_non_claude_pass(self):
        self._seed_statev2([
            ("claude-top-1", "Main Claude Thread", None, None, "idle", "claudeAgent", "claude-opus-5-5"),
        ])
        for tool, inp in (
            ("mcp__t3-code__delegate_task", {
                "task": "implement #163",
                "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "max"}},
            }),
            ("mcp__t3-code__delegate_task", {
                "task": "implement #163",
                "target": {"providerInstanceId": "claudeAgent", "model": "claude-sonnet-5-5",
                           "options": [{"id": "effort", "value": "ultrathink"}]},
            }),
            # Opaque providerInstanceId with driverKind=claudeAgent (R3a).
            ("mcp__t3-code__delegate_task", {
                "task": "implement #163",
                "target": {"providerInstanceId": "default", "driverKind": "claude-code", "options": {"effort": "max"}},
            }),
            # Outer modelSelection paired with sibling options (R2).
            ("mcp__t3-code__t3_thread_launch", {
                "title": "Build feature", "message": "go",
                "modelSelection": {"provider": "claude", "model": "claude-opus-5-5"},
                "options": {"effort": "max"},
            }),
            # Thread-configure updating only options on an existing Claude thread in statev2 (R2).
            ("mcp__t3-code__t3_thread_configure", {
                "threadId": "claude-top-1",
                "modelSelection": {"options": {"effort": "max"}},
            }),
            # Batch create_threads: opt-in in item 0 must NOT authorize item 1 (R3c).
            ("mcp__t3-code__create_threads", {
                "threads": [
                    {"prompt": "[max-effort: explicit] a", "target": {"model": "claude-opus-5-5", "options": {"effort": "max"}}},
                    {"prompt": "b", "target": {"model": "claude-opus-5-5", "options": {"effort": "max"}}},
                ],
            }),
            # Agent with omitted model inherits Claude (R3b).
            ("Agent", {"prompt": "go", "subagent_type": "general-purpose", "options": {"effort": "max"}}),
            ("Agent", {"prompt": "go", "subagent_type": "general-purpose", "model": "claude-opus-5-5-max"}),
        ):
            out = self.decide(tool, inp)
            self.assertEqual(out.get("permissionDecision"), "deny", (tool, inp))
            self.assertIn("xhigh", out.get("permissionDecisionReason", ""))

        # xhigh/high on Claude, non-Claude max, and explicit [max-effort: ...] opt-in pass.
        for tool, inp in (
            ("mcp__t3-code__delegate_task", {
                "task": "implement #163",
                "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "xhigh"}},
            }),
            ("mcp__t3-code__delegate_task", {
                "task": "implement #163",
                "target": {"providerInstanceId": "codex", "model": "gpt-6.2-sol", "options": {"reasoningEffort": "max"}},
            }),
            ("mcp__t3-code__delegate_task", {
                "task": "[max-effort: user explicitly requested] implement #163",
                "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5", "options": {"effort": "max"}},
            }),
            ("mcp__t3-code__t3_thread_configure", {
                "modelSelection": {"model": "claude-opus-5-5", "options": {"effort": "xhigh"}},
            }),
            ("mcp__t3-code__create_threads", {
                "target": {"providerInstanceId": "claudeAgent", "model": "claude-opus-5-5"},
                "threads": [{"prompt": "go", "target": {"providerInstanceId": "codex", "options": {"effort": "max"}}}],
            }),
        ):
            self.assertNotIn("permissionDecision", self.decide(tool, inp), (tool, inp))

    def test_thread_send_blocks_reviews_and_recycled_workers_but_allows_same_issue_followups(self):
        self._seed_statev2([
            ("thread:delegated-task:review-149-r1", "Review #170 R1: Theme system", None, "subagent", "completed"),
            ("thread:delegated-task:worker-148-v1", "Implement #148: Canvas shade dropdowns", "/tmp/wt-148", "subagent", "completed"),
            ("thread:delegated-task:fix-page-preview", "Implement #102: Remote ZIP first preview", "/tmp/wt-102", "subagent", "completed"),
            ("top-level-thread-1", "Main Feature Thread", None, None, "idle"),
            ("top-level-review-1", "Review PR #42 architecture", None, None, "idle"),
        ])
        # Sending a re-review or new review to a reviewer thread -> denied.
        out_rev = self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:review-149-r1",
            "message": "Round 2 review of #170: verify R1-R8.",
        })
        self.assertEqual(out_rev.get("permissionDecision"), "deny")
        self.assertIn("fresh delegate_task", out_rev.get("permissionDecisionReason", ""))

        # Sending explicit review prompts to a delegated worker thread -> denied (R6).
        for rev_msg in (
            "Review only. Do not edit, commit, or push. Audit commit abc123.",
            "Please re-review this branch after the fix.",
            "Review PR #148 and report blockers.",
            "Review round 2 of #148. Do not fix the findings, only report them.",
            "Review round 2 of #148: check whether the builder fixed the findings.",
            "Independent review of #148. Please don't apply the patch.",
            "Independent review of commit abc123. Apply the coding skill. Report findings, do not edit.",
            "Review round 2 of #148. Address each ledger item R1-R5 with resolved or open. Do not edit.",
            "Review round 3 of #148. The builder was told: Fix the four items below. Verify that they did.",
            "Review round 2 of #148: round 1 came back CHANGES. Do not fix the findings, only recheck them.",
        ):
            out_rev_msg = self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": "thread:delegated-task:worker-148-v1",
                "message": rev_msg,
            })
            self.assertEqual(out_rev_msg.get("permissionDecision"), "deny", rev_msg)

        # Recycling a delegated worker with freshContext=true -> denied.
        out_fresh = self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:worker-148-v1",
            "freshContext": True,
            "message": "Now build #176 plugin manager.",
        })
        self.assertEqual(out_fresh.get("permissionDecision"), "deny")
        self.assertIn("freshContext=true", out_fresh.get("permissionDecisionReason", ""))

        # Repurposing a delegated worker onto a different issue (even with preamble or referencing old issue, R5) -> denied.
        for repurpose_msg in (
            "Implement #176: Plugin manager, trust levels, and SDK.",
            "Please now fix #176 since #148 is done.",
        ):
            out_repurpose = self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": "thread:delegated-task:worker-148-v1",
                "message": repurpose_msg,
            })
            self.assertEqual(out_repurpose.get("permissionDecision"), "deny", repurpose_msg)
            self.assertIn("#176", out_repurpose.get("permissionDecisionReason", ""))

        # Same-issue fix follow-ups (including summary lead-ins & "preview" slug, R4/R6) -> ALLOWED.
        for ok_tid, ok_msg in (
            ("thread:delegated-task:worker-148-v1", "Fix R1-R5 findings from round 1 review on #148 and commit locally."),
            ("thread:delegated-task:worker-148-v1", "Round 1 review found 2 issues — fix both and re-run tests."),
            ("thread:delegated-task:worker-148-v1", "Review the failing test output below and fix it."),
            ("thread:delegated-task:worker-148-v1",
             "Review round 1 of branch `canvas` is back with VERDICT: CHANGES. Please fix them on the same branch."),
            ("thread:delegated-task:worker-148-v1",
             "Review round 1 of your commit came back CHANGES-REQUESTED. Fix the findings below."),
            ("thread:delegated-task:worker-148-v1",
             "Review round 2 (Sol) on 954f48d. R2 and R3 are resolved. Fix the four items below."),
            ("thread:delegated-task:worker-148-v1", "Review round 1 came back CHANGES - now fix findings R1-R3."),
            ("thread:delegated-task:fix-page-preview", "Fix the seek budget test failure on #102."),
        ):
            self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": ok_tid, "message": ok_msg,
            }), {}, (ok_tid, ok_msg))

        # Top-level user threads (even with a "Review ..." title, R1) -> ALLOWED.
        for top_tid in ("top-level-thread-1", "top-level-review-1"):
            self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": top_tid, "message": "Please merge the approved PRs.",
            }), {}, top_tid)

    def test_builder_concurrency_cap_and_resource_headroom_guards(self):
        cargo_dir = self.home / "rust-repo"
        cargo_dir.mkdir()
        (cargo_dir / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
        plain_dir = self.home / "docs-repo"
        plain_dir.mkdir()

        # 4 active delegated builders (including "preview" slug without worktree, R4) + 2 active read-only reviews.
        # Superseded queued runs, archived threads, and >12h-stale zombie runs must NOT steal builder slots.
        self._seed_statev2(
            [
                ("thread:delegated-task:w1", "Implement #1", "/tmp/w1", "subagent", "running"),
                ("thread:delegated-task:w2", "Implement #2", "/tmp/w2", "subagent", "running"),
                ("thread:delegated-task:w3", "Implement #3", "/tmp/w3", "subagent", "starting"),
                ("thread:delegated-task:fix-preview", "Implement #4 preview", None, "subagent", "queued"),
                ("thread:delegated-task:review-1-r1", "Review #1 R1", None, "subagent", "running"),
                ("thread:delegated-task:r2", "Review #2 R1", None, "subagent", "running"),
                ("thread:delegated-task:research-1", "Research crate options", None, "subagent", "running"),
                ("thread:delegated-task:r-end", "PR #99 review", None, "subagent", "running"),
                ("thread:delegated-task:done", "Implement #0", "/tmp/w0", "subagent", "completed"),
                ("thread:delegated-task:superseded", "Old superseded", "/tmp/old", "subagent", "queued"),
                ("thread:delegated-task:archived", "Archived run", "/tmp/arch", "subagent", "running", None, None, None, "2026-11-26T00:00:00Z"),
                ("thread:delegated-task:zombie", "Stale zombie", "/tmp/zmb", "subagent", "running", None, None, "2020-01-01T00:00:00Z"),
            ],
            extra_runs=[
                ("thread:delegated-task:superseded", 2, "failed", "2026-11-21T19:25:00Z", "2026-11-21T19:25:11Z"),
                ("thread:delegated-task:w1", 2, "queued", None, None),
            ],
        )
        self.assertEqual(model_guard._active_builder_count(self.home), 4)

        # 5th builder in a Cargo workspace (including via target cwd when caller cwd is plain_dir, R7) -> denied (cap 4).
        out_cap = self.decide("mcp__t3-code__delegate_task", {
            "task": "Implement #5", "isolation": "worktree", "role": "implementation",
            "cwd": str(cargo_dir), "target": {"model": "claude-sonnet-5-5"},
        }, cwd=str(plain_dir))
        self.assertEqual(out_cap.get("permissionDecision"), "deny")
        self.assertIn("cap 4", out_cap.get("permissionDecisionReason", ""))

        # Read-only reviewers (delegate_task, t3_thread_launch, create_threads, R8) -> ALLOWED even at cap 4.
        for tool, inp in (
            ("mcp__t3-code__delegate_task", {"task": "Review only. Audit #1.", "role": "review", "target": {"model": "gemini-4-neon"}}),
            ("mcp__t3-code__t3_thread_launch", {"title": "Audit #1", "message": "Independent review of #1."}),
            ("mcp__t3-code__create_threads", {"threads": [{"title": "Review #1", "prompt": "Independent review", "role": "review"}]}),
            ("mcp__t3-code__create_threads", {"threads": [{"message": "Independent review of #1."}]}),
        ):
            self.assertEqual(self.decide(tool, inp, cwd=str(cargo_dir)), {}, tool)

        # Non-compiled workspace has cap 6 -> 5th builder allowed, batch of 3 denied (4 + 3 > 6).
        self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
            "task": "Edit docs #5", "isolation": "worktree", "target": {"model": "claude-sonnet-5-5"},
        }, cwd=str(plain_dir)), {})
        out_batch = self.decide("mcp__t3-code__create_threads", {
            "threads": [{"prompt": "a"}, {"prompt": "b"}, {"prompt": "c"}],
        }, cwd=str(plain_dir))
        self.assertEqual(out_batch.get("permissionDecision"), "deny")
        self.assertIn("cap 6", out_batch.get("permissionDecisionReason", ""))

        # Low host RAM / disk / workspace mount / /dev/shm blocks builders & native worktree Agent (R9); critical RAM blocks reviews.
        for tool, bad_res, snippet, is_review, is_worktree in (
            ("mcp__t3-code__delegate_task", {"mem_avail_gib": 5.2, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 20.0, "shm_total_gib": 46.0}, "Low host RAM", False, False),
            ("mcp__t3-code__delegate_task", {"mem_avail_gib": 30.0, "root_free_gib": 3.1, "target_free_gib": 50.0, "shm_free_gib": 20.0, "shm_total_gib": 46.0}, "Low root disk", False, False),
            ("mcp__t3-code__delegate_task", {"mem_avail_gib": 30.0, "root_free_gib": 50.0, "target_free_gib": 2.5, "shm_free_gib": 20.0, "shm_total_gib": 46.0}, "Low workspace disk", False, False),
            ("mcp__t3-code__delegate_task", {"mem_avail_gib": 30.0, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 1.8, "shm_total_gib": 46.0}, "Low /dev/shm", False, False),
            ("mcp__t3-code__delegate_task", {"mem_avail_gib": 1.9, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 20.0, "shm_total_gib": 46.0}, "Critically low host RAM", True, False),
            ("Agent", {"mem_avail_gib": 5.0, "root_free_gib": 50.0, "target_free_gib": 50.0, "shm_free_gib": 20.0, "shm_total_gib": 46.0}, "Low host RAM", False, True),
        ):
            inp = (
                {"prompt": "build in wt", "subagent_type": "general-purpose", "isolation": "worktree"}
                if tool == "Agent"
                else {"task": "Review only." if is_review else "Build #9",
                      "role": "review" if is_review else "implementation",
                      "target": {"model": "gemini-4-neon"}}
            )
            payload = {"hook_event_name": "PreToolUse", "cwd": str(plain_dir), "tool_name": tool, "tool_input": inp}
            with patch.object(Path, "home", return_value=self.home), \
                 patch.object(model_guard, "routing", None), \
                 patch.object(model_guard, "_active_builder_count", return_value=0), \
                 patch.object(model_guard, "_host_resources", return_value=bad_res):
                out = native.dispatch("claude", payload).get("hookSpecificOutput", {})
            self.assertEqual(out.get("permissionDecision"), "deny", (tool, snippet))
            self.assertIn(snippet, out.get("permissionDecisionReason", ""))

    def test_remote_environment_launches_skip_local_host_caps_only(self):
        cargo_dir = self.home / "remote-cargo-ws"
        cargo_dir.mkdir()
        (cargo_dir / "Cargo.toml").write_text("[package]\nname = 'r'\n", encoding="utf-8")
        local_env = "aaaaaaaa-1111-4111-8111-abcdef123456"
        dev_env = "cccccccc-3333-4333-8333-fedcba123456"
        custom_cli_env = "eeeeeeee-5555-4555-8555-123456fedcba"
        worker_env = "bbbbbbbb-2222-4222-8222-fedcba654321"
        loopback_peer = "ffffffff-6666-4666-8666-abcdef654321"
        localhost_dot_peer = "12121212-8888-4888-8888-abcdef654321"
        mapped_loopback_peer = "34343434-9999-4999-8999-abcdef654321"
        malformed_url_peer = "56565656-aaaa-4aaa-8aaa-abcdef654321"
        expired_peer = "99999999-7777-4777-8777-abcdef012345"

        def seed_state_dir(
            state_dir: Path,
            env_id: str,
            *,
            port: int = 3773,
            thread_ids: tuple[str, ...] = ("thread-active-1",),
            peers: tuple[tuple[str, list[str], int, str], ...] = (
                (worker_env, ["https://worker.example.invalid"], 1, "2099-01-01T00:00:00Z"),
                (loopback_peer, ["http://127.0.0.1:4567"], 1, "2099-01-01T00:00:00Z"),
                (localhost_dot_peer, ["http://localhost.:4567"], 1, "2099-01-01T00:00:00Z"),
                (mapped_loopback_peer, ["http://[::ffff:127.0.0.1]:4567"], 1, "2099-01-01T00:00:00Z"),
                (malformed_url_peer, ["http://[bad-ipv6"], 1, "2099-01-01T00:00:00Z"),
                (expired_peer, ["https://old.example.invalid"], 1, "2020-01-01T00:00:00Z"),
            ),
        ) -> Path:
            state_dir.mkdir(parents=True, exist_ok=True)
            env_file = state_dir / "environment-id"
            env_file.write_text(env_id + "\n", encoding="utf-8")
            (state_dir / "server-runtime.json").write_text(json.dumps({"port": port}), encoding="utf-8")
            db = state_dir / "statev2.sqlite"
            conn = sqlite3.connect(db)
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY);"
                "CREATE TABLE IF NOT EXISTS peer_environment_links ("
                "  environment_id TEXT PRIMARY KEY, urls_json TEXT, fenced INTEGER, expires_at TEXT"
                ");"
            )
            conn.execute("DELETE FROM orchestration_v2_projection_threads")
            conn.execute("DELETE FROM peer_environment_links")
            for tid in thread_ids:
                conn.execute("INSERT INTO orchestration_v2_projection_threads (thread_id) VALUES (?)", (tid,))
            for pid, urls, fenced, exp in peers:
                conn.execute(
                    "INSERT INTO peer_environment_links (environment_id, urls_json, fenced, expires_at) VALUES (?, ?, ?, ?)",
                    (pid, json.dumps(urls), fenced, exp),
                )
            conn.commit()
            conn.close()
            return env_file

        env_id_file = seed_state_dir(self.home / ".t3/userdata", local_env, port=3773)

        critical_res = {
            "mem_avail_gib": 1.5,
            "root_free_gib": 2.0,
            "target_free_gib": 2.0,
            "shm_free_gib": 1.0,
            "shm_total_gib": 46.0,
        }
        healthy_res = {
            "mem_avail_gib": 40.0,
            "root_free_gib": 100.0,
            "target_free_gib": 100.0,
            "shm_free_gib": 40.0,
            "shm_total_gib": 46.0,
        }
        clean_env = {
            "T3CODE_HOME": "",
            "T3CODE_STATE_DIR": "",
            "VITE_DEV_SERVER_URL": "",
            "T3_ACP_MCP_ENDPOINT": "",
            "T3CODE_THREAD_ID": "",
        }

        def run(
            tool: str,
            inp: dict,
            *,
            res: dict = critical_res,
            active: int = 4,
            extra_env: dict[str, str] | None = None,
        ) -> dict:
            payload = {"hook_event_name": "PreToolUse", "cwd": str(cargo_dir), "tool_name": tool, "tool_input": inp}
            env_overrides = {**clean_env, **(extra_env or {})}
            with patch.dict(os.environ, env_overrides), \
                 patch.object(Path, "home", return_value=self.home), \
                 patch.object(model_guard, "routing", None), \
                 patch.object(model_guard, "_active_builder_count", return_value=active), \
                 patch.object(model_guard, "_host_resources", return_value=res):
                return native.dispatch("claude", payload).get("hookSpecificOutput", {})

        # Verified linked remote peer on delegate_task and t3_thread_launch bypasses local host caps.
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Implement #10 on worker",
            "role": "implementation",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"T3_ACP_MCP_ENDPOINT": "http://127.0.0.1:3773/mcp", "T3CODE_THREAD_ID": "thread-active-1"}), {})
        self.assertEqual(run("mcp__t3-code__t3_thread_launch", {
            "environmentId": worker_env,
            "title": "Build #11",
            "workspaceStrategy": {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True},
            "message": "Implement #11",
            "modelSelection": {"model": "claude-sonnet-5-5"},
        }), {})

        # Unlinked UUID (e.g. a `--base-dir` local CLI instance), loopback variants, malformed URL, and expired peer MUST deny.
        for target_id, desc in (
            (custom_cli_env, "unlinked --base-dir instance"),
            (loopback_peer, "loopback same-host peer"),
            (localhost_dot_peer, "localhost. trailing-dot loopback peer"),
            (mapped_loopback_peer, "IPv4-mapped IPv6 loopback peer"),
            (malformed_url_peer, "malformed peer URL"),
            (expired_peer, "expired peer link"),
            (local_env.upper(), "explicit local UUID (uppercase hex)"),
        ):
            self.assertEqual(run("mcp__t3-code__delegate_task", {
                "task": f"Must deny: {desc}",
                "target": {"environmentId": target_id, "model": "claude-sonnet-5-5"},
            }).get("permissionDecision"), "deny", desc)

        # Mismatched T3_ACP_MCP_ENDPOINT port or foreign T3CODE_THREAD_ID (e.g. --base-dir server) fails closed.
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Different server port via --base-dir",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"T3_ACP_MCP_ENDPOINT": "http://127.0.0.1:4567/mcp"}).get("permissionDecision"), "deny")
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Foreign thread id not owned by ~/.t3/userdata",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"T3CODE_THREAD_ID": "thread-from-other-base-dir"}).get("permissionDecision"), "deny")

        # create_threads always executes locally in the caller's checkout, so peer environmentId is never exempted.
        self.assertEqual(run("mcp__t3-code__create_threads", {
            "threads": [
                {"prompt": "Build #12", "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"}},
                {"prompt": "Build #13", "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"}},
            ],
        }).get("permissionDecision"), "deny")
        out_create_cap = run("mcp__t3-code__create_threads", {
            "threads": [
                {"prompt": "Build #12", "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"}},
                {"prompt": "Build #13", "target": {"model": "claude-sonnet-5-5"}},
            ],
        }, res=healthy_res, active=3)
        self.assertEqual(out_create_cap.get("permissionDecision"), "deny")
        self.assertIn("cap 4", out_create_cap.get("permissionDecisionReason", ""))

        # Misplaced top-level environmentId on delegate_task runs locally and must deny.
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "environmentId": worker_env,
            "task": "Misplaced top-level env id runs locally",
            "target": {"model": "claude-sonnet-5-5"},
        }).get("permissionDecision"), "deny")

        # VITE_DEV_SERVER_URL resolves ~/.t3/dev, and sibling local dev/prod IDs stay local.
        dev_env_file = seed_state_dir(self.home / ".t3/dev", dev_env, port=3774)
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Targets active dev server under VITE_DEV_SERVER_URL",
            "target": {"environmentId": dev_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"VITE_DEV_SERVER_URL": "http://localhost:5173"}).get("permissionDecision"), "deny")
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Targets remote worker from active dev server",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"VITE_DEV_SERVER_URL": "http://localhost:5173"}), {})
        dev_env_file.unlink()
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Missing active dev environment-id fails closed",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"VITE_DEV_SERVER_URL": "http://localhost:5173"}).get("permissionDecision"), "deny")

        # T3CODE_HOME resolves the active server's own state dir and peer links.
        alt_home = self.home / "alt-t3-home"
        alt_env = "dddddddd-4444-4444-8444-123456abcdef"
        alt_env_file = seed_state_dir(alt_home / "userdata", alt_env, port=3775)
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Targets active T3CODE_HOME instance",
            "target": {"environmentId": alt_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"T3CODE_HOME": str(alt_home)}).get("permissionDecision"), "deny")
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Targets remote worker from T3CODE_HOME instance",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"T3CODE_HOME": str(alt_home)}), {})
        alt_env_file.unlink()
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Unreadable T3CODE_HOME environment-id fails closed",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }, extra_env={"T3CODE_HOME": str(alt_home)}).get("permissionDecision"), "deny")

        # Non-host guards (e.g. Claude max effort) still apply on remote targets.
        out_effort = run("mcp__t3-code__delegate_task", {
            "task": "Implement #14",
            "target": {"environmentId": worker_env, "model": "claude-opus-5-5", "options": {"effort": "max"}},
        })
        self.assertEqual(out_effort.get("permissionDecision"), "deny")
        self.assertIn("max", out_effort.get("permissionDecisionReason", "").lower())

        # Invalid UTF-8 in environment-id fails closed (must deny cleanly, never escape as UnicodeDecodeError).
        env_id_file.write_bytes(b"\xff\xfe\x00invalid")
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Corrupt environment-id must deny",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }).get("permissionDecision"), "deny")

        # Missing environment-id file fails closed rather than bypassing local headroom guard.
        env_id_file.unlink()
        self.assertEqual(run("mcp__t3-code__delegate_task", {
            "task": "Implement #15",
            "target": {"environmentId": worker_env, "model": "claude-sonnet-5-5"},
        }).get("permissionDecision"), "deny")

    def test_review_round_cap_blocks_excess_rounds_while_allowing_lanes_retries_waves_and_opt_in(self):
        ts = "2026-11-28T12:00:00Z"
        rows = [
            # Loop #42: 5 completed reviews + 4 completed adversaries + 1 failed adversary R5 under coord-1.
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-w1-42-review-r{i}",
               f"Review #42 R{i}: verify fixes", None, "subagent", "completed", None, None, ts, None, "coord-1")
              for i in range(1, 6)],
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-w1-42-adversary-r{i}",
               f"Adversary #42 R{i}: live probes", None, "subagent", "completed", None, None, ts, None, "coord-1")
              for i in range(1, 5)],
            ("thread:delegated-task:cmd%3Adelegate-task%3Aorch-w1-42-adversary-r5",
             "Adversary #42 R5: live probes", None, "subagent", "failed", None, None, ts, None, "coord-1"),
            # Distinct waves of epic #77 under coord-1: Wave A has 4 completed rounds, Wave B has 2.
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-w2-77-alpha-review-r{i}",
               f"Review #77 Wave A R{i}: verify fixes", None, "subagent", "completed", None, None, ts, None, "coord-1")
              for i in range(1, 5)],
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-w2-77-beta-review-r{i}",
               f"Review #77 Wave B R{i}: verify fixes", None, "subagent", "completed", None, None, ts, None, "coord-1")
              for i in range(1, 3)],
            # Multi-seat Council: 3 parallel seats in R1 + 3 parallel seats in R2 (6 threads, 2 distinct rounds).
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Acouncil-99-review-r{rd}-{seat}",
               f"Council #99 R{rd} ({seat})", None, "subagent", "completed", None, None, ts, None, "coord-1")
              for rd in (1, 2) for seat in ("a", "b", "c")],
        ]
        self._seed_statev2(rows)

        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "coord-1"}):
            # Denied: explicit R6, explicit Round 18 in body, unnumbered 6th review for #42, native Agent R6, batch item 1.
            for tool, inp in (
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-review-r6",
                    "title": "Review #42 R6: verify R12 fixes",
                    "role": "review",
                    "task": "Review only. Verify fixes.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "role": "review",
                    "task": "You are the independent code reviewer for issue #42, Round 18.\nVerify Round 17 items.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "title": "Review #42 final check",
                    "role": "review",
                    "task": "Check the latest commit.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("Agent", {
                    "subagent_type": "reviewer",
                    "prompt": "Round 6 review of the parser changes.",
                }),
                ("mcp__t3-code__create_threads", {
                    "threads": [
                        {"title": "Review #42 R6", "role": "review", "prompt": "[extend-review: ok] review"},
                        {"title": "Review #42 R6", "role": "review", "prompt": "review without opt-in"},
                    ],
                }),
            ):
                out = self.decide(tool, inp)
                self.assertEqual(out.get("permissionDecision"), "deny", (tool, inp))
                self.assertIn("[extend-review:", out.get("permissionDecisionReason", ""))

            # Allowed: finding IDs after ':' in R5, adversary R5 retry after failure, second model on R5,
            # distinct wave of epic #77, Council R3 after 6 parallel R1+R2 seats, fix builder, explicit opt-in,
            # and historical round references in a fresh review title/body (R5).
            for tool, inp in (
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w3-50-review-r5",
                    "title": "Review #50 R5 (final): verify R71-R78 fixes",
                    "role": "review",
                    "task": "Review only. Verify Round 4 findings R71-R78.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-adversary-r5b",
                    "title": "Adversary #42 R5: live probes",
                    "role": "review",
                    "task": "Act as the independent adversary, Round 5.",
                    "target": {"model": "gemini-4-neon"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-review-r5-opus",
                    "title": "Review #42 R5 (claude-opus-5-5)",
                    "role": "review",
                    "task": "Second review on Round 5.",
                    "target": {"model": "claude-opus-5-5"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w2-77-beta-review-r3",
                    "title": "Review #77 Wave B R3: verify R1-R7 fixes",
                    "role": "review",
                    "task": "Review only.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "council-99-review-r3-a",
                    "title": "Council #99 R3 (a)",
                    "role": "review",
                    "task": "Council round 3 seat a.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-fix-r6",
                    "title": "Fix #42 review round 6 findings",
                    "isolation": "worktree",
                    "task": "Fix review round 6 findings in worktree.",
                    "target": {"model": "claude-sonnet-5-5"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-review-r6",
                    "title": "Review #42 R6",
                    "role": "review",
                    "task": "[extend-review: user approved R6] verify security fix.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-review-r6-stacked",
                    "title": "Review #42 R6",
                    "role": "review",
                    "task": "[ultra: security] [extend-review: user approved R6]\nVerify security fix.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w9-10-review-r1",
                    "title": "Review #10: follow up from Round 6",
                    "role": "review",
                    "task": "Review #10.\nContext: follow up from Round 6 of earlier work.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "title": "Review #10 follow up from Round 6",
                    "role": "review",
                    "task": "Review only. Check #10.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "parser-r18-review",
                    "title": "Recheck parser error state",
                    "role": "review",
                    "task": "Verify fix for finding R18.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "clientRequestId": "review-105",
                    "title": "Review #105",
                    "role": "review",
                    "task": "Initial review of #105.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("mcp__t3-code__delegate_task", {
                    "title": "Review #106",
                    "role": "review",
                    "task": "Check whether Round 8 covered retries.",
                    "target": {"model": "gpt-6.2-sol"},
                }),
                ("Agent", {
                    "subagent_type": "reviewer",
                    "description": "Review #107",
                    "prompt": "Read ~/.agents/roles/reviewer.md.\nCheck whether Round 8 covered retries.",
                }),
            ):
                self.assertEqual(self.decide(tool, inp), {}, (tool, inp))

            # R2: Changing clientRequestId (e.g. pr42-refresh-review) cannot evade the cap for the same loop.
            for renamed_inp in (
                {"clientRequestId": "pr42-refresh-review", "title": "Review #42", "role": "review",
                 "task": "Review only.", "target": {"model": "gpt-6.2-sol"}},
                {"clientRequestId": "brand-new-id-review", "title": "Review PR #42", "role": "review",
                 "task": "Review only.", "target": {"model": "gpt-6.2-sol"}},
            ):
                out_rename = self.decide("mcp__t3-code__delegate_task", renamed_inp)
                self.assertEqual(out_rename.get("permissionDecision"), "deny", renamed_inp)

            # R1: Claude Agent with description="Review #42 R6" or unnumbered "Review #42" + standard brief is denied.
            for agent_inp in (
                {"description": "Review #42 R6", "subagent_type": "reviewer",
                 "prompt": "Read ~/.agents/roles/reviewer.md and follow its instructions."},
                {"description": "Review #42", "subagent_type": "reviewer",
                 "prompt": "Read ~/.agents/roles/reviewer.md and follow its instructions."},
                {"title": "#10: Round 6 review", "subagent_type": "reviewer", "prompt": "Review #10."},
            ):
                out_agent = self.decide("Agent", agent_inp)
                self.assertEqual(out_agent.get("permissionDecision"), "deny", agent_inp)

            # R3: Placeholder reasons and quoted mid-body extension markers must NOT bypass the review cap.
            for bad_opt in (
                "[extend-review: <reason>] Review #42 R6.",
                "[extend-review: <short reason>] Review #42 R6.",
                "[extend-review: reason] Review #42 R6.",
                "[extend-review: ...] Review #42 R6.",
                "Read agent-roles/SKILL.md: do not pass [extend-review: user approved] without asking.",
                "Quoted `[extend-review: <reason>]` in review brief.",
            ):
                out_bad = self.decide("mcp__t3-code__delegate_task", {
                    "clientRequestId": "orch-w1-42-review-r6",
                    "title": "Review #42 R6",
                    "role": "review",
                    "task": bad_opt,
                    "target": {"model": "gpt-6.2-sol"},
                })
                self.assertEqual(out_bad.get("permissionDecision"), "deny", bad_opt)

    def test_pending_review_round_counts_toward_cap_while_allowing_parallel_seat_and_failed_retry(self):
        ts = "2026-11-28T12:00:00Z"
        rows = [
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr88-review-r{i}",
               f"Review #88 R{i}", None, "subagent", "completed", None, None, ts, None, "coord-p")
              for i in range(1, 5)],
            ("thread:delegated-task:cmd%3Adelegate-task%3Apr88-review-r5",
             "Review #88 R5", None, "subagent", "running", None, None, ts, None, "coord-p"),
            # R4: Completed R5 on #89 whose later retry run (ordinal 2) failed must still retain completed R5!
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr89-review-r{i}",
               f"Review #89 R{i}", None, "subagent", "completed", None, None, ts, None, "coord-p")
              for i in range(1, 6)],
            # R2: Descriptive suffix added mid-loop ("resource guard") must stay in the same #42 loop.
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr42-review-r{i}",
               f"Review #42 R{i}", None, "subagent", "completed", None, None, ts, None, "coord-p")
              for i in range(1, 4)],
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr42-review-r{i}",
               f"Review #42 resource guard R{i}", None, "subagent", "completed", None, None, ts, None, "coord-p")
              for i in range(4, 6)],
            # R2: Parenthetical wave qualifiers (`Review #42 (Wave A)`) normalize identically to `Review #42 Wave A`
            # and stay distinct from `Review #42 (Wave B)`.
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr42-pwa-review-r{i}",
               f"Review #42 (Wave A) R{i}", None, "subagent", "completed", None, None, ts, None, "coord-p")
              for i in range(1, 6)],
            # R10: 4 completed rounds on #90 -> single create_threads batch with 2 unnumbered reviews must deny 2nd.
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr90-review-r{i}",
               f"Review #90 R{i}", None, "subagent", "completed", None, None, ts, None, "coord-p")
              for i in range(1, 5)],
        ]
        extra_runs = [
            ("thread:delegated-task:cmd%3Adelegate-task%3Apr89-review-r5", 2, "failed", ts, ts),
        ]
        self._seed_statev2(rows, extra_runs=extra_runs)
        now_ts = model_guard._parse_iso_ts("2026-11-28T12:05:00Z")
        real_dt = model_guard.datetime
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "coord-p"}), \
             patch.object(model_guard, "datetime") as mock_dt:
            mock_dt.now.return_value = real_dt.fromtimestamp(now_ts, tz=model_guard.timezone.utc)
            mock_dt.fromisoformat.side_effect = real_dt.fromisoformat
            # 4 completed + 1 running 5th blocks an unnumbered 6th review on #88.
            out_unnum = self.decide("mcp__t3-code__delegate_task", {
                "title": "Review #88", "role": "review", "task": "Check latest commit.",
                "target": {"model": "gpt-6.2-sol"},
            })
            self.assertEqual(out_unnum.get("permissionDecision"), "deny")
            # Additional seat in existing running R5 is still allowed.
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "clientRequestId": "pr88-review-r5-opus",
                "title": "Review #88 R5 (claude-opus-5-5)",
                "role": "review",
                "task": "Second seat on R5.",
                "target": {"model": "claude-opus-5-5"},
            }), {})
            # R4: Completed R5 followed by a failed retry on #89 still blocks an unnumbered 6th review.
            out_r4 = self.decide("mcp__t3-code__delegate_task", {
                "title": "Review #89", "role": "review", "task": "Check latest commit.",
                "target": {"model": "gpt-6.2-sol"},
            })
            self.assertEqual(out_r4.get("permissionDecision"), "deny")
            # R2: Descriptive suffix ("resource guard") and prose parenthetical ("partial rollout", "part of rollout")
            # must stay in the same `#42` loop without fabricating a fake qualifier.
            for r2_title in (
                "Review #42 resource guard",
                "Review #42 (partial rollout)",
                "Review #42 (part of rollout)",
                "Review #42 (stage cleanup)",
            ):
                out_r2 = self.decide("mcp__t3-code__delegate_task", {
                    "title": r2_title, "role": "review", "task": "Verify fixes.",
                    "target": {"model": "gpt-6.2-sol"},
                })
                self.assertEqual(out_r2.get("permissionDecision"), "deny", r2_title)
            # R11: Generic round suffix in slug (`shared-review-r1`) must NOT masquerade as issue `#1`
            # and override `Review #1 (Round 6)`.
            for r11_slug, r11_title in (
                ("shared-review-r1", "Review #1 (Round 6)"),
                ("pr1-review-r1", "Review #1 (Round 6)"),
                ("pr42-review-r6", "Review #42 R1"),
            ):
                out_r11 = self.decide("mcp__t3-code__delegate_task", {
                    "clientRequestId": r11_slug,
                    "title": r11_title,
                    "role": "review",
                    "task": "Review only.",
                    "target": {"model": "gpt-6.2-sol"},
                })
                self.assertEqual(out_r11.get("permissionDecision"), "deny", (r11_slug, r11_title))
            # R2: Parenthetical `(Wave A)` matches `Wave A`, `(Wave: A)`, and `Wave: A` (all denied),
            # while `(Wave B)` stays distinct (allowed).
            for wave_a_title in (
                "Review #42 Wave A",
                "Review #42 (Wave: A)",
                "Review #42 Wave: A",
                "Review #42 (Wave: A): verify fixes",
            ):
                out_r2_wa = self.decide("mcp__t3-code__delegate_task", {
                    "title": wave_a_title, "role": "review", "task": "Verify fixes.",
                    "target": {"model": "gpt-6.2-sol"},
                })
                self.assertEqual(out_r2_wa.get("permissionDecision"), "deny", wave_a_title)
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "title": "Review #42 (Wave B)", "role": "review", "task": "Start Wave B review.",
                "target": {"model": "gpt-6.2-sol"},
            }), {})
            # R10: Single create_threads batch with two unnumbered reviews after 4 completed rounds denies the 2nd.
            out_r10 = self.decide("mcp__t3-code__create_threads", {
                "threads": [
                    {"title": "Review #90", "role": "review", "prompt": "Check latest commit."},
                    {"title": "Review #90", "role": "review", "prompt": "Another unnumbered check."},
                ],
            })
            self.assertEqual(out_r10.get("permissionDecision"), "deny")
            # Two parallel seats for the same Round 5 in one create_threads batch remain allowed.
            self.assertEqual(self.decide("mcp__t3-code__create_threads", {
                "threads": [
                    {"title": "Review #90 R5 (a)", "role": "review", "prompt": "Seat A."},
                    {"title": "Review #90 R5 (b)", "role": "review", "prompt": "Seat B."},
                ],
            }), {})

    def test_generated_review_metadata_takes_precedence_over_task_prose(self):
        slug = "issue-42--council-r1-correctness"
        self.assertEqual(
            model_guard.review_loop_keys(slug, "Correctness check", "Check fix for #99."),
            ("#42", "#42"),
        )
        for tool, metadata in (
            ("mcp__t3-code__delegate_task", {"role": "review"}),
            ("Agent", {"subagent_type": "reviewer"}),
        ):
            self.assertEqual(
                model_guard.classify_launch_role(
                    tool, metadata, slug, "Council #42 (correctness)",
                    "Inspect changes to the roles/adversary.md template.",
                ),
                "review",
            )

        for slug in (
            "fix-auth--council-r1-data-structures",
            "fix-auth--council-r1-a-try2",
            "research-api--council-r1-data-structures-try2",
        ):
            self.assertEqual(model_guard.classify_thread_role(slug, ""), "review", slug)
        label = model_guard.native_review_label("review-round--council-r1-a")
        self.assertEqual(model_guard.extract_review_round(label, ""), 1)
        self.assertEqual(model_guard.review_loop_keys(label, "", "Check fix for #99."), ("review-round", "review-round"))
        self.assertEqual(
            model_guard.review_loop_keys("issue-42-wave-a--council-r1-a", ""),
            ("#42 wave a", "#42 wave a"),
        )
        self.assertEqual(
            model_guard.review_loop_keys("issue-42-council-r1-correctness", "Correctness check", "Check fix for #99."),
            (None, "#42"),
        )
        self.assertEqual(
            model_guard.review_loop_keys("brand-new-id-review", "", "Review only for #42."),
            ("#42", "brand-new-id"),
        )

    def test_native_reviewer_continuations_enforced_across_codex_claude_and_antigravity(self):
        # 1) Codex spawn_agent + 4 followup_task turns (= 5 rounds) blocks the 5th followup_task (Round 6).
        codex_tr = self.home / "codex-review.jsonl"
        codex_lines = [
            json.dumps({"type": "response_item", "payload": {
                "type": "function_call", "call_id": "c0", "name": "spawn_agent",
                "arguments": json.dumps({"task_name": "review", "agent_type": "reviewer", "message": "Review #42."}),
            }}),
            json.dumps({"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "c0", "output": json.dumps({"task_name": "/root/review"}),
            }}),
            json.dumps({"type": "response_item", "payload": {
                "type": "function_call", "call_id": "c_res", "name": "spawn_agent",
                "arguments": json.dumps({"task_name": "research_api", "agent_type": "explorer", "message": "Explore API."}),
            }}),
            json.dumps({"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "c_res", "output": json.dumps({"task_name": "/root/research_api"}),
            }}),
        ]
        for idx in range(1, 5):
            codex_lines.append(json.dumps({"type": "response_item", "payload": {
                "type": "function_call", "call_id": f"f{idx}", "name": "followup_task",
                "arguments": json.dumps({"target": "review", "message": f"Re-review after R{idx} fixes."}),
            }}))
            codex_lines.append(json.dumps({"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": f"f{idx}", "output": "ok",
            }}))
        # Also 6 research followups -> research must never be turn-capped.
        for idx in range(1, 7):
            codex_lines.append(json.dumps({"type": "response_item", "payload": {
                "type": "function_call", "call_id": f"rf{idx}", "name": "followup_task",
                "arguments": json.dumps({"target": "research_api", "message": f"Check detail {idx}"}),
            }}))
            codex_lines.append(json.dumps({"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": f"rf{idx}", "output": "ok",
            }}))
        codex_tr.write_text("\n".join(codex_lines) + "\n", encoding="utf-8")

        out_codex_r6 = self.decide(
            "followup_task",
            {"target": "/root/review", "message": "Verify R5 fixes."},
            provider="codex",
            transcript_path=str(codex_tr),
        )
        self.assertEqual(out_codex_r6.get("permissionDecision"), "deny")
        self.assertIn("[extend-review:", out_codex_r6.get("permissionDecisionReason", ""))
        # Leading valid opt-in allows extending Codex followup_task.
        self.assertEqual(
            self.decide(
                "followup_task",
                {"target": "review", "message": "[extend-review: user approved R6] Verify R5 fixes."},
                provider="codex",
                transcript_path=str(codex_tr),
            ),
            {},
        )
        # Research followup_task is allowed even after 6 turns.
        self.assertEqual(
            self.decide(
                "followup_task",
                {"target": "research_api", "message": "One more question."},
                provider="codex",
                transcript_path=str(codex_tr),
            ),
            {},
        )

        # 2) Claude Agent(resume=...) and SendMessage after 5 turns (including worktree-isolated reviewer, R1),
        # while an in-flight 5th turn (same tool_use_id flushed before PreToolUse) is NOT self-blocked.
        claude_tr = self.home / "claude-review.jsonl"
        claude_entries = [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu_1", "name": "Agent", "input": {
                "subagent_type": "reviewer", "isolation": "worktree",
                "description": "Review #55 R1", "prompt": "SECRET_REVIEW_PROMPT #55.",
            }}]}},
            {"type": "user", "toolUseResult": {"agentId": "ag_rev_55", "status": "completed"},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "agentId: ag_rev_55"}]}},
        ]
        for idx in range(2, 5):  # turns 2, 3, 4 (total 4 turns so far)
            claude_entries.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"tu_{idx}", "name": "SendMessage", "input": {
                    "to": "ag_rev_55", "summary": f"Round {idx}", "message": f"Re-review R{idx}",
                }}
            ]}})
            claude_entries.append({"type": "user", "toolUseResult": {"resumedAgentId": "ag_rev_55"},
                                   "message": {"content": [{"type": "tool_result", "tool_use_id": f"tu_{idx}", "content": "ok"}]}})
        # Failed attempt must not count.
        claude_entries.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu_err", "name": "SendMessage", "input": {
                "to": "ag_rev_55", "summary": "Failed send", "message": "retry",
            }}
        ]}})
        claude_entries.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu_err", "is_error": True, "content": "transient error"}
        ]}})
        # In-flight 5th turn already flushed to transcript before PreToolUse runs.
        claude_entries.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu_5", "name": "SendMessage", "input": {
                "to": "ag_rev_55", "summary": "Round 5", "message": "Final check",
            }}
        ]}})
        claude_tr.write_text("\n".join(json.dumps(e) for e in claude_entries) + "\n", encoding="utf-8")

        # 5th turn (matching tool_use_id="tu_5") is allowed!
        self.assertEqual(
            self.decide(
                "SendMessage",
                {"to": "ag_rev_55", "summary": "Round 5", "message": "Final check"},
                transcript_path=str(claude_tr),
                tool_use_id="tu_5",
            ),
            {},
        )
        # Finding labels listed after a reference word (`for R1 to R8`) are not a round 8 declaration...
        for summary in (
            "Re-check fixes for R1 to R8",
            "Re-check fixes for R1-R8",
            "Re-check fixes for R6, R7 and R8",
            "Re-check fixes for R6, R7, and R8",
        ):
            with self.subTest(summary=summary):
                self.assertEqual(
                    self.decide(
                        "SendMessage",
                        {"to": "ag_rev_55", "summary": summary, "message": "Verify each fix."},
                        transcript_path=str(claude_tr),
                        tool_use_id="tu_5",
                    ),
                    {},
                )
        # ...while a round declared after such a reference still hits the cap.
        for summary in ("Re-check fixes for R1 to R4, Round 6", "Re-review after R5 R6"):
            with self.subTest(summary=summary):
                self.assertEqual(
                    self.decide(
                        "SendMessage",
                        {"to": "ag_rev_55", "summary": summary, "message": "Verify each fix."},
                        transcript_path=str(claude_tr),
                        tool_use_id="tu_5",
                    ).get("permissionDecision"),
                    "deny",
                )
        # Once tu_5 completes (5 turns done), 6th turn via SendMessage OR Agent(resume=...) is denied!
        claude_entries.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu_5", "content": "ok"}
        ]}})
        claude_tr.write_text("\n".join(json.dumps(e) for e in claude_entries) + "\n", encoding="utf-8")

        out_sm_r6 = self.decide(
            "SendMessage",
            {"to": "ag_rev_55", "message": "One more check."},
            transcript_path=str(claude_tr),
        )
        self.assertEqual(out_sm_r6.get("permissionDecision"), "deny")
        out_resume_r6 = self.decide(
            "Agent",
            {"resume": "ag_rev_55", "prompt": "One more check."},
            transcript_path=str(claude_tr),
        )
        self.assertEqual(out_resume_r6.get("permissionDecision"), "deny")
        # Messaging an unknown/parent recipient is never blocked.
        self.assertEqual(
            self.decide(
                "SendMessage",
                {"to": "parent-coordinator", "message": "Finished reviewing #55."},
                transcript_path=str(claude_tr),
            ),
            {},
        )

        # R9: >17 MiB of unrelated tool output after a native reviewer's spawn/turns must NOT lose its history,
        # and the persisted offset cache must never store raw prompt text, free-text canary phrases, synthetic `h:`
        # loop keys, `a:` aliases, or private repo names (`synthetic-private-project#42`).
        canary_tr = self.home / "claude-canary.jsonl"
        canary_tr.write_text(
            "\n".join([
                json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "tc1", "name": "Agent", "input": {
                        "subagent_type": "reviewer",
                        "prompt": "Review Synthetic Canary Credential Do Not Retain",
                    }},
                    {"type": "tool_use", "id": "tc2", "name": "Agent", "input": {
                        "subagent_type": "reviewer",
                        "name": "a:secret-alias-canary",
                        "description": "Review h:secret-loop-canary",
                        "prompt": "Review h:secret-loop-canary",
                    }},
                    {"type": "tool_use", "id": "tc3", "name": "Agent", "input": {
                        "subagent_type": "reviewer",
                        "description": "Review synthetic-private-project#42",
                        "prompt": "Review synthetic-private-project#42",
                    }},
                ]}}),
            ]) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(self.decide("Agent", {
            "subagent_type": "reviewer", "prompt": "Review #999.",
        }, transcript_path=str(canary_tr)), {})

        # R13: 5 native `Review backend (Wave A)` launches must block the 6th on BOTH cold and warm cache,
        # while `Review backend (Wave B)` remains allowed.
        wave_tr = self.home / "claude-wave.jsonl"
        wave_lines: list[str] = []
        for i in range(1, 6):
            wave_lines.append(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"w{i}", "name": "Agent", "input": {
                "subagent_type": "reviewer",
                "description": "Review backend (Wave A)",
                "prompt": f"Review backend (Wave A) check {i}.",
            }}]}}))
            wave_lines.append(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"w{i}", "content": "VERDICT: CHANGES"}]}}))
        wave_tr.write_text("\n".join(wave_lines) + "\n", encoding="utf-8")
        # First call = cold cache; second call = warm cache.
        for attempt in ("cold", "warm"):
            out_wa = self.decide("Agent", {
                "subagent_type": "reviewer",
                "description": "Review backend (Wave A)",
                "prompt": "Review backend (Wave A) check 6.",
            }, transcript_path=str(wave_tr))
            self.assertEqual(out_wa.get("permissionDecision"), "deny", attempt)
        self.assertEqual(self.decide("Agent", {
            "subagent_type": "reviewer",
            "description": "Review backend Wave A",
            "prompt": "Review backend Wave A.",
        }, transcript_path=str(wave_tr)).get("permissionDecision"), "deny")
        self.assertEqual(self.decide("Agent", {
            "subagent_type": "reviewer",
            "description": "Review backend (Wave B)",
            "prompt": "Review backend (Wave B).",
        }, transcript_path=str(wave_tr)), {})

        big_tr = self.home / "codex-big.jsonl"
        pad_line = '{"type":"tool_output","text":"' + ("p" * 4000) + '"}\n'
        with big_tr.open("w", encoding="utf-8") as stream:
            for line in codex_lines:
                stream.write(line + "\n")
            for _ in range(4500):  # ~18 MiB of unrelated tool output
                stream.write(pad_line)
        out_big_r6 = self.decide(
            "followup_task",
            {"target": "review", "message": "Verify R5 fixes after large tool output."},
            provider="codex",
            transcript_path=str(big_tr),
        )
        self.assertEqual(out_big_r6.get("permissionDecision"), "deny")
        cache_files = list((self.home / ".agents/hooks/state/native-history").glob("*.json"))
        self.assertTrue(cache_files)
        for cf in cache_files:
            raw_cache = cf.read_text(encoding="utf-8").lower()
            for forbidden in (
                "secret_review_prompt",
                "synthetic canary",
                "credential",
                "secret-loop-canary",
                "secret-alias-canary",
                "synthetic-private-project",
                "backend wave a",
            ):
                self.assertNotIn(forbidden, raw_cache, (cf.name, forbidden))

    def test_declared_research_role_persists_across_launch_send_guard_and_thread_roles(self):
        # R6: A delegate launched with role="research" and a non-keyword title ("Survey codec options")
        # must remain classified as research under its own parent, must NOT leak across parents to an
        # unrelated builder with the same title, and must expire after 14 days on lookup.
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "coord-r6"}):
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "clientRequestId": "survey-codec",
                "title": "Survey codec options",
                "role": "research",
                "task": "Compare candidate decoders.",
                "target": {"model": "gemini-4-neon"},
            }), {})
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "title": "Survey uuid codecs",
                "role": "research",
                "task": "Compare candidate decoders.",
                "target": {"model": "gemini-4-neon"},
            }), {})
            self._seed_statev2(
                [
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec", "Survey codec options", None, "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "Survey uuid codecs", None, "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asame-parent-builder", "Survey uuid codecs", None, "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    ("thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555555", "Survey uuid codecs", "/tmp/wt-same", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ab-builder", "Survey codec options", "/tmp/wb", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-other"),
                ],
                extra_runs=[
                    *[("thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                      for i in range(2, 7)],
                    *[("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                      for i in range(2, 7)],
                    *[("thread:delegated-task:cmd%3Adelegate-task%3Asame-parent-builder", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                      for i in range(2, 7)],
                    *[("thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555555", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                      for i in range(2, 7)],
                    *[("thread:delegated-task:cmd%3Adelegate-task%3Ab-builder", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                      for i in range(2, 7)],
                ],
            )
            for tid in (
                "thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec",
                "thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            ):
                self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
                    "threadId": tid,
                    "message": "Compare memory footprint across candidates.",
                }), {}, tid)
            # Distinct slugged builder, worktree builder under the SAME parent, and builder under another parent stay capped!
            for blocked_tid in (
                "thread:delegated-task:cmd%3Adelegate-task%3Asame-parent-builder",
                "thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555555",
                "thread:delegated-task:cmd%3Adelegate-task%3Ab-builder",
            ):
                out_other = self.decide("mcp__t3-code__t3_thread_send", {
                    "threadId": blocked_tid,
                    "message": "Apply one more patch.",
                })
                self.assertEqual(out_other.get("permissionDecision"), "deny", blocked_tid)
            # R6 (worktree research collision): A worktree research launch with the SAME parent and title as
            # an existing 6-run UUID builder must NOT change that builder's follow-up from denied to allowed,
            # while a newly created UUID thread for that research launch is allowed and survives a later builder launch.
            existing_wt_builder = "thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555555"
            self.assertEqual(
                self.decide("mcp__t3-code__t3_thread_send", {
                    "threadId": existing_wt_builder,
                    "message": "Apply one more patch.",
                }).get("permissionDecision"),
                "deny",
            )
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "title": "Survey uuid codecs",
                "role": "research",
                "isolation": "worktree",
                "task": "Benchmark decoders in isolated checkout.",
                "target": {"model": "gemini-4-neon"},
            }), {})
            # Pre-existing 6-run UUID worktree builder MUST remain denied!
            self.assertEqual(
                self.decide("mcp__t3-code__t3_thread_send", {
                    "threadId": existing_wt_builder,
                    "message": "Apply one more patch.",
                }).get("permissionDecision"),
                "deny",
            )
            # Newly created UUID thread for the worktree research launch resolves as research, and stays
            # bound by thread identity even after a subsequent worktree builder launch with the same title.
            new_wt_research = "thread:delegated-task:cmd%3Adelegate-task%3A22222222-3333-4444-5555-666666666666"
            later_wt_builder = "thread:delegated-task:cmd%3Adelegate-task%3A33333333-4444-5555-6666-777777777777"
            self._seed_statev2(
                [
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec", "Survey codec options", None, "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "Survey uuid codecs", None, "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    (existing_wt_builder, "Survey uuid codecs", "/tmp/wt-same", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    (new_wt_research, "Survey uuid codecs", "/tmp/wt-res", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                ],
                extra_runs=[
                    *[(existing_wt_builder, i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z") for i in range(2, 7)],
                    *[(new_wt_research, i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z") for i in range(2, 7)],
                ],
            )
            self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": new_wt_research,
                "message": "Continue benchmarking decoders.",
            }), {})
            # Subsequent implicit builder launch with same title promotes new_wt_research to by_thread and caps later_wt_builder.
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "title": "Survey uuid codecs",
                "isolation": "worktree",
                "task": "Implement winning decoder.",
                "target": {"model": "claude-sonnet-5-5"},
            }), {})
            self._seed_statev2(
                [
                    (existing_wt_builder, "Survey uuid codecs", "/tmp/wt-same", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    (new_wt_research, "Survey uuid codecs", "/tmp/wt-res", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                    (later_wt_builder, "Survey uuid codecs", "/tmp/wt-later", "subagent", "completed", None, None, "2026-11-28T00:00:00Z", None, "coord-r6"),
                ],
                extra_runs=[
                    *[(existing_wt_builder, i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z") for i in range(2, 7)],
                    *[(new_wt_research, i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z") for i in range(2, 7)],
                    *[(later_wt_builder, i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z") for i in range(2, 7)],
                ],
            )
            self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": new_wt_research,
                "message": "Finish decoder table.",
            }), {})
            self.assertEqual(
                self.decide("mcp__t3-code__t3_thread_send", {
                    "threadId": later_wt_builder,
                    "message": "Apply one more patch.",
                }).get("permissionDecision"),
                "deny",
            )
            # R6 (cap query passes worktreePath): 4 completed reviews on #42 plus 1 worktree research delegate
            # titled "Review #42" must still allow the 5th genuine review on #42.
            with patch.dict(os.environ, {"T3CODE_THREAD_ID": "coord-r6-wt"}):
                self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                    "title": "Review #42",
                    "role": "research",
                    "isolation": "worktree",
                    "task": "Research existing #42 behavior in worktree.",
                    "target": {"model": "gemini-4-neon"},
                }), {})
                self._seed_statev2([
                    *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr42-review-r{i}",
                       f"Review #42 R{i}", None, "subagent", "completed", None, None, "2026-11-28T12:00:00Z", None, "coord-r6-wt")
                      for i in range(1, 5)],
                    ("thread:delegated-task:cmd%3Adelegate-task%3A44444444-5555-6666-7777-888888888888",
                     "Review #42", "/tmp/wt-res-42", "subagent", "completed", None, None, "2026-11-28T12:00:00Z", None, "coord-r6-wt"),
                ])
                self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                    "clientRequestId": "pr42-review-r5",
                    "title": "Review #42 R5",
                    "role": "review",
                    "task": "Fifth genuine review of #42.",
                    "target": {"model": "gpt-6.2-sol"},
                }), {})
            # Persisted role file must not store raw title strings in plaintext.
            role_cache = (self.home / ".agents/hooks/state/delegate-roles.json").read_text(encoding="utf-8").lower()
            self.assertNotIn("survey codec options", role_cache)
            self.assertNotIn("survey uuid codecs", role_cache)
            # Expired cached role (>14 days old) must not resolve on lookup.
            future_ts = model_guard.time.time() + (15 * 86400)
            self.assertEqual(
                model_guard.resolve_thread_role(
                    "thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec",
                    "Survey codec options",
                    home=self.home,
                    parent_thread="coord-r6",
                    now_ts=future_ts,
                ),
                "builder",
            )

    def test_thread_send_blocks_bloated_builder_and_adversary_threads_but_allows_opt_in_and_top_level(self):
        self._seed_statev2(
            [
                ("thread:delegated-task:cmd%3Adelegate-task%3Aworker-ok", "Implement #40", "/tmp/w40", "subagent", "completed"),
                ("thread:delegated-task:cmd%3Adelegate-task%3Aworker-bloated", "Implement #42", "/tmp/w42", "subagent", "completed"),
                ("thread:delegated-task:cmd%3Adelegate-task%3Aworker-wakeups", "Implement #43", "/tmp/w43", "subagent", "completed"),
                ("thread:delegated-task:cmd%3Adelegate-task%3Afix-42-adversary-findings", "Fix #42 adversary findings", "/tmp/w42f", "subagent", "completed"),
                ("thread:delegated-task:cmd%3Adelegate-task%3Aresearch-codec", "Research codec options", None, "subagent", "completed"),
                ("thread:delegated-task:cmd%3Adelegate-task%3Aorch-w1-42-adversary-r2", "Adversary #42 R2", None, "subagent", "completed"),
                ("top-level-10", "Main Coordinator", None, None, "completed"),
            ],
            extra_runs=[
                *[("thread:delegated-task:cmd%3Adelegate-task%3Aworker-ok", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                  for i in range(2, 6)],   # 5 completed runs total (< cap 6)
                *[("thread:delegated-task:cmd%3Adelegate-task%3Aworker-bloated", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                  for i in range(2, 7)],   # 6 completed runs total (>= cap 6)
                *[("thread:delegated-task:cmd%3Adelegate-task%3Aworker-wakeups", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z", source)
                  for i, source in enumerate(["provider", "server"] * 6, start=2)],  # 1 brief + 12 wake-ups
                *[("thread:delegated-task:cmd%3Adelegate-task%3Aresearch-codec", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                  for i in range(2, 7)],   # 6 completed runs on a research delegate (not a builder!)
                *[("top-level-10", i, "completed", "2026-11-28T00:00:00Z", "2026-11-28T00:05:00Z")
                  for i in range(2, 11)],  # 10 completed runs on top-level thread
            ],
        )
        # 5 completed runs -> allowed.
        self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aworker-ok",
            "message": "Fix R4 findings on #40.",
        }), {})
        # The harness waking a builder for its own background command is not a follow-up -> allowed.
        self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aworker-wakeups",
            "message": "Fix round 1 for #43.",
        }), {})
        # R6: First-run builder fixing adversary findings & 6-run research delegate -> ALLOWED!
        self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Afix-42-adversary-findings",
            "message": "Apply the remaining parser fix on #42.",
        }), {})
        self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aresearch-codec",
            "message": "Compare decoding memory usage on AVIF vs WebP.",
        }), {})
        # 6 completed runs -> denied unless opted in with leading [extend-builder: <real reason>].
        out_bloat = self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aworker-bloated",
            "message": "Fix R6 findings on #42.",
        })
        self.assertEqual(out_bloat.get("permissionDecision"), "deny")
        self.assertIn("6 completed runs", out_bloat.get("permissionDecisionReason", ""))
        self.assertIn("[extend-builder:", out_bloat.get("permissionDecisionReason", ""))
        # R3: [extend-review: ...] and placeholder/non-leading [extend-builder: ...] must NOT bypass builder cap.
        for bad_msg in (
            "[extend-review: review approved] Apply final fix on #42.",
            "[extend-builder: <reason>] Apply final fix on #42.",
            "Apply final fix on #42. (Do not pass [extend-builder: user approved].)",
        ):
            out_wrong = self.decide("mcp__t3-code__t3_thread_send", {
                "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aworker-bloated",
                "message": bad_msg,
            })
            self.assertEqual(out_wrong.get("permissionDecision"), "deny", bad_msg)
        # Leading valid [extend-builder: ...] allows extending a bloated builder.
        self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aworker-bloated",
            "message": "[extend-builder: user approved] Apply final fix on #42.",
        }), {})
        # Top-level thread is never turn-capped.
        self.assertEqual(self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "top-level-10",
            "message": "Continue with next wave.",
        }), {})
        # Adversary child thread -> blocked as review/re-check via t3_thread_send.
        out_adv = self.decide("mcp__t3-code__t3_thread_send", {
            "threadId": "thread:delegated-task:cmd%3Adelegate-task%3Aorch-w1-42-adversary-r2",
            "message": "Run one more probe.",
        })
        self.assertEqual(out_adv.get("permissionDecision"), "deny")
        self.assertIn("fresh delegate_task", out_adv.get("permissionDecisionReason", ""))

    def test_builder_cap_excludes_parenthesized_reviews_inherited_worktrees_and_shared_design_tasks(self):
        cargo_dir = self.home / "rust-repo-cap"
        cargo_dir.mkdir()
        (cargo_dir / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

        # Parenthesized review titles & trailing round+model tags must classify as review,
        # while genuine fix-builder titles stay builders.
        for review_title in (
            "Rust rewrite: lane 35 P01/G04 PR rows re-review r3 (Opus)",
            "Rust rewrite: t3-host backup restore sidecar fix review (Gemini)",
            "Rust rewrite: lane 38 T08/P09 subagent cards review (Opus)",
            "Rust rewrite: lane 37 settings shell re-review r2 (Opus)",
            "API schema audit round 2 (GPT)",
        ):
            self.assertEqual(model_guard.classify_thread_role("", review_title), "review", review_title)
        for builder_title in (
            "Fix #42 adversary findings",
            "PR #5 fix review comments",
            "Rust rewrite: lane 32 P04/P10/P11 files panel large text + Range (Opus)",
        ):
            self.assertEqual(model_guard.classify_thread_role("", builder_title), "builder", builder_title)

        # Shared-checkout design & review tasks from a parent living in a worktree inherit the parent's
        # worktreePath in statev2; they must still match their saved non-builder roles and must not
        # consume builder concurrency slots.
        parent_wt = "/tmp/wt-parent-shared"
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "coord-wt-parent"}):
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "title": "Opaque audit pass",
                "role": "review",
                "task": "Review changes in shared checkout.",
                "target": {"model": "gemini-4-neon"},
            }, cwd=str(cargo_dir)), {})
            self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
                "title": "Builder 1: Smoked Tonal Glass",
                "role": "design",
                "task": "Build standalone HTML prototype.",
                "target": {"model": "claude-sonnet-5-5"},
            }, cwd=str(cargo_dir)), {})

        self._seed_statev2([
            ("coord-wt-parent", "Parent in worktree", parent_wt, None, "running"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-1111-2222-3333-444444444441",
             "Opaque audit pass", parent_wt, "subagent", "running", None, None, None, None, "coord-wt-parent"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-1111-2222-3333-444444444442",
             "Builder 1: Smoked Tonal Glass", parent_wt, "subagent", "running", None, None, None, None, "coord-wt-parent"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-1111-2222-3333-444444444443",
             "Rust rewrite: t3-host backup restore sidecar fix review (Gemini)", "/tmp/wt-other", "subagent", "running"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aaaaaaaaa-1111-2222-3333-444444444444",
             "Rust rewrite: lane 35 P01/G04 PR rows re-review r3 (Opus)", "/tmp/wt-other", "subagent", "running"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Ab1", "Implement #1", "/tmp/wb1", "subagent", "running"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Ab2", "Implement #2", "/tmp/wb2", "subagent", "running"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Ab3", "Implement #3", "/tmp/wb3", "subagent", "running"),
            ("thread:delegated-task:cmd%3Adelegate-task%3Ab4", "Implement #4", "/tmp/wb4", "subagent", "running"),
        ])
        self.assertEqual(model_guard._active_builder_count(self.home), 4)

        # Even at cap 4 in a compiled Cargo repo, shared-checkout role="design" is allowed,
        # while isolation="worktree" role="design" still counts as a builder and is denied.
        self.assertEqual(self.decide("mcp__t3-code__delegate_task", {
            "title": "Builder 2: Tactile Hardware",
            "role": "design",
            "task": "Build standalone HTML prototype.",
            "target": {"model": "claude-sonnet-5-5"},
        }, cwd=str(cargo_dir)), {})
        out_wt_design = self.decide("mcp__t3-code__delegate_task", {
            "title": "Builder 2: Tactile Hardware",
            "role": "design",
            "isolation": "worktree",
            "task": "Build isolated checkout prototype.",
            "target": {"model": "claude-sonnet-5-5"},
        }, cwd=str(cargo_dir))
        self.assertEqual(out_wt_design.get("permissionDecision"), "deny")
        self.assertIn("cap 4", out_wt_design.get("permissionDecisionReason", ""))


class NativeHookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="shared-hooks-")
        self.directory = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def payload(self, event="SessionStart", **kwargs):
        return {"hook_event_name": event, "session_id": "fixture-session", "source": "startup",
                "cwd": str(self.directory), **kwargs}

    @needs_rtk
    def test_codex_rewrite_preserves_all_tool_arguments(self):
        payload = self.payload("PreToolUse", tool_name="Bash",
                               tool_input={"command": "git status", "timeout_ms": 2000, "description": "fixture"})
        output = behavior.rewrite_shell(payload)["hookSpecificOutput"]
        self.assertEqual(output["updatedInput"], {**payload["tool_input"], "command": "rtk git status"})
        self.assertEqual(output["permissionDecision"], "allow")

    def test_rtk_prefix_is_not_rewritten_again(self):
        with patch.object(behavior.subprocess, "run") as run:
            for command in ("rtk git status", " rtk"):
                self.assertEqual(behavior.rewrite_shell(self.payload(
                    "PreToolUse", tool_name="Bash", tool_input={"command": command})), {})
            run.assert_not_called()

    def test_missing_rtk_leaves_the_command_alone(self):
        with patch.object(behavior.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(behavior.rewrite_shell(self.payload(
                "PreToolUse", tool_name="Bash", tool_input={"command": "git status"})), {})

    @needs_rtk
    def test_non_shell_and_unsupported_commands_are_untouched(self):
        for tool, command in (("apply_patch", "git status"), ("Bash", "this_command_has_no_rtk_equivalent")):
            self.assertEqual(behavior.rewrite_shell(self.payload(
                "PreToolUse", tool_name=tool, tool_input={"command": command})), {})

    @needs_rtk
    def test_claude_existing_rtk_contract(self):
        result = subprocess.run(["rtk", "hook", "claude"], check=False, input=json.dumps(self.payload(
            "PreToolUse", tool_name="Bash", tool_input={"command": "git status"})),
            capture_output=True, text=True, encoding="utf-8", timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"], "rtk git status")

    def test_claude_adapter_does_not_add_second_rtk_pass(self):
        with patch.object(behavior, "rewrite_shell") as rewrite:
            self.assertEqual(native.dispatch("claude", self.payload("PreToolUse")), {})
            rewrite.assert_not_called()

    def test_start_resume_compact_and_fork_context(self):
        with patch.object(native, "ROOT", self.directory), patch.object(behavior, "design_hook", side_effect=lambda *_: {}), \
             usage(startup=lambda cwd: "native fixture usage"):
            for provider in ("claude", "codex"):
                for source in ("startup", "resume", "clear", "compact", "fork"):
                    with self.subTest(provider=provider, source=source):
                        output = native.dispatch(provider, self.payload(source=source))["hookSpecificOutput"]
                        self.assertEqual(output["hookEventName"], "SessionStart")
                        self.assertEqual(output["additionalContext"], "native fixture usage")

    def test_wpo_session_skips_budget_only(self):
        with patch.dict(os.environ, {"WPO_SESSION": "fixture"}), patch.object(native, "ROOT", self.directory), \
             patch.object(behavior, "design_hook", return_value={}) as design, \
             patch.object(native, "budget", types.SimpleNamespace(startup=unittest.mock.Mock())) as stand_in:
            native.dispatch("codex", self.payload())
            design.assert_called_once()
            stand_in.startup.assert_not_called()

    def test_hooks_work_without_the_private_usage_module(self):
        with patch.object(native, "ROOT", self.directory), patch.object(behavior, "design_hook", return_value={}), \
             patch.object(native, "budget", None):
            self.assertEqual(native.dispatch("claude", self.payload()), {})

    def test_design_failure_preserves_usage_context(self):
        with patch.object(native, "ROOT", self.directory), patch.object(behavior, "design_hook", side_effect=OSError), \
             usage(startup=lambda cwd: "usage survives"):
            output = native.dispatch("codex", self.payload())
            self.assertEqual(output["hookSpecificOutput"]["additionalContext"], "usage survives")

    def test_usage_failure_preserves_design_and_gives_agent_a_refresh_command(self):
        for provider in ("claude", "codex"):
            with patch.object(native, "ROOT", self.directory), \
                 patch.object(behavior, "design_hook", return_value={"hookSpecificOutput": {
                     "hookEventName": "SessionStart", "additionalContext": "design context"}}), \
                 usage(startup=unittest.mock.Mock(side_effect=OSError("PRIVATE"))):
                output = native.dispatch(provider, self.payload())["hookSpecificOutput"]
                self.assertTrue(output["additionalContext"].startswith("design context\n"))
                self.assertIn("UNKNOWN", output["additionalContext"])
                self.assertIn("python3 -I -B ~/.agents/usage/budget.py --refresh", output["additionalContext"])
                self.assertNotIn("PRIVATE", json.dumps(output))

    def test_project_design_hook_takes_precedence_for_each_provider(self):
        for provider, relative in (("claude", ".claude/settings.local.json"), ("codex", ".codex/hooks.json")):
            path = self.directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"hooks": {"PostToolUse": [{"matcher": "Edit|Write", "hooks": [
                {"type": "command", "command": "impeccable hook"}]}]}}))
            payload = self.payload("PostToolUse", tool_name="apply_patch")
            self.assertTrue(behavior.matching_project_design_hook(provider, payload, self.directory / "other-home"))
            with patch.object(behavior, "matching_project_design_hook", return_value=True), \
                 patch.object(behavior.subprocess, "run") as run:
                self.assertEqual(behavior.design_hook(provider, payload, ROOT), {})
                run.assert_not_called()

    def test_nonmatching_project_hook_does_not_suppress_global(self):
        path = self.directory / ".codex/hooks.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [
            {"command": "impeccable hook"}]}]}}))
        self.assertFalse(behavior.matching_project_design_hook("codex", self.payload(
            "PostToolUse", tool_name="apply_patch"), self.directory / "other-home"))

    def test_project_design_hook_precedence_for_grok_and_antigravity(self):
        other_home = self.directory / "other-home"
        # Grok: .grok/hooks/*.json (including matcher="*", snake_case event, Stop, and bad regex isolation).
        grok_proj = self.directory / "grok-proj"
        (grok_proj / ".grok/hooks").mkdir(parents=True)
        (grok_proj / ".grok/hooks/impeccable.json").write_text(json.dumps({
            "hooks": {
                "post_tool_use": [
                    {"matcher": "[invalid-regex", "hooks": [{"command": "other"}]},
                    {"matcher": "^search_replace$", "hooks": [{"command": "impeccable hook"}]},
                ],
                "stop": [{"hooks": [{"command": "impeccable hook"}]}],
            }
        }), encoding="utf-8")
        sr = {"hook_event_name": "PostToolUse", "cwd": str(grok_proj), "tool_name": "Edit", "toolName": "search_replace"}
        hl = {"hook_event_name": "PostToolUse", "cwd": str(grok_proj), "tool_name": "Edit", "toolName": "hashline_edit"}
        self.assertTrue(behavior.matching_project_design_hook("grok", sr, other_home))
        # Narrow alias matching: ^search_replace$ must not suppress hashline_edit.
        self.assertFalse(behavior.matching_project_design_hook("grok", hl, other_home))
        self.assertTrue(behavior.matching_project_design_hook("grok", {"hook_event_name": "Stop", "cwd": str(grok_proj)}, other_home))
        # Wildcard matcher "*" matches without raising re.error.
        (grok_proj / ".grok/hooks/impeccable.json").write_text(json.dumps({
            "hooks": {"PostToolUse": [{"matcher": "*", "hooks": [{"command": "impeccable hook"}]}]}
        }), encoding="utf-8")
        self.assertTrue(behavior.matching_project_design_hook("grok", hl, other_home))
        # Home directory itself is excluded.
        self.assertFalse(behavior.matching_project_design_hook("grok", sr, grok_proj))

        # Grok: .grok/config.toml and Claude compat (.claude/settings.local.json) honoring [compat.claude] hooks = false.
        grok_compat = self.directory / "grok-compat"
        (grok_compat / ".claude").mkdir(parents=True)
        (grok_compat / ".claude/settings.local.json").write_text(json.dumps({
            "hooks": {"PostToolUse": [{"matcher": "Edit|Write", "hooks": [{"command": "impeccable hook"}]}]}
        }), encoding="utf-8")
        compat_payload = {"hook_event_name": "PostToolUse", "cwd": str(grok_compat), "tool_name": "Edit", "toolName": "search_replace"}
        self.assertTrue(behavior.matching_project_design_hook("grok", compat_payload, other_home))
        (grok_compat / ".grok").mkdir()
        (grok_compat / ".grok/config.toml").write_text("[compat.claude]\nhooks = false\n", encoding="utf-8")
        self.assertFalse(behavior.matching_project_design_hook("grok", compat_payload, other_home))
        # Home-level [compat.claude] hooks = false also disables project Claude compat scan,
        # while an explicit project [compat.claude] hooks = true re-enables it.
        (grok_compat / ".grok/config.toml").unlink()
        (other_home / ".grok").mkdir(parents=True)
        (other_home / ".grok/config.toml").write_text("[compat.claude]\nhooks = false\n", encoding="utf-8")
        self.assertFalse(behavior.matching_project_design_hook("grok", compat_payload, other_home))
        (grok_compat / ".grok/config.toml").write_text("[compat.claude]\nhooks = true\n", encoding="utf-8")
        self.assertTrue(behavior.matching_project_design_hook("grok", compat_payload, other_home))

        # Grok flat hook entries (afterFileEdit in JSON and [[hooks.stop]] in .grok/config.toml).
        grok_flat = self.directory / "grok-flat"
        (grok_flat / ".grok/hooks").mkdir(parents=True)
        (grok_flat / ".grok/hooks/flat.json").write_text(json.dumps({
            "hooks": {"afterFileEdit": [{"command": "impeccable hook"}]}
        }), encoding="utf-8")
        (grok_flat / ".grok/config.toml").write_text(
            '[[hooks.stop]]\ncommand = "impeccable hook"\n', encoding="utf-8"
        )
        self.assertTrue(behavior.matching_project_design_hook(
            "grok", {"hook_event_name": "PostToolUse", "cwd": str(grok_flat), "tool_name": "Edit", "toolName": "search_replace"},
            other_home))
        self.assertTrue(behavior.matching_project_design_hook(
            "grok", {"hook_event_name": "Stop", "cwd": str(grok_flat)}, other_home))
        # Malformed non-string matcher (e.g. 123 or []) never acts as a wildcard.
        (grok_flat / ".grok/hooks/flat.json").write_text(json.dumps({
            "hooks": {"PostToolUse": [{"matcher": 123, "hooks": [{"command": "impeccable hook"}]}]}
        }), encoding="utf-8")
        self.assertFalse(behavior.matching_project_design_hook(
            "grok", {"hook_event_name": "PostToolUse", "cwd": str(grok_flat), "tool_name": "Edit", "toolName": "search_replace"},
            other_home))

        # Antigravity: all 4 workspace roots, $schema key, enabled: false, matcher "*", flat Stop, narrow tool match.
        for folder in (".agents", ".agent", "_agents", "_agent"):
            with self.subTest(folder=folder):
                proj = self.directory / f"agy-{folder}"
                (proj / folder).mkdir(parents=True)
                (proj / folder / "hooks.json").write_text(json.dumps({
                    "$schema": "https://example.test/hooks.schema.json",
                    "disabled-impeccable": {
                        "enabled": False,
                        "PostToolUse": [{"matcher": "*", "hooks": [{"command": "impeccable hook"}]}],
                        "Stop": [{"command": "impeccable hook"}],
                    },
                    "active-impeccable": {
                        "PostToolUse": [
                            {"matcher": "[broken", "hooks": [{"command": "other"}]},
                            {"matcher": "^write_file$", "hooks": [{"command": "impeccable hook"}]},
                        ],
                        "Stop": [{"command": "impeccable hook"}],
                    },
                }), encoding="utf-8")
                self.assertTrue(behavior.matching_project_design_hook(
                    "antigravity", {"hook_event_name": "PostToolUse", "cwd": str(proj), "tool_name": "Write"}, other_home))
                # ^write_file$ must not suppress edit_file.
                self.assertFalse(behavior.matching_project_design_hook(
                    "antigravity", {"hook_event_name": "PostToolUse", "cwd": str(proj), "tool_name": "Edit"}, other_home))
                self.assertTrue(behavior.matching_project_design_hook(
                    "antigravity", {"hook_event_name": "Stop", "cwd": str(proj)}, other_home))
                # Home directory itself is excluded.
                self.assertFalse(behavior.matching_project_design_hook(
                    "antigravity", {"hook_event_name": "Stop", "cwd": str(proj)}, proj))

    def test_missing_engine_has_explicit_manual_fallback(self):
        with patch.object(behavior.shutil, "which", return_value=None), \
             patch.dict(os.environ, {"IMPECCABLE_BIN": ""}):
            result = behavior.design_hook("codex", self.payload(), self.directory)
        self.assertIn("manual detector", result["systemMessage"])

    def test_engine_resolution_order(self):
        skill = self.directory / "skills" / "impeccable"
        sibling = skill / "scripts" / "bin" / "linux-x64" / "impeccable"
        sibling.parent.mkdir(parents=True)
        sibling.write_text("#!/bin/sh\n")
        sibling.chmod(0o755)
        override = self.directory / "override"
        override.write_text("#!/bin/sh\n")
        override.chmod(0o755)
        with patch.object(behavior.shutil, "which", return_value="/usr/bin/impeccable"), \
             patch("platform.machine", return_value="x86_64"):
            with patch.dict(os.environ, {"IMPECCABLE_BIN": str(override)}):
                self.assertEqual(behavior.impeccable_engine(skill), override)
            with patch.dict(os.environ, {"IMPECCABLE_BIN": ""}):
                self.assertEqual(behavior.impeccable_engine(skill), sibling)
            sibling.unlink()
            with patch.dict(os.environ, {"IMPECCABLE_BIN": ""}):
                self.assertEqual(behavior.impeccable_engine(skill), Path("/usr/bin/impeccable"))

    @needs_engine
    def test_real_engine_edit_apply_patch_stop_and_dedup(self):
        isolated_home = patch.dict(os.environ, {"HOME": str(self.directory)})
        isolated_home.start()
        self.addCleanup(isolated_home.stop)
        file = self.directory / "view.html"
        file.write_text('<div style="background:linear-gradient(red,blue);background-clip:text;color:transparent">Hello</div>')
        for tool in ("Write", "apply_patch"):
            payload = self.payload("PostToolUse", session_id=f"fixture-{tool}", tool_name=tool,
                                   tool_input={"file_path": str(file)} if tool == "Write" else {
                                       "command": f"*** Begin Patch\n*** Update File: {file}\n@@\n+fixture\n*** End Patch"})
            result = behavior.design_hook("claude" if tool == "Write" else "codex", payload, ROOT)
            self.assertIn("gradient-text", result["hookSpecificOutput"]["additionalContext"])
            stop = behavior.design_hook("codex", self.payload("Stop", session_id=f"fixture-{tool}", stop_hook_active=False), ROOT)
            self.assertNotIn("gradient-text", json.dumps(stop))
            again = behavior.design_hook("codex", self.payload("Stop", session_id=f"fixture-{tool}", stop_hook_active=True), ROOT)
            self.assertEqual(again, {})

    def test_registration_command_runs_under_sh(self):
        command = register.python_command(Path.home(), "hooks/native.py", "claude")
        self.assertEqual(command, 'python3 -I -B "$HOME/.agents/hooks/native.py" claude')
        payload = self.payload("PreToolUse", tool_name="Bash", tool_input={"command": "git status"})
        home = self.directory / "home"
        (home / ".agents/hooks").mkdir(parents=True)
        for name in ("native.py", "behavior.py", "model_guard.py", "rust_cache_guard.py", "tmp_guard.py", "vcs_guard.py",
                     "fix_route.py", "t3_folders.py"):
            shutil.copy2(ROOT / "hooks" / name, home / ".agents/hooks" / name)
        result = subprocess.run(["sh", "-c", command], check=False, input=json.dumps(payload), capture_output=True,
                                text=True, timeout=8, env={**os.environ, "HOME": str(home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})  # git status is allowed; Claude does not rewrite it

    def test_malformed_cli_input_does_not_echo_sensitive_data(self):
        result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "hooks/native.py"), "codex"],
                                check=False, input="secret-fixture-not-json", capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("secret-fixture", result.stdout + result.stderr)
        self.assertIn("systemMessage", json.loads(result.stdout))

    def test_local_markers_store_no_prompts_arguments_or_replies(self):
        payload = self.payload("Stop", last_assistant_message="PRIVATE", tool_input={"command": "PRIVATE"}, prompt="PRIVATE")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: behavior.record_marker("codex", payload, self.directory), range(12)))
        files = list(self.directory.glob("markers/*/*.json"))
        self.assertEqual(len(files), 12)
        for file in files:
            self.assertNotIn("PRIVATE", file.read_text())
            self.assertNotIn("fixture-session", file.read_text())
        summary = journal.summarize(self.directory)
        self.assertEqual(summary["sessions"][0]["events"], {"Stop": 12})
        self.assertNotIn("PRIVATE", json.dumps(summary))


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hook-registration-")
        self.home = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def test_registered_commands_are_portable_and_matcher_is_bash_only(self):
        for provider in ("claude", "codex"):
            handlers = register.handlers(Path.home(), provider)
            commands = {h["command"] for groups in handlers.values() for g in groups for h in g["hooks"]}
            self.assertEqual(commands, {f'python3 -I -B "$HOME/.agents/hooks/native.py" {provider} || true'})
        for provider in ("claude", "codex"):
            pre_tool = register.handlers(Path.home(), provider)["PreToolUse"][0]
            self.assertEqual(pre_tool["matcher"], "^Bash$")
            self.assertEqual(pre_tool["hooks"][0]["timeout"], 5)
            self.assertEqual(register.handlers(Path.home(), provider)["PreToolUse"][1]["matcher"],
                             model_guard.MATCHER)

    def test_t3_pull_request_tools_reach_the_route_guard(self):
        # dotfiles#47, #48: T3's PR tools must not route around a denied gh pr create.
        for provider in ("claude", "codex"):
            matchers = [group["matcher"] for group in register.handlers(self.home, provider)["PreToolUse"]]
            for tool in ("mcp__t3-code__pull_request_create", "mcp__t3_code__pull_request_create",
                         "mcp__t3-code-direct__pull_request_create", "mcp__t3-code__tool_call",
                         "mcp__t3-code__pull_request_update", "mcp__t3_code__pull_request_update",
                         "mcp__t3-code-direct__pull_request_update"):
                with self.subTest(provider=provider, tool=tool):
                    self.assertTrue(any(re.fullmatch(matcher, tool) for matcher in matchers))
            for tool in ("mcp__t3-code__pull_request_read", "mcp__t3-code__pull_request_merge",
                         "mcp__other__pull_request_create", "mcp__t3-code__pull_request_create_x",
                         "mcp__other__pull_request_update", "mcp__t3-code__pull_request_updates"):
                with self.subTest(provider=provider, tool=tool):
                    self.assertFalse(any(re.fullmatch(matcher, tool) for matcher in matchers))

    def test_thread_transfer_matches_registered_hook(self):
        for provider in ("claude", "codex"):
            matcher = register.handlers(self.home, provider)["PreToolUse"][1]["matcher"]
            for tool in ("mcp__t3-code__t3_thread_transfer", "mcp__t3_code__t3_thread_transfer"):
                with self.subTest(provider=provider, tool=tool):
                    self.assertIsNotNone(re.fullmatch(matcher, tool))

    def test_missing_hook_script_passes_through_for_claude_and_codex(self):
        for provider in ("claude", "codex"):
            command = register.handlers(Path.home(), provider)["PreToolUse"][0]["hooks"][0]["command"]
            result = subprocess.run(["sh", "-c", command], check=False, input="{}", capture_output=True, text=True,
                                    timeout=10, env={**os.environ, "HOME": str(self.home)})
            self.assertEqual((result.returncode, result.stdout), (0, ""), provider)

    def test_hand_merged_home_relative_registration_is_recognised_as_owned(self):
        home = self.home
        config = {"hooks": {event: groups for event, groups in register.handlers(Path.home(), "claude").items()}}
        self.assertEqual(register.owned_view(config, home, "claude").keys(), config["hooks"].keys())
        self.assertEqual(register.generated(config, home, "claude")["hooks"].keys(), config["hooks"].keys())

    def test_statusline_is_registered_only_when_the_usage_script_exists(self):
        self.assertNotIn("statusLine", register.generated({}, self.home, "claude"))
        (self.home / ".agents/usage").mkdir(parents=True)
        (self.home / ".agents/usage/budget.py").write_text("")
        status = register.generated({}, self.home, "claude")["statusLine"]
        self.assertTrue(status["command"].endswith('/.agents/usage/budget.py" --claude-statusline'))

    def test_legacy_usage_hook_is_recognized_with_any_python(self):
        for python in ("python3", "/usr/bin/python3", "C:/Python311/python.exe"):
            command = f"{python} -I {self.home.as_posix()}/.claude/hooks/usage_budget.py --hook"
            self.assertTrue(register.legacy_handler({"command": command}, self.home))

    def test_legacy_impeccable_guard_is_recognized_narrowly(self):
        path = (self.home / ".claude/skills/impeccable/scripts/impeccable").as_posix()
        handler = {"command": f'[ ! -f "{path}" ] || "{path}" hook'}
        self.assertTrue(register.legacy_handler(handler, self.home))
        self.assertFalse(register.legacy_handler({"command": handler["command"] + "; unrelated"}, self.home))

    def test_preserves_rtk_native_settings_and_other_hooks(self):
        rtk = {"matcher": "Bash", "hooks": [{"type": "command", "command": "rtk hook claude"}]}
        original = {"env": {"KEEP": "yes"}, "model": "unchanged", "hooks": {"PreToolUse": [rtk],
                    "Stop": [{"hooks": [{"command": "other checker"}]}]}, "enabledPlugins": {"delta@zed-industries": True}}
        desired = register.generated(original, self.home, "claude")
        self.assertEqual(desired["hooks"]["PreToolUse"][0], rtk)
        guard = desired["hooks"]["PreToolUse"][1]
        self.assertEqual(guard["matcher"], "^Bash$")
        self.assertEqual(guard["hooks"][0]["timeout"], 5)
        self.assertIn('hooks/native.py" claude', guard["hooks"][0]["command"])
        self.assertEqual(desired["hooks"]["Stop"][0], original["hooks"]["Stop"][0])
        for key in ("env", "model", "enabledPlugins"):
            self.assertEqual(desired[key], original[key])
        self.assertEqual(register.generated(desired, self.home, "claude"), desired)

    def test_statusline_collision_is_not_overwritten(self):
        with self.assertRaises(ValueError):
            register.generated({"statusLine": {"command": "user-owned"}}, self.home, "claude")

    def test_backup_idempotence_and_drift_refusal(self):
        path = self.home / ".claude/settings.json"
        path.parent.mkdir()
        original = b'{"theme":"fixture"}'
        path.write_bytes(original)
        self.assertEqual(register.synchronize(self.home), ["claude", "codex"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(register.synchronize(self.home, apply=True), ["claude", "codex"])
        backups = list((self.home / ".agents/hooks/backups").glob("*/claude.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(register.synchronize(self.home), [])
        config = json.loads(path.read_text())
        config["hooks"]["Stop"][-1]["hooks"][0]["timeout"] = 1
        path.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError, "drift"):
            register.synchronize(self.home, apply=True)

    def test_codex_mcp_file_is_never_touched(self):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        path.write_bytes(b"# unrelated native config\n")
        register.synchronize(self.home, apply=True)
        self.assertEqual(path.read_bytes(), b"# unrelated native config\n")


if __name__ == "__main__":
    unittest.main()
