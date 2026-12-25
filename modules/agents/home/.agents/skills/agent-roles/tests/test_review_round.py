"""Isolated offline regression tests for coordinator-side review-round allocation and guard/watcher parity."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

AGENTS_ROOT = Path(os.path.abspath(__file__)).parents[3]
SCRIPT = AGENTS_ROOT / "skills" / "agent-roles" / "scripts" / "review_round.py"
HOOKS_DIR = AGENTS_ROOT / "hooks"
ORCH_SCRIPTS = AGENTS_ROOT / "skills" / "orchestration" / "scripts"
for _p in (str(HOOKS_DIR), str(ORCH_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import model_guard  # noqa: E402
import native  # noqa: E402
import resource_watch  # noqa: E402

HEALTHY_HOST = {
    "mem_avail_gib": 32.0,
    "root_free_gib": 50.0,
    "target_free_gib": 50.0,
    "shm_free_gib": 24.0,
    "shm_total_gib": 46.0,
}

HOSTILE_PROMPTS = (
    "Inspect git diff origin/main for correctness bugs. Round 9 of the bracket fails in src/bracket.py.",
    "Check fix for #99 regressions and inspect changes to modules/agents/home/.agents/roles/adversary.md.",
    "Evaluate test coverage and edge cases in the parser changes. No other context.",
)
PLAIN_TASK = "Review the image loader changes for correctness. Check archive reopening and cancellation."


def _t3_thread_id(client_request_id: str, cmd_uuid: str = "11111111-2222-3333-4444-555555555555") -> str:
    """Match T3's live persisted delegated-task thread_id encoding."""
    return "thread:delegated-task:" + urllib.parse.quote(
        f"command:mcp:{cmd_uuid}:delegate-task:{client_request_id}",
        safe="",
    )


def _init_statev2(home: Path) -> Path:
    db = home / ".t3/userdata/statev2.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_threads "
            "(thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_runs "
            "(run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT, requested_at TEXT, completed_at TEXT, "
            "payload_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_messages "
            "(message_id TEXT PRIMARY KEY, payload_json TEXT)"
        )
        conn.commit()
    finally:
        conn.close()
    return db


def _append_statev2_thread(
    home: Path,
    *,
    thread_id: str,
    title: str,
    parent_thread: str,
    status: str = "completed",
    ts: str = "2026-11-28T12:00:00Z",
    worktree_path: str | None = "/tmp/shared-parent-wt",
) -> None:
    """Persist a delegated thread row in T3 statev2 WITHOUT payload role (cold statev2)."""
    db = _init_statev2(home)
    conn = sqlite3.connect(db)
    try:
        payload = {
            "worktreePath": worktree_path,
            "lineage": {"relationshipToParent": "subagent", "parentThreadId": parent_thread},
        }
        conn.execute(
            "INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL, NULL, ?)",
            (thread_id, title, ts, json.dumps(payload)),
        )
        completed_at = ts if status not in ("running", "starting", "preparing", "queued") else None
        conn.execute(
            "INSERT OR REPLACE INTO orchestration_v2_projection_runs VALUES (?, ?, 1, ?, ?, ?, '{}')",
            (f"run:{thread_id}", thread_id, status, ts, completed_at),
        )
        conn.commit()
    finally:
        conn.close()


class ReviewRoundTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="review-round-")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.parent = "coord-isolated-1"
        self.ts = "2026-11-28T12:00:00Z"
        self.now_ts = resource_watch._parse_iso_ts("2026-11-28T12:05:00Z")

    def _run_cli(self, *cli_args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("T3CODE_THREAD_ID", "AGENTS_MAX_REVIEW_ROUNDS")}
        env["HOME"] = str(self.home)
        env["T3CODE_THREAD_ID"] = self.parent
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *cli_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )

    def _guard_decide(self, tool: str, tool_input: dict, **extra) -> dict | None:
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": tool_input,
            "parent_thread_id": self.parent,
            **extra,
        }
        real_dt = model_guard.datetime
        with patch.object(Path, "home", return_value=self.home), \
             patch.object(model_guard, "routing", None), \
             patch.object(model_guard, "_host_resources", return_value=HEALTHY_HOST), \
             patch.object(model_guard.agent_memory, "reserve_builders", return_value=None), \
             patch.object(model_guard, "datetime") as mock_dt:
            mock_dt.now.return_value = real_dt.fromtimestamp(self.now_ts, tz=model_guard.timezone.utc)
            mock_dt.fromisoformat.side_effect = real_dt.fromisoformat
            return model_guard.guard(payload, home=self.home)

    def _decision(self, res: dict | None) -> str:
        if not res:
            return "allow"
        return str(res.get("hookSpecificOutput", {}).get("permissionDecision", "allow"))

    def test_codex_names_show_focus_and_target_and_keep_legacy_history(self):
        result = self._run_cli("open", "--target", "zen-icon", "--kind", "review",
                               "--seats", "code", "visual", "render:adversary", "--harness", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        names = [s["spawn_agent"]["task_name"] for s in json.loads(result.stdout)["seats"]]
        self.assertEqual(names, ["code_review__zen_icon", "visual_review__zen_icon", "render_adversary__zen_icon"])
        old = "seat_pjsw4lljnz3gk4tufuwwg33vnzrws3bnoiys2y3pmrsq"
        self.assertEqual(model_guard._extract_slug("/root/" + old), "zen-invert--council-r1-code")
        new = model_guard.native_review_label("zen-invert--council-r1-code")
        self.assertEqual(model_guard.review_loop_keys(old, ""), model_guard.review_loop_keys(new, ""))
        self.assertEqual(model_guard.extract_review_round(new, ""), 1)
        with self.assertRaises(ValueError):
            model_guard.native_review_label("zen-invert--council-r1-code--p0123456789ab")

    def test_readable_names_preserve_seat_identity(self):
        labels = set()
        for target in ("dock-icons", "core.review--issue-82", "core_review--issue-82",
                       "core-review--issue-82", "repo--name--issue-82-wave-a", "a._b--issue-1"):
            for number in (1, 2, 5, 6, 26, 27, 999):
                for retry in ("", "--try2"):
                    slug = f"{target}--review-r{number}-user-interface{retry}"
                    label = model_guard.native_review_label(slug)
                    self.assertRegex(label, r"^[a-z0-9_]+$")
                    self.assertNotRegex(label, r"(?:^|_)r[0-9]+(?:_|$)")
                    self.assertNotIn(label, labels)
                    labels.add(label)
                    self.assertEqual(model_guard._extract_slug("/root/" + label), slug)

    def test_same_seat_is_distinct_across_t3_parents(self):
        ids = []
        for parent in (self.parent, "coord-isolated-2", self.parent):
            result = self._run_cli(
                "open", "--target", "#88", "--seats", "correctness",
                "--parent-thread", parent, "--harness", "t3",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            unit = json.loads(result.stdout)["seats"][0]["delegate_task"]
            self.assertRegex(unit["clientRequestId"], r"^[a-z0-9-]+$")
            self.assertEqual(model_guard.extract_review_round(_t3_thread_id(unit["clientRequestId"]), unit["title"]), 1)
            ids.append(unit["clientRequestId"])
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(ids[0], ids[2])

    def test_before_after_three_plus_two_blank_chat_council_and_watcher_parity(self):
        # BEFORE (regression baseline): 3 unnumbered reviews + 2 unnumbered rechecks exhaust the 5-round cap.
        for idx, seat in enumerate(("correctness", "security", "testing", "recheck-a", "recheck-b"), start=1):
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(f"issue-41-council-{seat}"),
                title=f"Council #41 ({seat})",
                parent_thread=self.parent,
                ts=self.ts,
            )
        unnumbered_r3 = self._guard_decide("mcp__t3-code__delegate_task", {
            "clientRequestId": "issue-41-council-final",
            "title": "Council #41 (final)",
            "role": "review",
            "task": HOSTILE_PROMPTS[0],
        })
        self.assertEqual(self._decision(unnumbered_r3), "deny")
        un_anom = resource_watch.loop_anomalies(self.home, parent_thread=self.parent, warn_review_rounds=1, now_ts=self.now_ts)
        un_by_key = {item["loop_key"]: item["rounds"] for item in un_anom["review_loops"]}
        self.assertEqual(un_by_key["#41"], 5)

        # AFTER (documented executable path): 3 blank-chat seats in R1 + 2 blank-chat seats in R2 = 2 rounds;
        # R3..R5 accepted; real R6 denied unless explicitly approved with [extend-review: <reason>].
        round_file = self.home / "scratch" / "round.json"
        p1 = self._run_cli(
            "open", "--target", "#42", "--seats", "correctness", "security", "testing",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["lanes"]["review"]["round"], 1)
        for seat_spec in d1["seats"]:
            self.assertNotIn("task", seat_spec["delegate_task"])
            dt = {**seat_spec["delegate_task"], "task": PLAIN_TASK}
            self.assertNotRegex(dt["title"], r"\b(?:R|Round)\s*\d+\b")
            self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt)), "allow")
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(dt["clientRequestId"]),
                title=dt["title"],
                parent_thread=self.parent,
                ts=self.ts,
            )

        # Remove delegate-roles.json to prove cold statev2 / resource_watch parity without warm cache.
        (self.home / ".agents/hooks/state/delegate-roles.json").unlink(missing_ok=True)

        # Round 2: 2 recheck seats after fixes -> auto-allocates round 2.
        p2 = self._run_cli(
            "open", "--target", "#42", "--seats", "correctness", "testing",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        d2 = json.loads(p2.stdout)
        self.assertEqual(d2["lanes"]["review"]["round"], 2)
        for seat_spec in d2["seats"]:
            self.assertNotIn("task", seat_spec["delegate_task"])
            dt = {**seat_spec["delegate_task"], "task": PLAIN_TASK}
            self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt)), "allow")
            self.assertEqual(dt["task"], PLAIN_TASK)
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(dt["clientRequestId"]),
                title=dt["title"],
                parent_thread=self.parent,
                ts=self.ts,
            )

        (self.home / ".agents/hooks/state/delegate-roles.json").unlink(missing_ok=True)

        # Guard and resource_watch must both count exactly 2 rounds (5 threads) on #42.
        g_num, g_un = model_guard.query_review_rounds(
            self.home, title_key="#42", slug_key="#42", lane="review", parent_thread=self.parent, now_ts=self.now_ts,
        )
        self.assertEqual((g_num, g_un), ({1, 2}, 0))
        self.assertEqual(model_guard.effective_review_rounds(g_num, g_un), 2)
        anom = resource_watch.loop_anomalies(self.home, parent_thread=self.parent, warn_review_rounds=1, now_ts=self.now_ts)
        by_key = {(item["loop_key"], item["lane"]): item for item in anom["review_loops"]}
        self.assertEqual(by_key[("#42", "review")]["rounds"], 2)
        self.assertEqual(by_key[("#42", "review")]["completed_or_open_threads"], 5)
        # No false breach at default thresholds.
        anom_default = resource_watch.loop_anomalies(self.home, parent_thread=self.parent, now_ts=self.now_ts)
        self.assertFalse(any(item["loop_key"] == "#42" for item in anom_default["review_loops"]))

        # Round 3..5 allowed (including multiple seats in Round 5).
        for expected_rd in (3, 4, 5):
            seats = ["correctness", "testing"] if expected_rd == 5 else ["correctness"]
            pr = self._run_cli(
                "open", "--target", "#42", "--seats", *seats,
                "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
            )
            self.assertEqual(pr.returncode, 0, pr.stderr)
            dr = json.loads(pr.stdout)
            self.assertEqual(dr["lanes"]["review"]["round"], expected_rd)
            for seat_spec in dr["seats"]:
                dt = {**seat_spec["delegate_task"], "task": HOSTILE_PROMPTS[0]}
                self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt)), "allow")
                _append_statev2_thread(
                    self.home,
                    thread_id=_t3_thread_id(dt["clientRequestId"]),
                    title=dt["title"],
                    parent_thread=self.parent,
                    ts=self.ts,
                )

        # Real Round 6: CLI exits 3 (exceeds_cap=true) and never injects [extend-review: ...].
        p6 = self._run_cli(
            "open", "--target", "#42", "--seats", "correctness",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p6.returncode, 3)
        d6 = json.loads(p6.stdout)
        self.assertTrue(d6["exceeds_cap"])
        self.assertEqual(d6["lanes"]["review"]["round"], 6)
        self.assertNotIn("[extend-review:", p6.stdout)

        # Even with --allow-over-cap, model_guard still blocks R6 without explicit leading [extend-review: <reason>].
        p6_ok = self._run_cli(
            "open", "--target", "#42", "--seats", "correctness", "--allow-over-cap",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p6_ok.returncode, 0, p6_ok.stderr)
        dt6 = {**json.loads(p6_ok.stdout)["seats"][0]["delegate_task"], "task": HOSTILE_PROMPTS[0]}
        denied_r6 = self._guard_decide("mcp__t3-code__delegate_task", dt6)
        self.assertEqual(self._decision(denied_r6), "deny")
        self.assertIn("[extend-review:", denied_r6["hookSpecificOutput"]["permissionDecisionReason"])

        # Explicit user-approved extension allows R6 via coordinator-controlled `title` (keeping `task` blank-chat)
        # AND via `task`, while placeholder/mid-title directives stay denied and watcher still counts R6 cleanly.
        for bad_title in (
            "[extend-review: <reason>] Council #42 (correctness)",
            "[extend-review: reason] Council #42 (correctness)",
            "Council #42 [extend-review: user approved R6] (correctness)",
        ):
            self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", {**dt6, "title": bad_title})), "deny", bad_title)
        dt6_meta_approved = {**dt6, "title": "[extend-review: user approved R6] " + dt6["title"]}
        self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt6_meta_approved)), "allow")
        dt6_task_approved = {**dt6, "task": "[extend-review: user approved R6]\n" + HOSTILE_PROMPTS[0]}
        self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt6_task_approved)), "allow")

        # Persisting the approved R6 title still parses identically in cold statev2 and resource_watch (6 rounds).
        _append_statev2_thread(
            self.home,
            thread_id=_t3_thread_id(dt6_meta_approved["clientRequestId"]),
            title=dt6_meta_approved["title"],
            parent_thread=self.parent,
            ts=self.ts,
        )
        anom6 = resource_watch.loop_anomalies(self.home, parent_thread=self.parent, warn_review_rounds=1, now_ts=self.now_ts)
        by_key6 = {(item["loop_key"], item["lane"]): item["rounds"] for item in anom6["review_loops"]}
        self.assertEqual(by_key6[("#42", "review")], 6)

        # Direct and standard T3 MCP aliases all enforce the same R6 cap via native.dispatch across Claude & Codex.
        for provider, tool_alias in (
            ("claude", "mcp__t3-code__delegate_task"),
            ("claude", "mcp__t3_code__delegate_task"),
            ("claude", "mcp__t3-code-direct__delegate_task"),
            ("codex", "mcp__t3_code__delegate_task"),
            ("codex", "mcp__t3_code_direct__delegate_task"),
        ):
            self.assertRegex(tool_alias, model_guard.MATCHER, tool_alias)
            payload = {
                "hook_event_name": "PreToolUse",
                "tool_name": tool_alias,
                "tool_input": dt6,
                "parent_thread_id": self.parent,
            }
            with patch.object(Path, "home", return_value=self.home), \
                 patch.object(model_guard, "routing", None), \
                 patch.object(model_guard, "_host_resources", return_value=HEALTHY_HOST):
                reply = native.dispatch(provider, payload)
            self.assertEqual(self._decision(reply), "deny", (provider, tool_alias))

        # Single-harness flag trims output to only the requested launcher payload.
        p_t3 = self._run_cli("open", "--target", "#43", "--seats", "logic", "--harness", "t3", "--home", str(self.home))
        self.assertEqual(p_t3.returncode, 0, p_t3.stderr)
        seat0 = json.loads(p_t3.stdout)["seats"][0]
        self.assertIn("delegate_task", seat0)
        for omitted in ("agent", "spawn_agent", "invoke_subagent"):
            self.assertNotIn(omitted, seat0)

    def test_serial_seats_retries_same_sha_followup_and_mixed_unnumbered_transition(self):
        round_file = self.home / "scratch" / "serial.json"
        # Open R1 with 2 seats; seat 1 completes before serial seat 3 and retry attempt 2 launch.
        p1 = self._run_cli(
            "open", "--target", "#55", "--seats", "correctness", "security",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        s1, s2 = json.loads(p1.stdout)["seats"]
        for spec in (s1, s2):
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(spec["delegate_task"]["clientRequestId"]),
                title=spec["delegate_task"]["title"],
                parent_thread=self.parent,
                ts=self.ts,
            )

        # Add serial seat 3 and retry attempt 2 on the SAME open round 1.
        p_serial = self._run_cli("seat", "--round-file", str(round_file), "--seat", "testing")
        self.assertEqual(p_serial.returncode, 0, p_serial.stderr)
        s3 = json.loads(p_serial.stdout)
        self.assertEqual(s3["round"], 1)
        self.assertRegex(s3["delegate_task"]["clientRequestId"], r"^issue-55--council-r1-testing--p[0-9a-f]{12}$")

        p_retry = self._run_cli("seat", "--round-file", str(round_file), "--seat", "correctness", "--attempt", "2")
        self.assertEqual(p_retry.returncode, 0, p_retry.stderr)
        s1_retry = json.loads(p_retry.stdout)
        self.assertEqual(s1_retry["round"], 1)
        self.assertRegex(s1_retry["delegate_task"]["clientRequestId"], r"^issue-55--council-r1-correctness--try2--p[0-9a-f]{12}$")

        for spec in (s3, s1_retry):
            dt = {**spec["delegate_task"], "task": HOSTILE_PROMPTS[2]}
            self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt)), "allow")
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(dt["clientRequestId"]),
                title=dt["title"],
                parent_thread=self.parent,
                ts=self.ts,
            )

        # All 4 threads (parallel + serial + retry) still count as 1 round in guard and watcher.
        g_num, g_un = model_guard.query_review_rounds(
            self.home, title_key="#55", slug_key="#55", lane="review", parent_thread=self.parent, now_ts=self.now_ts,
        )
        self.assertEqual(model_guard.effective_review_rounds(g_num, g_un), 1)
        anom = resource_watch.loop_anomalies(self.home, parent_thread=self.parent, warn_review_rounds=1, now_ts=self.now_ts)
        by_key = {item["loop_key"]: item for item in anom["review_loops"]}
        self.assertEqual(by_key["#55"]["rounds"], 1)
        self.assertEqual(by_key["#55"]["completed_or_open_threads"], 4)

        # Intentionally separate follow-up on unchanged SHA/diff advances monotonically via `open`,
        # even when no new statev2 row was written between consecutive `open` calls.
        p2 = self._run_cli(
            "open", "--target", "#55", "--seats", "correctness",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(json.loads(p2.stdout)["lanes"]["review"]["round"], 2)
        p3 = self._run_cli(
            "open", "--target", "#55", "--seats", "correctness",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertEqual(json.loads(p3.stdout)["lanes"]["review"]["round"], 3)

        # Regression guard: `open --round 2` when floor is already 3 must fail closed.
        p_regress = self._run_cli(
            "open", "--target", "#55", "--seats", "correctness", "--round", "2",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p_regress.returncode, 2)

        # Mixed transition: 2 pre-existing unnumbered reviews -> `open` allocates R3 (not R1).
        for seat in ("alpha", "beta"):
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(f"issue-56-council-{seat}"),
                title=f"Council #56 ({seat})",
                parent_thread=self.parent,
                ts=self.ts,
            )
        p_mix = self._run_cli(
            "open", "--target", "#56", "--seats", "correctness",
            "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p_mix.returncode, 0, p_mix.stderr)
        self.assertEqual(json.loads(p_mix.stdout)["lanes"]["review"]["round"], 3)

    def test_distinct_loops_waves_and_mixed_code_council_lanes_stay_independent(self):
        round_file = self.home / "scratch" / "multi.json"
        # Advance #60 review lane to 2 rounds first.
        for _ in range(2):
            p = self._run_cli(
                "open", "--target", "#60", "--seats", "rules", "code-health",
                "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            for spec in json.loads(p.stdout)["seats"]:
                _append_statev2_thread(
                    self.home,
                    thread_id=_t3_thread_id(spec["delegate_task"]["clientRequestId"]),
                    title=spec["delegate_task"]["title"],
                    parent_thread=self.parent,
                    ts=self.ts,
                )

        # Mixed-lane Code Council call: review lane advances to R3, adversary lane starts independently at R1!
        p_code = self._run_cli(
            "open", "--target", "#60",
            "--seats",
            "correctness:adversary", "security:adversary", "performance:adversary",
            "data-structures:adversary", "testing:adversary",
            "blind-p1:review", "rules:review", "duplication:review", "style:review", "code-health:review",
            "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home),
        )
        self.assertEqual(p_code.returncode, 0, p_code.stderr)
        d_code = json.loads(p_code.stdout)
        self.assertEqual(d_code["lanes"]["review"]["round"], 3)
        self.assertEqual(d_code["lanes"]["adversary"]["round"], 1)
        for spec in d_code["seats"]:
            dt = {**spec["delegate_task"], "task": HOSTILE_PROMPTS[1]}
            self.assertEqual(self._decision(self._guard_decide("mcp__t3-code__delegate_task", dt)), "allow")
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(dt["clientRequestId"]),
                title=dt["title"],
                parent_thread=self.parent,
                ts=self.ts,
            )

        # Blind phase 2 switches to adversary lane on the SAME open adversary round 1.
        p_bp2 = self._run_cli(
            "seat", "--round-file", str(round_file), "--target", "#60", "--seat", "blind-p2:adversary",
        )
        self.assertEqual(p_bp2.returncode, 0, p_bp2.stderr)
        bp2 = json.loads(p_bp2.stdout)
        self.assertEqual(bp2["lane"], "adversary")
        self.assertEqual(bp2["round"], 1)
        _append_statev2_thread(
            self.home,
            thread_id=_t3_thread_id(bp2["delegate_task"]["clientRequestId"]),
            title=bp2["delegate_task"]["title"],
            parent_thread=self.parent,
            ts=self.ts,
        )

        # Distinct loops & waves in the same round file stay isolated: #61, #60 Wave A, #60 Wave B.
        for target, wave in (("#61", None), ("#60", "Wave A"), ("#60", "Wave B")):
            cmd = ["open", "--target", target, "--seats", "correctness", "testing", "--round-file", str(round_file), "--parent-thread", self.parent, "--home", str(self.home)]
            if wave:
                cmd += ["--wave", wave]
            pw = self._run_cli(*cmd)
            self.assertEqual(pw.returncode, 0, pw.stderr)
            dw = json.loads(pw.stdout)
            self.assertEqual(dw["lanes"]["review"]["round"], 1, (target, wave))
            for spec in dw["seats"]:
                _append_statev2_thread(
                    self.home,
                    thread_id=_t3_thread_id(spec["delegate_task"]["clientRequestId"]),
                    title=spec["delegate_task"]["title"],
                    parent_thread=self.parent,
                    ts=self.ts,
                )

        # Cold watcher parity across every loop, wave, and lane.
        (self.home / ".agents/hooks/state/delegate-roles.json").unlink(missing_ok=True)
        anom = resource_watch.loop_anomalies(self.home, parent_thread=self.parent, warn_review_rounds=1, now_ts=self.now_ts)
        by_key = {(item["loop_key"], item["lane"]): item["rounds"] for item in anom["review_loops"]}
        self.assertEqual(by_key[("#60", "review")], 3)
        self.assertEqual(by_key[("#60", "adversary")], 1)
        self.assertEqual(by_key[("#61", "review")], 1)
        self.assertEqual(by_key[("#60 wave a", "review")], 1)
        self.assertEqual(by_key[("#60 wave b", "review")], 1)

    def test_native_harnesses_blank_chat_three_plus_two_and_read_only_query(self):
        # 1. Claude Agent: 3 seats R1 + 2 seats R2 with hostile blank-chat prompts -> R3 allowed, R6 denied,
        #    and `review_round.py open --transcript` never mutates native-history cache.
        claude_tr = self.home / "claude.jsonl"
        c_lines: list[str] = []
        idx = 0
        for rd, seats in ((1, ("correctness", "security", "testing")), (2, ("correctness", "testing"))):
            p = self._run_cli(
                "open", "--target", "#70", "--seats", *seats,
                "--transcript", str(claude_tr), "--home", str(self.home),
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            d = json.loads(p.stdout)
            self.assertEqual(d["lanes"]["review"]["round"], rd)
            for s_idx, spec in enumerate(d["seats"]):
                idx += 1
                inp = {**spec["agent"], "prompt": HOSTILE_PROMPTS[s_idx % len(HOSTILE_PROMPTS)]}
                self.assertEqual(self._decision(self._guard_decide("Agent", inp, transcript_path=str(claude_tr))), "allow")
                c_lines.append(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"tu_{idx}", "name": "Agent", "input": inp}]}}))
                c_lines.append(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"tu_{idx}", "content": f"agentId: ag-{idx}"}]}}))
            claude_tr.write_text("\n".join(c_lines) + "\n", encoding="utf-8")

        # Clear any hook cache written by guard, then verify read-only CLI query creates zero cache files.
        cache_dir = self.home / ".agents/hooks/state/native-history"
        if cache_dir.is_dir():
            for f in cache_dir.iterdir():
                f.unlink()
        p_c3 = self._run_cli("open", "--target", "#70", "--seats", "correctness", "--transcript", str(claude_tr), "--home", str(self.home))
        self.assertEqual(p_c3.returncode, 0, p_c3.stderr)
        self.assertEqual(json.loads(p_c3.stdout)["lanes"]["review"]["round"], 3)
        self.assertEqual(list(cache_dir.iterdir()) if cache_dir.is_dir() else [], [])
        inp_c3 = {**json.loads(p_c3.stdout)["seats"][0]["agent"], "prompt": HOSTILE_PROMPTS[0]}
        self.assertEqual(self._decision(self._guard_decide("Agent", inp_c3, transcript_path=str(claude_tr))), "allow")

        # 2. Codex spawn_agent: 3 seats R1 + 2 seats R2 with hostile blank-chat messages -> R3 allowed, R6 denied.
        codex_tr = self.home / "codex.jsonl"
        x_lines: list[str] = []
        idx = 0
        for rd, seats in ((1, ("correctness", "data-structures", "testing")), (2, ("correctness", "testing"))):
            p = self._run_cli(
                "open", "--target", "fix-auth", "--seats", *seats,
                "--transcript", str(codex_tr), "--home", str(self.home),
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            d = json.loads(p.stdout)
            self.assertEqual(d["lanes"]["review"]["round"], rd)
            for s_idx, spec in enumerate(d["seats"]):
                idx += 1
                inp = {**spec["spawn_agent"], "message": HOSTILE_PROMPTS[s_idx % len(HOSTILE_PROMPTS)]}
                self.assertRegex(inp["task_name"], r"^[a-z0-9_]+$")
                self.assertNotRegex(inp["task_name"], r"(?:^|_)r[0-9]+(?:_|$)")
                self.assertEqual(self._decision(self._guard_decide("spawn_agent", inp, transcript_path=str(codex_tr))), "allow")
                x_lines.append(json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": f"c_{idx}", "name": "spawn_agent", "arguments": json.dumps(inp)}}))
                x_lines.append(json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": f"c_{idx}", "output": json.dumps({"task_name": "/root/" + inp["task_name"]})}}))
            codex_tr.write_text("\n".join(x_lines) + "\n", encoding="utf-8")
        p_x3 = self._run_cli("open", "--target", "fix-auth", "--seats", "correctness", "--transcript", str(codex_tr), "--home", str(self.home))
        self.assertEqual(p_x3.returncode, 0, p_x3.stderr)
        self.assertEqual(json.loads(p_x3.stdout)["lanes"]["review"]["round"], 3)
        inp_x3 = {**json.loads(p_x3.stdout)["seats"][0]["spawn_agent"], "message": HOSTILE_PROMPTS[1]}
        self.assertEqual(self._decision(self._guard_decide("spawn_agent", inp_x3, transcript_path=str(codex_tr))), "allow")

        # 3. Antigravity invoke_subagent: 3 seats R1 + 2 seats R2 with hostile blank-chat Prompts -> R3 allowed.
        agy_tr = self.home / "agy.jsonl"
        a_lines: list[str] = []
        step = 0
        for rd, seats in ((1, ("correctness", "security", "testing")), (2, ("correctness", "testing"))):
            p = self._run_cli(
                "open", "--target", "#72", "--seats", *seats,
                "--transcript", str(agy_tr), "--home", str(self.home),
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            d = json.loads(p.stdout)
            self.assertEqual(d["lanes"]["review"]["round"], rd)
            specs = []
            for s_idx, spec in enumerate(d["seats"]):
                inp = {**spec["invoke_subagent"], "Prompt": HOSTILE_PROMPTS[s_idx % len(HOSTILE_PROMPTS)]}
                self.assertNotRegex(inp["Role"], r"\b(?:R|Round)\s*\d+\b")
                specs.append(inp)
            step += 1
            args = {"Subagents": specs}
            self.assertEqual(self._decision(self._guard_decide("invoke_subagent", args, transcript_path=str(agy_tr))), "allow")
            a_lines.append(json.dumps({"step_index": step, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": f"a_{step}", "name": "invoke_subagent", "arguments": args}]}))
            a_lines.append(json.dumps({"step_index": step + 100, "type": "TOOL_RESPONSE", "tool_call_id": f"a_{step}", "content": json.dumps({"conversationId": f"conv-{step}"})}))
            agy_tr.write_text("\n".join(a_lines) + "\n", encoding="utf-8")
        p_a3 = self._run_cli("open", "--target", "#72", "--seats", "correctness", "--transcript", str(agy_tr), "--home", str(self.home))
        self.assertEqual(p_a3.returncode, 0, p_a3.stderr)
        self.assertEqual(json.loads(p_a3.stdout)["lanes"]["review"]["round"], 3)
        inp_a3 = {**json.loads(p_a3.stdout)["seats"][0]["invoke_subagent"], "Prompt": HOSTILE_PROMPTS[0]}
        self.assertEqual(self._decision(self._guard_decide("invoke_subagent", {"Subagents": [inp_a3]}, transcript_path=str(agy_tr))), "allow")
        p_a6 = self._run_cli("open", "--target", "#72", "--seats", "testing", "--round", "6", "--transcript", str(agy_tr))
        self.assertEqual(p_a6.returncode, 3, p_a6.stderr)
        inp_a6 = {**json.loads(p_a6.stdout)["seats"][0]["invoke_subagent"], "Prompt": HOSTILE_PROMPTS[0]}
        self.assertEqual(self._decision(self._guard_decide("invoke_subagent", {"Subagents": [inp_a3, inp_a6]}, transcript_path=str(agy_tr))), "deny")

    def test_distinct_named_targets_keep_separate_budgets(self):
        first = self._run_cli("open", "--target", "issue82-review-cleanup", "--seats", "logic", "--round", "5")
        self.assertEqual(first.returncode, 0, first.stderr)
        unit = json.loads(first.stdout)["seats"][0]["delegate_task"]
        _append_statev2_thread(
            self.home, thread_id=_t3_thread_id(unit["clientRequestId"]), title=unit["title"],
            parent_thread=self.parent, ts=self.ts,
        )
        second = self._run_cli(
            "open", "--target", "issue82-review-routing", "--seats", "logic", "--parent-thread", self.parent,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        result = json.loads(second.stdout)
        self.assertEqual(result["loop_key"], "issue82-review-routing")
        self.assertEqual(result["lanes"]["review"]["round"], 1)
        unit = result["seats"][0]["delegate_task"]
        self.assertEqual(self._decision(self._guard_decide(
            "mcp__t3-code__delegate_task", {**unit, "task": PLAIN_TASK},
        )), "allow")
        _append_statev2_thread(
            self.home, thread_id=_t3_thread_id(unit["clientRequestId"]), title=unit["title"],
            parent_thread=self.parent, ts=self.ts,
        )
        watcher = resource_watch.loop_anomalies(
            self.home, parent_thread=self.parent, warn_review_rounds=1, now_ts=self.now_ts,
        )
        self.assertEqual({r["loop_key"]: r["rounds"] for r in watcher["review_loops"]}, {"issue82-review-cleanup": 5, "issue82-review-routing": 1})

        first = self._run_cli("open", "--target", "policy-review-cleanup", "--seats", "logic", "--round", "5")
        self.assertEqual(first.returncode, 0, first.stderr)
        task = {**json.loads(first.stdout)["seats"][0]["spawn_agent"], "message": PLAIN_TASK}
        transcript = self.home / "codex.jsonl"
        transcript.write_text(json.dumps({
            "type": "response_item",
            "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "call_1", "arguments": json.dumps(task)},
        }) + "\n", encoding="utf-8")
        second = self._run_cli(
            "open", "--target", "policy-review-routing", "--seats", "logic", "--transcript", str(transcript),
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["lanes"]["review"]["round"], 1)

    def test_numbered_legacy_id_keeps_explicit_issue_in_plain_task(self):
        for suffix in ("r1-logic", "r2-logic", "r3-logic", "r4-logic", "legacy"):
            _append_statev2_thread(
                self.home, thread_id=_t3_thread_id(f"issue-82-council-{suffix}"),
                title="Council #82 (logic)", parent_thread=self.parent, ts=self.ts,
            )
        for title in ("", "Review parser error handling"):
            result = self._guard_decide("mcp__t3-code__delegate_task", {
                "clientRequestId": "renamed-review-r5-logic",
                "role": "review",
                "title": title,
                "task": "Review only for #82. Check parser error handling.",
            })
            self.assertEqual(self._decision(result), "deny", title)

    def test_existing_named_review_budget_and_qualified_native_identity(self):
        for number in range(1, 6):
            _append_statev2_thread(
                self.home, thread_id=_t3_thread_id(f"legacy-auth-{number}"),
                title="Review Fix Auth", parent_thread=self.parent, ts=self.ts,
            )
        existing = self._run_cli(
            "open", "--target", "Fix Auth", "--seats", "logic", "--parent-thread", self.parent,
        )
        self.assertEqual(existing.returncode, 3, existing.stderr)
        for number, seat in enumerate(("logic", "testing", "coverage", "design", "scope"), 1):
            _append_statev2_thread(
                self.home, thread_id=_t3_thread_id(f"legacy-cache-{number}"),
                title="Review cache Wave A", parent_thread=self.parent, ts=self.ts,
            )
        existing = self._run_cli(
            "open", "--target", "cache", "--wave", "Wave A", "--seats", "logic",
            "--parent-thread", self.parent,
        )
        self.assertEqual(existing.returncode, 3, existing.stderr)

        first = self._run_cli("open", "--target", "core.review#82", "--seats", "logic", "--round", "5")
        self.assertEqual(first.returncode, 0, first.stderr)
        seat = json.loads(first.stdout)["seats"][0]
        transcript = self.home / "codex.jsonl"
        transcript.write_text(json.dumps({
            "type": "response_item",
            "payload": {
                "type": "function_call", "name": "spawn_agent", "call_id": "core-review",
                "arguments": json.dumps({**seat["spawn_agent"], "message": PLAIN_TASK}),
            },
        }) + "\n", encoding="utf-8")
        for target, expected in (("core.review#82", 6), ("core-review#82", 1), ("core-review-82", 1)):
            with self.subTest(target=target):
                opened = self._run_cli(
                    "open", "--target", target, "--seats", "logic", "--transcript", str(transcript),
                )
                self.assertEqual(opened.returncode, 3 if expected == 6 else 0, opened.stderr)
                self.assertEqual(json.loads(opened.stdout)["lanes"]["review"]["round"], expected)
                if expected == 1:
                    other = json.loads(opened.stdout)["seats"][0]["delegate_task"]
                    self.assertNotEqual(other["clientRequestId"], seat["delegate_task"]["clientRequestId"])
        unit = seat["delegate_task"]
        self.assertEqual(model_guard.canonical_loop_key(unit["clientRequestId"], unit["title"]), "core.review#82")

    def test_native_legacy_title_ignores_later_issue_reference(self):
        transcript = self.home / "claude.jsonl"
        events = [
            {"type": "assistant", "message": {"content": [{
                "type": "tool_use", "name": "Agent", "id": f"call-{number}",
                "input": {
                    "subagent_type": "reviewer", "description": "Review Fix Auth",
                    "prompt": "Check token expiry.\nCheck the regression for #99.",
                },
            }]}}
            for number in range(1, 6)
        ]
        transcript.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        result = self._run_cli("open", "--target", "Fix Auth", "--seats", "logic", "--transcript", str(transcript))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)["lanes"]["review"]["round"], 6)

    def test_native_history_ignores_non_object_arguments(self):
        transcript = self.home / "transcript.jsonl"
        transcript.write_text(json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "invalid", "name": "invoke_subagent", "arguments": "[]"}],
        }) + "\n", encoding="utf-8")
        self.assertEqual(model_guard.query_review_rounds(
            self.home, title_key="#42", slug_key="#42", lane="review", transcript_path=str(transcript),
        ), (set(), 0))

    def test_t3_launcher_requires_caller_and_preserves_single_letter_repo_and_wave(self):
        for number in range(1, 6):
            _append_statev2_thread(
                self.home, thread_id=_t3_thread_id(f"qualified-wave-{number}"),
                title="Council x#42 Wave 1-a", parent_thread="another-caller", ts=self.ts,
            )
        args = ("open", "--target", "x#42", "--wave", "Wave 1-a", "--seats", "logic", "--harness", "t3")
        no_parent = {"T3CODE_THREAD_ID": ""}
        missing = self._run_cli(*args, env_extra=no_parent)
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn("--parent-thread", missing.stderr)
        blocked = self._run_cli(*args, "--parent-thread", "another-caller", env_extra=no_parent)
        self.assertEqual(blocked.returncode, 3, blocked.stderr)
        result = json.loads(blocked.stdout)
        self.assertEqual(result["loop_key"], "x#42 wave 1-a")
        self.assertEqual(result["lanes"]["review"]["round"], 6)

        isolated = self._run_cli(*args, "--parent-thread", self.parent, env_extra=no_parent)
        self.assertEqual(isolated.returncode, 0, isolated.stderr)
        self.assertEqual(json.loads(isolated.stdout)["lanes"]["review"]["round"], 1)
        ids = []
        for target in ("x#42", "x-42"):
            formed = self._run_cli("open", "--target", target, "--seats", "logic", "--harness", "t3")
            self.assertEqual(formed.returncode, 0, formed.stderr)
            ids.append(json.loads(formed.stdout)["seats"][0]["delegate_task"]["clientRequestId"])
        self.assertNotEqual(*ids)

    def test_punctuation_in_topic_names_keeps_separate_budgets(self):
        for number in range(1, 6):
            _append_statev2_thread(
                self.home, thread_id=_t3_thread_id(f"legacy-api-{number}"),
                title="Review api.v2", parent_thread=self.parent, ts=self.ts,
            )
        ids = []
        for target, exit_code in (("api.v2", 3), ("api-v2", 0)):
            with self.subTest(target=target):
                result = self._run_cli("open", "--target", target, "--seats", "logic")
                ids.append(json.loads(result.stdout)["seats"][0]["delegate_task"]["clientRequestId"])
                self.assertEqual(result.returncode, exit_code, result.stderr)
        self.assertNotEqual(*ids)

    def test_retry_id_does_not_collide_with_seat_name(self):
        args = ("--target", "#42", "--round", "1", "--harness", "t3")
        retry = self._run_cli("seat", *args, "--seat", "logic", "--attempt", "2")
        separate = self._run_cli("seat", *args, "--seat", "logic-try2")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(separate.returncode, 0, separate.stderr)
        self.assertNotEqual(
            json.loads(retry.stdout)["delegate_task"]["clientRequestId"],
            json.loads(separate.stdout)["delegate_task"]["clientRequestId"],
        )

    def test_antigravity_batch_continuation_matches_role_or_all_plausible_seats(self):
        transcript = self.home / "agy.jsonl"

        def seat(issue, round_num, focus):
            result = self._run_cli("open", "--target", issue, "--seats", focus, "--round", str(round_num))
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)["seats"][0]["invoke_subagent"]

        def write_batch(seats, results, continuation=None):
            entries = [
                {"type": "PLANNER_RESPONSE", "tool_calls": [{
                    "id": "batch", "name": "invoke_subagent", "arguments": {"Subagents": seats},
                }]},
                {"type": "TOOL_RESPONSE", "tool_call_id": "batch", "content": json.dumps(results)},
            ]
            if continuation:
                entries.append({"type": "PLANNER_RESPONSE", "tool_calls": [{
                    "id": "message", "name": "send_message", "arguments": continuation,
                }]})
            transcript.write_text("".join(json.dumps(event) + "\n" for event in entries), encoding="utf-8")

        capped = seat("#90", 5, "logic")
        other = seat("#91", 1, "testing")
        to_capped = {"Recipient": "conversation-one", "Message": PLAIN_TASK}
        to_other = {"Recipient": "conversation-two", "Message": PLAIN_TASK}
        # The result order differs from the request order.
        write_batch([capped, other], [
            {"Role": other["Role"], "conversationId": to_other["Recipient"]},
            {"Role": capped["Role"], "conversationId": to_capped["Recipient"]},
        ])
        for request, expected in ((to_capped, "deny"), (to_other, "allow")):
            with self.subTest(recipient=request["Recipient"]):
                reply = self._guard_decide("send_message", request, transcript_path=str(transcript))
                self.assertEqual(self._decision(reply), expected)

        for field in ("conversationId", "conversation_id"):
            write_batch([capped, other], [{field: to_other["Recipient"]}])
            reply = self._guard_decide("send_message", to_other, transcript_path=str(transcript))
            with self.subTest(field=field):
                self.assertEqual(self._decision(reply), "deny")

        write_batch([capped, other], [
            {"Role": other["Role"], "error": "Hook denied a nested tool call"},
            {"Role": capped["Role"], "conversationId": to_capped["Recipient"]},
        ])
        reply = self._guard_decide("send_message", to_capped, transcript_path=str(transcript))
        self.assertEqual(self._decision(reply), "deny")

        same_round = seat("#91", 1, "logic")
        write_batch([same_round, other], [{"conversationId": to_other["Recipient"]}], continuation=to_other)
        self.assertEqual(model_guard.query_review_rounds(
            self.home, title_key="#91", slug_key="#91", lane="review", transcript_path=str(transcript),
        ), ({1}, 1))

    def test_validation_rejects_colliding_seats_targets_waves_and_preserves_anti_evasion(self):
        bad_seats = (
            "r1", "r6a", "round6", "round-2", "round_3",
            "wave1", "part-a", "phase-i", "stage2", "slice-1", "milestone-1",
            "adversary", "adversarial", "seat:bogus", "bad(seat)", "two words",
        )
        for bad in bad_seats:
            p = self._run_cli("open", "--target", "#80", "--seats", bad, "--home", str(self.home))
            self.assertEqual(p.returncode, 2, (bad, p.stdout, p.stderr))

        # Duplicate normalized seats rejected.
        p_dup = self._run_cli("open", "--target", "#80", "--seats", "Foo_Bar", "foo-bar", "--home", str(self.home))
        self.assertEqual(p_dup.returncode, 2)

        # Bad targets and waves rejected.
        for bad_target in ("42", "ui", "code", "pr", "db", "parser-r18", "R2 migration", "adversary-lane"):
            p = self._run_cli("open", "--target", bad_target, "--seats", "correctness", "--home", str(self.home))
            self.assertEqual(p.returncode, 2, (bad_target, p.stdout, p.stderr))
        p_wave = self._run_cli("open", "--target", "#80", "--wave", "auth", "--seats", "correctness", "--home", str(self.home))
        self.assertEqual(p_wave.returncode, 2)

        # Anti-evasion preserved: renamed unnumbered slug with empty/generic title cannot bypass 5 rounds on #81.
        for rd in range(1, 6):
            _append_statev2_thread(
                self.home,
                thread_id=_t3_thread_id(f"issue-81-council-r{rd}-correctness"),
                title="Council #81 (correctness)",
                parent_thread=self.parent,
                ts=self.ts,
            )
        for title in ("", "Code Review"):
            evade = self._guard_decide("mcp__t3-code__delegate_task", {
                "clientRequestId": "brand-new-id-review",
                "title": title,
                "role": "review",
                "task": "Review only for #81.",
            })
            self.assertEqual(self._decision(evade), "deny", title)


if __name__ == "__main__":
    unittest.main()
