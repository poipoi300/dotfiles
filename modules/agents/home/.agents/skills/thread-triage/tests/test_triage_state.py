import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "triage_state.py"
NOW = "2026-01-10T12:00:00Z"
EARLIER = "2026-01-10T11:00:00Z"


def live(thread_id, project="p1", status="idle", updated=EARLIER, items: Any = 10, snoozed="-", title=None):
    return "\t".join([thread_id, project, status, updated, str(items), snoozed, title or f"Title {thread_id}"])


def l1(thread_id, state: Any = "Handled", **changes):
    return {
        "thread_id": thread_id,
        "state": state,
        "doom_loop": "none",
        "confidence": "high",
        "last_msg_pos": 9,
        "one_liner": f"Summary of {thread_id}",
        "closing_quote": "All done.",
        "unresolved_asks": [],
        "open_decision": "",
        "doom_loop_evidence": {"goal_quote": "", "attempt_quotes": []},
        "friction_type": "none",
        "friction_quote": "",
        "referenced_ids": [],
        "artifacts": [],
        "open_pr_count": 0,
        "open_issue_count": 0,
        "needs_deep_dive": False,
        **changes,
    }


LOOP = {
    "doom_loop": "suspected",
    "doom_loop_evidence": {"goal_quote": "Fix the build", "attempt_quotes": ["retry one", "retry two"]},
}


class TriageCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="triage-state-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "state"
        self.runs_made = 0

    def cli(self, *args, stdin="", now=NOW, code=0, env=None) -> Any:
        command = [sys.executable, "-I", "-B", str(SCRIPT), "--now", now]
        if env is None:
            command += ["--state-dir", str(self.root)]
        done = subprocess.run(
            [*command, *map(str, args)], input=stdin, capture_output=True, encoding="utf-8", env=env, timeout=30
        )
        self.assertEqual(done.returncode, code, f"stdout: {done.stdout}\nstderr: {done.stderr}")
        self.assertNotIn("Traceback", done.stderr)
        self.stderr = done.stderr
        return json.loads(done.stdout) if done.stdout else None

    def plan(self, *rows, args=(), now=NOW, code=0):
        self.runs_made += 1
        run_id = f"run-{self.runs_made:03d}"
        return self.cli("plan", "--run-id", run_id, *args, stdin="\n".join(rows), now=now, code=code)

    def merge(self, plan, *records, args=(), now=NOW, code=0):
        run_dir = Path(plan["run_dir"])
        if records:
            (run_dir / "batch-01.json").write_text(json.dumps(records), encoding="utf-8")
        return self.cli("merge", "--run-dir", run_dir, *args, now=now, code=code)

    def seed(self, rows, records, now=NOW):
        return self.merge(self.plan(*rows, now=now), *records, now=now)

    def state(self):
        return json.loads((self.root / "state.json").read_text(encoding="utf-8"))["environments"]["local"]


def reads(plan):
    return {thread["thread_id"]: thread for batch in plan["batches"] for thread in batch["threads"]}


def carried(plan):
    return {thread["thread_id"]: thread for thread in plan["carried_forward"]}


class PlanInputTests(TriageCase):
    def test_new_threads_are_read_and_plan_is_saved(self):
        plan = self.plan(live("a"), live("b"))
        self.assertEqual({i: t["reason"] for i, t in reads(plan).items()}, {"a": "new_thread", "b": "new_thread"})
        self.assertIsNone(reads(plan)["a"]["after_position"])
        self.assertIsNone(reads(plan)["a"]["prior"])
        self.assertEqual(json.loads((Path(plan["run_dir"]) / "plan.json").read_text()), plan)
        self.assertEqual(Path(plan["batches"][0]["output_file"]), Path(plan["run_dir"]) / "batch-01.json")

    def test_six_columns_header_and_crlf(self):
        row = f"a\tp1\tidle\t{EARLIER}\t3\t"
        plan = self.plan("thread_id\tproject_id\tstatus\tupdated_at\titem_count\tsnoozed_until\r", row + "\r", "")
        self.assertEqual(reads(plan)["a"]["item_count"], 3)
        self.assertIsNone(reads(plan)["a"]["snoozed_until"])
        self.assertEqual(reads(plan)["a"]["title"], "")

    def test_json_matches_t3_thread_list_and_equals_tsv(self):
        self.seed([live("a")], [l1("a")])
        thread = {
            "threadId": "a", "projectId": "p1", "title": "Title a", "status": "idle", "itemCount": 10,
            "updatedAt": "2026-01-10T06:00:00.000-05:00", "snoozedUntil": None, "settledAt": None, "model": "x",
        }  # fmt: skip
        plan = self.cli("plan", "--format", "json", stdin=json.dumps([thread]))
        self.assertIn("a", carried(plan))

    def test_bad_input_fails_and_leaves_no_state(self):
        bad_rows = {
            "columns": "a\tp1\tidle",
            "unknown status": live("a", status="sleeping"),
            "not an integer": live("a", items="ten"),
            "non-negative": live("a", items=-1),
            "UTC offset": live("a", updated="2026-01-10T11:00:00"),
            "invalid ISO": live("a", snoozed="tomorrow"),
            "updated_at: timestamp '0001-01-01T00:00:00+14:00' is out of range": live("a", updated="0001-01-01T00:00:00+14:00"),
            "snoozed_until: timestamp '9999-12-31T23:59:59-14:00' is out of range": live("a", snoozed="9999-12-31T23:59:59-14:00"),
            "twice": live("a") + "\n" + live("a", items=11),
            "stdin is empty": "",
        }
        for message, row in bad_rows.items():
            with self.subTest(message):
                self.plan(row, code=2)
                self.assertIn(message, self.stderr)
        self.cli("plan", "--format", "json", stdin="{", code=2)
        self.cli("plan", "--format", "json", stdin="{}", code=2)
        self.cli("plan", "--format", "json", stdin="[" * 200_000, code=2)
        self.assertIn("nested too deeply", self.stderr)
        self.assertFalse((self.root / "state.json").exists())

    def test_empty_json_array_is_a_valid_empty_snapshot(self):
        self.assertEqual(self.cli("plan", "--format", "json", stdin="[]")["counts"]["live"], 0)

    def test_exclusions(self):
        self.seed([live("d")], [l1("d")])
        self.cli("record", "--exclude", "d")
        args = ("--self-thread", "a", "--exclude", "b", "--exclude", "c")
        plan = self.plan(*(live(i) for i in "abcde"), args=args)
        self.assertEqual(list(reads(plan)), ["e"])
        self.assertEqual(
            {item["thread_id"]: item["reason"] for item in plan["excluded"]},
            {"a": "self_thread", "b": "exclude_flag", "c": "exclude_flag", "d": "recorded_exclusion"},
        )
        self.cli("record", "--include", "d")
        self.assertIn("d", carried(self.plan(live("d"))))

    def test_batches_respect_size_and_keep_projects_together(self):
        rows = [live(f"{project}{n}", project=project) for n in range(4) for project in ("x", "y", "z")]
        plan = self.plan(*rows, live("w0", project="w"), live("w1", project="w"))
        self.assertTrue(all(len(batch["threads"]) <= 6 for batch in plan["batches"]))
        self.assertEqual(len(reads(plan)), 14)
        for project in "wxyz":
            self.assertEqual(sum(project in batch["project_ids"] for batch in plan["batches"]), 1)
        self.assertEqual(len(self.plan(*rows, args=("--batch-size", 2))["batches"]), 6)

    def test_run_id_is_validated_and_never_reused(self):
        self.cli("plan", "--run-id", "../escape", stdin=live("a"), code=2)
        self.cli("plan", "--run-id", "one", stdin=live("a"))
        self.cli("plan", "--run-id", "one", stdin=live("a"), code=2)
        self.assertIn("already exists", self.stderr)
        self.assertRegex(self.cli("plan", stdin=live("a"))["run_id"], r"^20260110T120000Z-[0-9a-f]{6}$")

    def test_default_state_dir_follows_xdg_state_home(self):
        self.root.mkdir()
        self.cli("plan", "--run-id", "x", stdin=live("a"), env={"XDG_STATE_HOME": str(self.root)})
        self.assertTrue((self.root / "t3-triage" / "runs" / "x" / "plan.json").exists())


class WarmRunTests(TriageCase):
    def reason(self, record, first, second=None, now=NOW, args=()):
        """Seeds one thread, plans again, and returns its reason (None when skipped)."""
        self.seed([first], [record])
        plan = self.plan(second or first, now=now, args=args)
        if "a" in carried(plan):
            self.assertNotIn("a", reads(plan))
            return None
        return reads(plan)["a"]["reason"]

    def test_unchanged_handled_and_open_items_are_carried_forward(self):
        for state in ("Handled", "Open items"):
            with self.subTest(state):
                self.assertIsNone(self.reason(l1("a", state), live("a")))
        verdict = carried(self.plan(live("a")))["a"]["verdict"]
        self.assertEqual((verdict["state"], verdict["one_liner"]), ("Open items", "Summary of a"))

    def test_waiting_thread_is_skipped_while_snoozed_or_freshly_active(self):
        waiting = l1("a", "Working or Waiting")
        self.assertIsNone(self.reason(waiting, live("a", snoozed="2026-01-11T00:00:00Z")))
        self.assertIsNone(self.reason(waiting, live("a", status="running")))
        self.assertIsNone(
            self.reason(waiting, live("a", status="running", snoozed="2026-01-11T00:00:00Z", updated="2026-01-01T00:00Z"))
        )

    def test_overdue_wakeup(self):
        row = live("a", snoozed="2026-01-10T13:00:00Z")
        waiting = l1("a", "Working or Waiting")
        self.assertEqual(self.reason(waiting, row, now="2026-01-10T13:00:00Z"), "overdue_wakeup")

    def test_stale_running_boundary(self):
        waiting = l1("a", "Working or Waiting")
        row = live("a", status="running")
        self.assertIsNone(self.reason(waiting, row, now="2026-01-10T12:59:59Z"))
        self.assertEqual(self.reason(waiting, row, now="2026-01-10T13:00:00Z"), "stale_running")
        self.assertIsNone(self.reason(waiting, row, now="2026-01-10T13:00:00Z", args=("--stale-hours", 3)))

    def test_mandatory_rechecks_without_any_change(self):
        cases = {
            "recheck_blocked": (l1("a", "Blocked"), live("a")),
            "recheck_doom_loop": (l1("a", "Open items", **LOOP), live("a")),
            "recheck_links": (l1("a", "Open items", open_pr_count=1), live("a")),
            "error_status": (l1("a", "Open items"), live("a", status="failed")),
            "recheck_waiting": (l1("a", "Working or Waiting"), live("a")),
        }
        for reason, (record, row) in cases.items():
            with self.subTest(reason):
                self.assertEqual(self.reason(record, row), reason)
        self.assertEqual(self.reason(l1("a", "Open items", open_issue_count=2), live("a")), "recheck_links")

    def test_every_watermark_field_triggers_a_read(self):
        changed = (
            live("a", items=11),
            live("a", updated="2026-01-10T11:30:00Z"),
            live("a", status="completed"),
            live("a", snoozed="2026-01-11T00:00:00Z"),
        )
        for row in changed:
            with self.subTest(row):
                self.assertEqual(self.reason(l1("a"), live("a"), row), "watermark_changed")

    def test_read_target_carries_position_and_prior_verdict(self):
        self.seed([live("a")], [l1("a", "Open items", unresolved_asks=["Rotate the key?"])])
        target = reads(self.plan(live("a", items=12)))["a"]
        self.assertEqual(target["after_position"], 9)
        self.assertEqual(target["prior"]["unresolved_asks"], ["Rotate the key?"])
        self.assertIsNone(reads(self.plan(live("a", items=4)))["a"]["after_position"], "thread was rolled back")

    def test_reopened_settle_is_counted_once_and_read_again(self):
        self.seed([live("a")], [l1("a")])
        self.cli("record", "--settled", "a", "--rule", "settle-merged")
        plan = self.plan(live("a"))
        self.assertEqual(plan["self_audit_summary"]["reopened_settles"], 1)
        self.assertEqual([(t["thread_id"], t["rule"]) for t in plan["reopened_threads"]], [("a", "settle-merged")])
        self.assertEqual(reads(plan)["a"]["reason"], "reopened_settle")

        again = self.plan(live("a"))
        self.assertEqual(again["self_audit_summary"]["reopened_settles"], 1)
        self.assertEqual(again["reopened_threads"], [])
        self.assertEqual(reads(again)["a"]["reason"], "reopened_settle", "an unread reopen stays pending")
        self.merge(again, l1("a"))
        self.assertIn("a", carried(self.plan(live("a"))))

    def test_environments_do_not_share_threads(self):
        self.seed([live("a")], [l1("a")])
        plan = self.cli("--env", "vps", "plan", "--run-id", "v", stdin=live("a"))
        self.assertEqual(reads(plan)["a"]["reason"], "new_thread")
        self.cli("merge", "--run-dir", plan["run_dir"], code=2)
        self.assertIn("environment", self.stderr)


class PreferenceBudgetTests(TriageCase):
    def status(self, text):
        self.root.mkdir(exist_ok=True)
        (self.root / "preferences.md").write_text(text, encoding="utf-8")
        return self.plan(live("a"))["preferences_status"]

    def test_missing_file(self):
        status = self.plan(live("a"))["preferences_status"]
        self.assertEqual((status["exists"], status["rule_count"], status["over_budget"]), (False, 0, False))

    def test_thresholds(self):
        cases = [(20, 90, False, False), (21, 21, True, False), (25, 91, True, False), (26, 26, True, True), (1, 101, True, True)]
        for rules, lines, warning, over in cases:
            with self.subTest(rules=rules, lines=lines):
                status = self.status("- `rule`: act\n" * rules + "text\n" * (lines - rules))
                self.assertEqual((status["rule_count"], status["line_count"]), (rules, lines))
                self.assertEqual((status["budget_warning"], status["over_budget"]), (warning, over))

    def test_only_top_level_named_rules_outside_comments_count(self):
        status = self.status(
            "## Auto-Actions\n<!--\n- `example`: act\n-->\n- `real-1`: act\n  - `nested`: detail\n"
            "- plain note\n- `Bad_Name`: act\n- `no-colon` act\n"
        )
        self.assertEqual((status["rule_count"], status["rule_names"]), (1, ["real-1"]))

    def test_goals_do_not_use_the_rule_budget(self):
        goals = "# Triage Preferences\n\n## Goals\n" + "- Ship weekly\n" * 30 + "- `named-goal`: not a rule\n"
        for rules, warning, over in [(0, False, False), (20, False, False), (21, True, False), (25, True, False), (26, True, True)]:
            with self.subTest(rules=rules):
                names = [f"rule-{n}" for n in range(rules)]
                lines = [f"- `{name}`: When idle, settle. (global; 2026-01-15)\n" for name in names]
                text = "".join(
                    [goals, "\n## Auto-Actions\n", *lines[:9], "\n## Escalation & Noise Filters\n", *lines[9:18],
                     "\n## Workflow Standards\n", *lines[18:]]
                )  # fmt: skip
                status = self.status(text)
                self.assertEqual((status["rule_count"], status["rule_names"]), (rules, names))
                self.assertEqual((status["budget_warning"], status["over_budget"]), (warning, over))


class MergeTests(TriageCase):
    def merge_one(self, record, row=None):
        digest = self.merge(self.plan(row or live("a")), record)
        return digest, self.state()["threads"].get("a")

    def test_handled_is_demoted_when_anything_is_open(self):
        cases = {
            "unresolved asks": {"unresolved_asks": ["Ship it?"]},
            "open PRs": {"open_pr_count": 1},
            "open issues": {"open_issue_count": 1},
            "doom_loop suspected": LOOP,
            "unproven doom_loop": {"doom_loop": "suspected"},
        }
        for cause, changes in cases.items():
            with self.subTest(cause):
                digest, stored = self.merge_one(l1("a", **changes))
                self.assertEqual((stored["state"], stored["l1_state"]), ("Open items", "Handled"))
                self.assertIn(cause, stored["demotion_reason"])
                self.assertEqual(digest["handled_candidates"], [])

    def test_clean_handled_is_a_candidate(self):
        digest, stored = self.merge_one(l1("a"))
        self.assertEqual([entry["thread_id"] for entry in digest["handled_candidates"]], ["a"])
        self.assertIsNone(stored["demotion_reason"])

    def test_blocked_thread_is_demoted_back_to_blocked(self):
        self.merge_one(l1("a", "Blocked"))
        _, stored = self.merge_one(l1("a", open_pr_count=1))
        self.assertEqual(stored["state"], "Blocked")

    def test_unproven_doom_loops_are_lowered_and_flagged(self):
        evidence = [
            {"goal_quote": "", "attempt_quotes": ["one", "two"]},
            {"goal_quote": "goal", "attempt_quotes": ["one"]},
            {"goal_quote": "goal", "attempt_quotes": ["same", "same "]},
        ]
        for item in evidence:
            with self.subTest(item):
                digest, stored = self.merge_one(l1("a", "Open items", doom_loop="suspected", doom_loop_evidence=item))
                self.assertEqual((stored["doom_loop"], stored["needs_deep_dive"]), ("none", True))
                self.assertIn("lowered to 'none'", digest["validation_issues"][0]["message"])

    def test_l1_cannot_confirm_a_doom_loop(self):
        digest, stored = self.merge_one(l1("a", "Open items", **LOOP | {"doom_loop": "confirmed"}))
        self.assertEqual(stored["doom_loop"], "suspected")
        self.assertIn("only L2", digest["validation_issues"][0]["message"])

    def test_confirmed_loop_survives_until_cleared(self):
        self.merge_one(l1("a", "Open items", **LOOP))
        self.cli("record", "--confirm-doom-loop", "a")
        digest, stored = self.merge_one(l1("a"), live("a", items=20))
        self.assertEqual((stored["doom_loop"], stored["state"]), ("confirmed", "Open items"))
        self.assertEqual(stored["doom_loop_evidence"]["goal_quote"], "Fix the build")
        self.assertEqual(digest["blocked_and_doom_loops"]["total"], 1)

        self.cli("record", "--clear-doom-loop", "a")
        _, stored = self.merge_one(l1("a", **LOOP), live("a", items=20))
        self.assertEqual((stored["doom_loop"], stored["state"]), ("none", "Handled"), "L2 already ruled on this content")
        _, stored = self.merge_one(l1("a", **LOOP), live("a", items=21))
        self.assertEqual(stored["doom_loop"], "suspected", "new content can raise a new suspicion")

    def test_clearing_a_loop_ends_its_deep_dive_on_this_run_and_the_next(self):
        claims = {
            "proven": LOOP,
            "proven and flagged": LOOP | {"needs_deep_dive": True},
            "unproven": {"doom_loop": "suspected"},
            "flagged only": {"needs_deep_dive": True},
        }
        for number, (name, claim) in enumerate(claims.items()):
            with self.subTest(name):
                row, record = live("a", items=20 + number), l1("a", "Open items", **claim)
                plan = self.plan(row)
                self.merge(plan, record)
                self.cli("record", "--clear-doom-loop", "a")
                entry = self.merge(plan)["open_items"][0]
                self.assertEqual((entry["doom_loop"], entry["needs_deep_dive"]), ("none", False))
                self.assertEqual(entry["doom_loop_evidence"], {"goal_quote": "", "attempt_quotes": []})

                following = self.plan(row)
                self.assertFalse(carried(following)["a"]["verdict"]["needs_deep_dive"])
                self.assertFalse(self.merge(following)["open_items"][0]["needs_deep_dive"])

    def test_clearing_keeps_a_deep_dive_that_a_blocker_needs(self):
        cases = {"blocker only": ({}, True), "loop claim": (LOOP, False), "unproven claim": ({"doom_loop": "suspected"}, False)}
        for number, (name, (claim, expected)) in enumerate(cases.items()):
            with self.subTest(name):
                self.merge_one(l1("a", "Blocked", needs_deep_dive=True, **claim), live("a", items=20 + number))
                self.cli("record", "--clear-doom-loop", "a")
                stored = self.state()["threads"]["a"]
                self.assertEqual((stored["state"], stored["needs_deep_dive"]), ("Blocked", expected))

    def test_clearing_an_unproven_claim_restores_a_carried_forward_handled_thread(self):
        self.seed([live("a")], [l1("a", doom_loop="suspected")])
        plan = self.plan(live("a"))
        self.assertEqual(carried(plan)["a"]["verdict"]["state"], "Open items")
        self.assertIn("unproven doom_loop claim", self.merge(plan)["open_items"][0]["demotion_reason"])

        self.cli("record", "--clear-doom-loop", "a")
        for digest in (self.merge(plan), self.merge(self.plan(live("a")))):
            entry = digest["handled_candidates"][0]
            self.assertEqual((entry["state"], entry["demotion_reason"], entry["needs_deep_dive"]), ("Handled", None, False))
        result = self.cli("check-settle", "--candidates", "a", stdin=live("a"))
        self.assertEqual(result["approved"], ["a"])

    def test_clearing_a_loop_keeps_the_other_causes_of_a_demotion(self):
        self.seed([live("a")], [l1("a", unresolved_asks=["Ship it?"], doom_loop="suspected")])
        self.cli("record", "--clear-doom-loop", "a")
        entry = self.merge(self.plan(live("a")))["open_items"][0]
        self.assertEqual(entry["demotion_reason"], "L1 said Handled, but: 1 unresolved asks")

    def test_confirming_after_clearing_brings_the_loop_and_its_evidence_back(self):
        self.seed([live("a")], [l1("a", **LOOP)])
        self.cli("record", "--clear-doom-loop", "a")
        self.assertEqual(self.state()["threads"]["a"]["state"], "Handled")
        self.cli("record", "--confirm-doom-loop", "a")
        stored = self.state()["threads"]["a"]
        self.assertEqual((stored["state"], stored["doom_loop"]), ("Open items", "confirmed"))
        self.assertEqual(stored["doom_loop_evidence"], LOOP["doom_loop_evidence"])

    def test_only_proven_evidence_replaces_that_of_a_confirmed_loop(self):
        self.merge_one(l1("a", "Open items", **LOOP))
        self.cli("record", "--confirm-doom-loop", "a")
        unproven = (
            {"goal_quote": "", "attempt_quotes": ["new one", "new two"]},
            {"goal_quote": "New goal", "attempt_quotes": ["new one"]},
            {"goal_quote": "", "attempt_quotes": []},
        )
        for evidence in unproven:
            with self.subTest(evidence):
                record = l1("a", "Open items", doom_loop="suspected", doom_loop_evidence=evidence)
                _, stored = self.merge_one(record)
                self.assertEqual(stored["doom_loop"], "confirmed")
                self.assertEqual(stored["doom_loop_evidence"], LOOP["doom_loop_evidence"])

        proven = {"goal_quote": "New goal", "attempt_quotes": ["new one", "new two"]}
        _, stored = self.merge_one(l1("a", "Open items", doom_loop="suspected", doom_loop_evidence=proven))
        self.assertEqual((stored["doom_loop"], stored["doom_loop_evidence"]), ("confirmed", proven))

    def test_invalid_records_leave_the_thread_visible_and_unsaved(self):
        incomplete = l1("a")
        del incomplete["unresolved_asks"]
        cases = {
            "missing fields: unresolved_asks": incomplete,
            "state must be one of": l1("a", "Done"),
            "confidence must be one of": l1("a", confidence="sure"),
            "friction_type must be one of": l1("a", friction_type="slow"),
            "open_pr_count must be an integer": l1("a", open_pr_count=True),
            "last_msg_pos must be an integer": l1("a", last_msg_pos=-2),
            "referenced_ids must be an array": l1("a", referenced_ids="b"),
            "needs_deep_dive must be a boolean": l1("a", needs_deep_dive="no"),
            "doom_loop_evidence must hold": l1("a", doom_loop_evidence=None),
            "one_liner must not be empty": l1("a", one_liner=" "),
            "state must be one of ": l1("a", ["Handled"]),
        }
        for message, record in cases.items():
            with self.subTest(message):
                digest, stored = self.merge_one(record)
                self.assertIsNone(stored)
                self.assertIn(message, digest["validation_issues"][0]["message"])
                self.assertIn(message, digest["unassessed"][0]["unassessed_reason"])
                self.assertEqual(digest["counts"]["active"], 1)

    def test_texts_and_artifacts_are_capped(self):
        record = l1("a", one_liner="x" * 200, closing_quote="y" * 400, artifacts=["1", "2", "3", "4"])
        digest, stored = self.merge_one(record)
        self.assertEqual((len(stored["one_liner"]), len(stored["closing_quote"])), (160, 300))
        self.assertEqual(stored["artifacts"], ["1", "2", "3"])
        self.assertEqual(len(digest["validation_issues"]), 3)

    def test_lone_surrogates_do_not_break_the_save(self):
        _, stored = self.merge_one(l1("a", closing_quote="cut emoji \ud83d"))
        self.assertEqual(stored["closing_quote"], "cut emoji \ufffd")

    def test_no_active_thread_disappears(self):
        self.seed([live("kept"), live("loop"), live("old")], [l1("kept"), l1("loop", "Open items", **LOOP), l1("old")])
        rows = [live("kept"), live("loop"), live("old", items=11), live("new1"), live("new2")]
        plan = self.plan(*rows)
        run_dir = Path(plan["run_dir"])
        (run_dir / "batch-02.json").write_text("[{", encoding="utf-8")
        digest = self.merge(plan, l1("new1", "Working or Waiting"), l1("stranger"))
        shown = [
            *digest["blocked_and_doom_loops"]["preview"], *digest["blocked_and_doom_loops"]["remaining"],
            *digest["handled_candidates"], *digest["open_items"], *digest["working_or_waiting_news"],
            *(entry for entry in digest["unassessed"] if not entry["kept_prior_verdict"]),
        ]  # fmt: skip
        self.assertEqual(sorted(entry["thread_id"] for entry in shown), ["kept", "loop", "new1", "new2", "old"])
        self.assertEqual(digest["counts"]["active"], 5)
        self.assertEqual(
            {e["thread_id"]: e["prior_state"] for e in digest["unassessed"]},
            {"loop": "Open items", "old": "Handled", "new2": None},
        )
        self.assertIsNotNone(digest["blocked_and_doom_loops"]["preview"][0]["unassessed_reason"])
        messages = " ".join(issue["message"] for issue in digest["validation_issues"])
        self.assertIn("invalid JSON", messages)
        self.assertIn("not in the plan", messages)
        self.assertEqual(reads(self.plan(*rows))["old"]["reason"], "watermark_changed", "failed reads are retried")

    def test_missing_inputs_fail(self):
        self.plan(live("a"))
        self.cli("merge", "--run-dir", self.root / "absent", code=2)
        self.cli("merge", "--run-dir", self.root, code=2)
        self.assertIn("plan not found", self.stderr)

    def test_run_without_any_batch_file_keeps_every_thread_visible(self):
        rows = [live("blocked"), live("loop"), live("calm"), live("old")]
        records = [l1("blocked", "Blocked"), l1("loop", "Open items", **LOOP), l1("calm"), l1("old")]
        self.seed(rows, records)
        plan = self.plan(*rows[:3], live("old", items=11), live("new"))
        self.assertEqual(len(plan["batches"]), 1)
        self.assertEqual(list(Path(plan["run_dir"]).glob("batch-*.json")), [])

        digest = self.merge(plan, args=("--out-md",))
        self.assertEqual(
            {e["thread_id"]: (e["prior_state"], e["kept_prior_verdict"]) for e in digest["unassessed"]},
            {"blocked": ("Blocked", True), "loop": ("Open items", True), "old": ("Handled", False), "new": (None, False)},
        )
        self.assertEqual(digest["counts"]["unassessed"], 4)
        urgent = {e["thread_id"]: e["unassessed_reason"] for e in digest["blocked_and_doom_loops"]["preview"]}
        self.assertEqual(urgent, dict.fromkeys(("blocked", "loop"), "no L1 record was written"))
        self.assertEqual([entry["thread_id"] for entry in digest["handled_candidates"]], ["calm"])
        self.assertEqual(digest["counts"]["active"], 5, "a kept verdict must not count twice")
        text = (Path(plan["run_dir"]) / "digest.md").read_text(encoding="utf-8")
        self.assertIn("5 active threads, 4 not assessed this run", text)
        self.assertEqual(text.count("(earlier verdict kept above)"), 2)

    def test_invalid_reread_of_a_blocked_thread_is_unassessed_but_stays_visible(self):
        self.seed([live("a")], [l1("a", "Blocked")])
        digest = self.merge(self.plan(live("a")), l1("a", "Done"))
        entry = digest["unassessed"][0]
        self.assertEqual((entry["thread_id"], entry["kept_prior_verdict"]), ("a", True))
        self.assertIn("state must be one of", entry["unassessed_reason"])
        self.assertEqual(digest["blocked_and_doom_loops"]["preview"][0]["unassessed_reason"], entry["unassessed_reason"])

    def test_unparsable_batch_is_an_issue_not_a_crash(self):
        cases = {"nested too deeply": "[" * 200_000, "invalid JSON": "[" + "9" * 5000 + "]"}
        for message, text in cases.items():
            with self.subTest(message):
                plan = self.plan(live("a"))
                (Path(plan["run_dir"]) / "batch-01.json").write_text(text, encoding="utf-8")
                digest = self.merge(plan)
                self.assertIn(message, digest["validation_issues"][0]["message"])
                self.assertEqual([entry["thread_id"] for entry in digest["unassessed"]], ["a"])

    def test_batches_apply_in_numeric_order_and_bad_names_are_reported(self):
        plan = self.plan(live("a"), live("b"))
        run_dir = Path(plan["run_dir"])
        (run_dir / "batch-11.json").write_text(json.dumps([l1("a", state="Handled")]), encoding="utf-8")
        (run_dir / "batch-99.json").write_text(json.dumps([l1("b", state="Handled")]), encoding="utf-8")
        (run_dir / "batch-100.json").write_text(
            json.dumps([l1("a", state="Blocked"), l1("b", state="Open items")]),
            encoding="utf-8",
        )
        (run_dir / "batch-extra.json").write_text(json.dumps([l1("a", state="Handled")]), encoding="utf-8")
        digest = self.merge(plan)
        self.assertEqual([entry["thread_id"] for entry in digest["blocked_and_doom_loops"]["preview"]], ["a"])
        self.assertEqual([entry["thread_id"] for entry in digest["open_items"]], ["b"])
        self.assertEqual(digest["handled_candidates"], [])
        self.assertTrue(
            any(
                issue["file"] == "batch-extra.json" and issue["severity"] == "invalid"
                for issue in digest["validation_issues"]
            )
        )
        check = self.cli("check-settle", "--candidates", "a,b", stdin=f"{live('a')}\n{live('b')}")
        self.assertEqual(check["approved"], [])

    def test_fully_carried_run_needs_no_batches(self):
        self.seed([live("a")], [l1("a")])
        self.assertEqual(self.merge(self.plan(live("a")))["counts"]["handled_candidates"], 1)

    def test_remerge_is_stable_and_drops_settled_threads(self):
        plan = self.plan(live("a"), live("b"))
        first = self.merge(plan, l1("a"), l1("b"))
        self.assertEqual(self.merge(plan), first)
        self.cli("record", "--settled", "a")
        digest = self.merge(plan)
        self.assertEqual(digest["settled_since_plan"], ["a"])
        self.assertEqual([entry["thread_id"] for entry in digest["handled_candidates"]], ["b"])

    def test_links_are_exact(self):
        rows = [live("a"), live("b"), live("c", project="p2")]
        digest = self.seed(rows, [l1("a", referenced_ids=["c", "gone", "a"]), l1("b"), l1("c")])
        self.assertEqual(digest["cross_thread_links"]["projects"], {"p1": ["a", "b"]})
        self.assertEqual(
            digest["cross_thread_links"]["references"],
            [{"from": "a", "to": "c", "target_active": True}, {"from": "a", "to": "gone", "target_active": False}],
        )

    def test_digest_order_and_markdown(self):
        self.seed([live("x")], [l1("x")])
        self.cli("record", "--settled", "x")
        rows = [live(i) for i in ("x", "h", "o", "w")] + [live(f"b{n}", status="failed") for n in range(7)]
        records = [
            l1("x"), l1("h"), l1("w", "Working or Waiting", artifacts=["/out/shot.png"]),
            l1("o", "Open items", friction_type="rule_conflict", friction_quote="hooks collide", **LOOP | {"doom_loop": "none"}),
            *(l1(f"b{n}", "Blocked", friction_type="missing_tool", friction_quote="no key") for n in range(7)),
        ]  # fmt: skip
        plan = self.plan(*rows)
        digest = self.merge(plan, *records, args=("--out-md",))
        keys = list(digest)
        sections = (
            "self_audit", "blocked_and_doom_loops", "handled_candidates", "open_items",
            "workflow_friction", "working_or_waiting_news",
        )  # fmt: skip
        self.assertEqual([key for key in keys if key in sections], list(sections))
        urgent = digest["blocked_and_doom_loops"]
        self.assertEqual((urgent["total"], len(urgent["preview"]), len(urgent["remaining"])), (7, 5, 2))

        text = (Path(plan["run_dir"]) / "digest.md").read_text(encoding="utf-8")
        headings = [line.split(" (")[0] for line in text.splitlines() if line.startswith("## ")]
        self.assertEqual(
            headings,
            ["## Self-audit", "## Blocked and doom loops", "## Handled candidates", "## Open items",
             "## Workflow friction", "## NEWS: working or waiting"],
        )  # fmt: skip
        self.assertIn("2 more not shown", text)

    def test_markdown_path_and_zero_self_audit(self):
        target = self.root.parent / "out.md"
        digest = self.merge(self.plan(live("a")), l1("a"), args=("--out-md", target))
        self.assertFalse(digest["self_audit"]["show_self_audit"])
        self.assertNotIn("Self-audit", target.read_text(encoding="utf-8"))

    def test_self_audit_shows_only_what_needs_attention_now(self):
        def audit(plan, *records):
            digest = self.merge(plan, *records, args=("--out-md",))
            shown = "## Self-audit" in (Path(plan["run_dir"]) / "digest.md").read_text(encoding="utf-8")
            summary = digest["self_audit"]
            self.assertEqual(shown, summary["show_self_audit"])
            self.assertEqual({key: summary[key] for key in plan["self_audit_summary"]}, plan["self_audit_summary"])
            return summary

        self.seed([live("a"), live("b")], [l1("a"), l1("b")])
        self.cli("record", "--settled", "a", "--settled", "b", "--rule", "settle-merged")
        reopened = audit(self.plan(live("a"), live("b")), l1("a"), l1("b"))
        self.assertEqual((reopened["run_reopened_settles"], reopened["rules_requiring_review"]), (2, []))
        self.assertTrue(reopened["show_self_audit"])
        self.assertFalse(audit(self.plan(live("a"), live("b")))["show_self_audit"], "an old reopen is not news")

        self.cli("record", "--override", "a", "--override", "b", "--rule", "settle-merged")
        review = audit(self.plan(live("a"), live("b")))
        self.assertEqual((review["run_reopened_settles"], review["rules_requiring_review"]), (0, ["settle-merged"]))
        self.assertTrue(review["show_self_audit"])

        self.cli("record", "--reset-rule", "settle-merged")
        clean = audit(self.plan(live("a"), live("b")))
        self.assertFalse(clean["show_self_audit"])
        self.assertEqual((clean["run_reopened_settles"], clean["rules_requiring_review"]), (0, []))
        self.assertEqual((clean["reopened_settles"], clean["user_overrides"]), (2, 2), "lifetime counts stay")


class FrictionTests(TriageCase):
    def digest(self, *thread_ids, **changes):
        friction = {"friction_type": "missing_tool", "friction_quote": "no browser", **changes}
        rows = [live(i) for i in thread_ids]
        plan = self.plan(*rows)
        return self.merge(plan, *(l1(i, "Open items", **friction) for i in reads(plan)))["workflow_friction"]

    def test_threshold(self):
        self.assertEqual(self.digest("a")["proposals"], [])
        proposal = self.digest("a", "b")["proposals"][0]
        self.assertEqual((proposal["key"], sorted(proposal["thread_ids"])), ("missing_tool", ["a", "b"]))

    def test_one_doom_loop_is_enough(self):
        self.assertEqual(self.digest("a", **LOOP)["proposals"][0]["doom_loop_thread_ids"], ["a"])

    def test_friction_without_quote_is_not_counted(self):
        self.assertEqual(self.digest("a", "b", friction_quote="")["counts"], {})

    def test_rejected_proposal_returns_only_with_new_threads(self):
        self.digest("a", "b")
        self.cli("record", "--reject-proposal", "missing_tool", "--threads", "a,b")
        again = self.digest("a", "b")
        self.assertEqual((again["proposals"], again["suppressed"][0]["decision"]), ([], "rejected"))
        self.assertEqual(self.digest("a", "b", "c")["proposals"][0]["new_thread_ids"], ["c"])

    def test_accepted_proposal_is_not_repeated_for_the_same_threads(self):
        self.digest("a", "b")
        self.cli("record", "--reject-proposal", "missing_tool", "--threads", "a")
        self.cli("record", "--accept-proposal", "missing_tool")
        self.assertEqual(self.state()["rejected_proposals"], {})
        self.assertEqual(self.digest("a", "b")["suppressed"][0]["decision"], "accepted")


class CheckSettleTests(TriageCase):
    def check(self, rows, candidates="a", *args, code=0):
        return self.cli("check-settle", "--candidates", candidates, *args, stdin="\n".join(rows), code=code)

    def reasons(self, rows, *args):
        result = self.check(rows, "a", *args)
        self.assertEqual(result["approved"], [] if result["rejected"] else ["a"])
        return result["rejected"][0]["reasons"] if result["rejected"] else []

    def test_unchanged_handled_thread_is_approved(self):
        self.seed([live("a")], [l1("a")])
        self.assertEqual(self.reasons([live("a")]), [])

    def test_live_changes_are_rejected(self):
        self.seed([live("a")], [l1("a")])
        self.assertEqual(self.reasons([live("a", items=11)]), ["stale_snapshot"])
        self.assertEqual(self.reasons([live("a", status="running")]), ["stale_snapshot", "active_or_error_status"])
        self.assertEqual(self.reasons([live("a", snoozed="2026-01-11T00:00:00Z")]), ["stale_snapshot", "snoozed"])
        self.assertEqual(self.reasons([live("b")]), ["already_settled_or_missing"])
        self.assertEqual(self.reasons([live("a")], "--blocked-ids", "z,a"), ["live_blocker"])

    def test_unchanged_but_unsafe_status_or_snooze_is_rejected(self):
        self.seed([live("a", status="failed")], [l1("a")])
        self.assertEqual(self.reasons([live("a", status="failed")]), ["active_or_error_status"])
        snoozed = live("a", snoozed="2026-01-11T00:00:00Z")
        self.seed([snoozed], [l1("a")])
        self.assertEqual(self.reasons([snoozed]), ["snoozed"])

    def test_expired_snooze_does_not_block_a_settle(self):
        for snoozed, expected in ((EARLIER, []), (NOW, []), ("2026-01-10T12:00:01Z", ["snoozed"])):
            with self.subTest(snoozed):
                row = live("a", snoozed=snoozed)
                self.seed([row], [l1("a")])
                self.assertEqual(self.reasons([row]), expected)

    def test_stored_verdict_is_enforced(self):
        self.seed([live("a")], [l1("a", unresolved_asks=["Rotate?"], open_pr_count=1, **LOOP)])
        self.assertEqual(self.reasons([live("a")]), ["not_handled", "doom_loop_flag", "unresolved_asks", "open_links"])

    def test_confirmed_loop_on_handled_thread_is_rejected(self):
        self.seed([live("a")], [l1("a")])
        self.cli("record", "--confirm-doom-loop", "a")
        self.assertEqual(self.reasons([live("a")]), ["not_handled", "doom_loop_flag"])

    def test_never_read_settled_and_reopened_threads_are_rejected(self):
        self.assertEqual(self.reasons([live("a")]), ["stale_snapshot"])
        self.seed([live("a")], [l1("a")])
        self.cli("record", "--settled", "a")
        self.assertEqual(self.reasons([live("a")]), ["already_settled_or_missing"])
        self.plan(live("a"))
        self.assertEqual(self.reasons([live("a")]), ["stale_snapshot"])

    def test_candidate_files_and_input_errors(self):
        self.seed([live("a"), live("b")], [l1("a"), l1("b")])
        rows = [live("a"), live("b")]
        ids = self.root / "ids.json"
        ids.write_text('["a", "b"]', encoding="utf-8")
        self.assertEqual(self.check(rows, f"@{ids}")["approved"], ["a", "b"])
        ids.write_text("a\nb\n", encoding="utf-8")
        self.assertEqual(self.check(rows, f"@{ids}")["approved"], ["a", "b"])
        ids.write_text('{"a": 1}', encoding="utf-8")
        self.check(rows, f"@{ids}", code=2)
        self.check(rows, "@/nonexistent/ids", code=2)
        self.check(rows, "", code=2)
        self.check([""], "a", code=2)


class RecordTests(TriageCase):
    def setUp(self):
        super().setUp()
        self.seed([live("a"), live("b")], [l1("a"), l1("b")])

    def test_only_one_treatment_ever(self):
        self.cli("record", "--treated", "a", "--treatment", "Stop retrying; read the log")
        self.seed([live("a", items=50)], [l1("a")])
        before = (self.root / "state.json").read_bytes()
        result = self.cli("record", "--treated", "a", "--treatment", "Again", "--settled", "b", code=3)
        self.assertEqual(result["status"], "already_treated")
        self.assertEqual(result["earlier_treatment"]["treatment"], "Stop retrying; read the log")
        self.assertIn("escalate", self.stderr)
        self.assertEqual((self.root / "state.json").read_bytes(), before, "a refused call must change nothing")
        self.assertIsNotNone(carried(self.plan(live("a", items=50)))["a"]["treated"])

    def test_rule_needs_review_at_two_misses(self):
        first = self.cli("record", "--override", "a", "--rule", "settle-merged")
        self.assertEqual((first["misses"], first["rule_review_required"]), (1, False))
        repeat = self.cli("record", "--override", "a", "--rule", "settle-merged")
        self.assertEqual((repeat["misses"], repeat["rule_review_required"]), (1, False))
        second = self.cli("record", "--override", "b", "--rule", "settle-merged")
        self.assertEqual((second["misses"], second["rule_review_required"]), (2, True))
        digest = self.merge(self.plan(live("a")))
        self.assertEqual(digest["self_audit"]["user_overrides"], 3)
        self.assertTrue(digest["self_audit"]["rules"][0]["rule_review_required"])
        self.assertEqual(digest["handled_candidates"][0]["overridden_rules"], ["settle-merged"])

    def test_reopens_need_an_override_to_count_as_misses(self):
        def counts(status):
            self.assertEqual(status["misses"], status["confirmed_misses"])
            return status["confirmed_misses"], status["unconfirmed_reopens"], status["rule_review_required"]

        self.cli("record", "--settled", "a", "--settled", "b", "--rule", "settle-merged")
        rules = self.plan(live("a"), live("b"))["self_audit_summary"]["rules"]
        self.assertEqual(counts(rules[0]), (0, 2, False), "a user may reopen a well-settled thread to continue it")

        first = self.cli("record", "--override", "a", "--rule", "settle-merged")
        self.assertEqual(counts(first), (1, 1, False), "the same mistake must not count twice")
        second = self.cli("record", "--override", "b", "--rule", "settle-merged")
        self.assertEqual(counts(second), (2, 0, True))

    def test_reset_rule_clears_its_review_and_keeps_other_rules(self):
        for rule in ("settle-merged", "group-docs", "hide-ci"):
            self.cli("record", "--override", "a", "--override", "b", "--rule", rule)
        result = self.cli("record", "--reset-rule", "settle-merged", "--reset-rule", "hide-ci")
        self.assertEqual(result, {"status": "ok", "reset_rules": ["settle-merged", "hide-ci"]})
        summary = self.plan(live("a"))["self_audit_summary"]
        self.assertEqual([rule["rule"] for rule in summary["rules"]], ["group-docs"])
        self.assertEqual(summary["rules_requiring_review"], ["group-docs"])
        self.assertEqual(summary["user_overrides"], 6, "a reset keeps the history totals")

        fresh = self.cli("record", "--override", "a", "--rule", "settle-merged")
        self.assertEqual((fresh["misses"], fresh["rule_review_required"]), (1, False), "counting restarts from zero")

    def test_reset_rule_is_idempotent(self):
        self.cli("record", "--override", "a", "--rule", "settle-merged")
        self.cli("record", "--reset-rule", "settle-merged")
        before = (self.root / "state.json").read_bytes()
        for name in ("settle-merged", "never-recorded"):
            with self.subTest(name):
                self.assertEqual(self.cli("record", "--reset-rule", name)["reset_rules"], [name])
                self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_bad_usage_is_refused(self):
        cases = {
            "nothing to record": [],
            "go together": ["--treated", "a"],
            "go together ": ["--treated", "a", "--treatment", " "],
            "needs --rule": ["--override", "a"],
            "--rule needs": ["--exclude", "a", "--rule", "r"],
            "needs --threads": ["--reject-proposal", "other"],
            "--threads needs": ["--settled", "a", "--threads", "a"],
            "--reset-rule must not be blank": ["--reset-rule", " "],
            "overridden and reset": ["--override", "a", "--rule", "r", "--reset-rule", "r"],
            "confirmed and cleared": ["--confirm-doom-loop", "a", "--clear-doom-loop", "a"],
            "unknown threads": ["--settled", "a", "--settled", "typo"],
            "invalid choice": ["--accept-proposal", "none"],
        }
        before = (self.root / "state.json").read_bytes()
        for message, args in cases.items():
            with self.subTest(message):
                self.cli("record", *args, code=2)
                self.assertIn(message.strip(), self.stderr)
        self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_parallel_records_are_all_kept(self):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda n: self.cli("record", "--exclude", f"t{n}"), range(16)))
        self.assertEqual(sorted(self.state()["excluded_threads"]), sorted(f"t{n}" for n in range(16)))


class StateFileTests(TriageCase):
    def test_corrupt_state_is_reported_and_left_alone(self):
        self.root.mkdir()
        path = self.root / "state.json"
        broken = ("{", "[]", '{"schema_version": 2, "environments": {}}', '{"schema_version": 1}',
                  '{"schema_version": 1, "environments": {"local": {"threads": {}}}}')  # fmt: skip
        commands = {
            "plan": live("a"),
            "check-settle --candidates a": live("a"),
            "record --exclude a": "",
            "prune": "",
        }
        for text in broken:
            path.write_text(text, encoding="utf-8")
            for command, stdin in commands.items():
                with self.subTest(text=text, command=command):
                    self.cli(*command.split(), stdin=stdin, code=2)
                    self.assertIn("state.json", self.stderr)
                    self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_corrupt_thread_records_are_reported_and_left_alone(self):
        self.seed([live("a"), live("b")], [l1("a"), l1("b")])
        path = self.root / "state.json"
        intact = json.loads(path.read_text(encoding="utf-8"))
        record = intact["environments"]["local"]["threads"]["a"]
        broken = {f"without {key}": {k: v for k, v in record.items() if k != key} for key in record}
        broken |= {"empty": {}, "null": None, "list": [record]}
        for name, value in broken.items():
            with self.subTest(name):
                intact["environments"]["local"]["threads"]["a"] = value
                text = json.dumps(intact)
                path.write_text(text, encoding="utf-8")
                self.cli("check-settle", "--candidates", "b", stdin=live("b"), code=2)
                self.assertIn("thread 'a'", self.stderr)
        self.cli("prune", code=2)
        self.assertEqual(path.read_text(encoding="utf-8"), text, "a command that writes must not replace it")

    def test_corrupt_l1_assessments_are_reported(self):
        self.seed([live("a")], [l1("a")])
        path = self.root / "state.json"
        intact = json.loads(path.read_text(encoding="utf-8"))
        record = intact["environments"]["local"]["threads"]["a"]
        raw = record["l1_raw"]
        broken = {f"without {key}": {k: v for k, v in raw.items() if k != key} for key in raw}
        broken |= {"null": None, "bad state": raw | {"state": "Done"}, "bad claim": raw | {"loop_claimed": 1}}
        for name, value in broken.items():
            with self.subTest(name):
                record["l1_raw"] = value
                path.write_text(json.dumps(intact), encoding="utf-8")
                self.cli("record", "--clear-doom-loop", "a", code=2)
                self.assertIn("thread 'a': l1_raw", self.stderr)

    def test_corrupt_self_audit_is_reported_and_left_alone(self):
        self.seed([live("a")], [l1("a")])
        self.cli("record", "--override", "a", "--rule", "r")
        path = self.root / "state.json"
        intact = json.loads(path.read_text(encoding="utf-8"))
        environment = intact["environments"]["local"]
        audit = environment["self_audit"]
        miss = audit["rules"]["r"]["misses"][0]
        broken: dict[str, Any] = {f"without {key}": {k: v for k, v in audit.items() if k != key} for key in audit}
        broken["empty"] = {}
        for value in (True, -1, 1.0, "1", None):
            broken |= {f"{key} {value!r}": audit | {key: value} for key in ("reopened_settles", "user_overrides")}
        for value in (None, [], ["r"]):
            broken[f"rules {value!r}"] = audit | {"rules": value}
        for value in (None, [], {}, {"misses": None}, {"misses": {}}):
            broken[f"rule {value!r}"] = audit | {"rules": {"r": value}}
        bad_misses = [None, "a", {}, miss | {"source": "guess"}, miss | {"source": []}, miss | {"thread_id": 1}, miss | {"at": None}]
        for value in bad_misses:
            broken[f"miss {value!r}"] = audit | {"rules": {"r": {"misses": [miss, value]}}}
        commands = {"plan": live("a"), "record --override a --rule r": "", "prune": ""}
        for name, value in broken.items():
            environment["self_audit"] = value
            text = json.dumps(intact)
            path.write_text(text, encoding="utf-8")
            for command in commands if name == "empty" else ["plan"]:
                with self.subTest(name, command=command):
                    self.cli(*command.split(), stdin=commands[command], code=2)
                    self.assertIn("self_audit", self.stderr)
                    self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_writes_are_private_and_leave_no_temporary_files(self):
        self.seed([live("a")], [l1("a")])
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), [".lock", "runs", "state.json"])
        self.assertEqual((self.root / "state.json").stat().st_mode & 0o077, 0)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_failed_write_keeps_the_old_state(self):
        self.seed([live("a")], [l1("a")])
        before = (self.root / "state.json").read_bytes()
        self.root.chmod(0o500)
        self.addCleanup(self.root.chmod, 0o700)
        self.cli("record", "--settled", "a", code=2)
        self.assertEqual((self.root / "state.json").read_bytes(), before)


class PruneTests(TriageCase):
    def test_old_settled_and_absent_threads_go_but_memory_stays(self):
        start = "2026-01-01T00:00:00Z"
        rows = [live(i, updated=start) for i in ("settled", "absent", "active")]
        self.seed(rows, [l1(i) for i in ("settled", "absent", "active")], now=start)
        for thread_id in ("settled", "absent", "active"):
            self.cli("record", "--treated", thread_id, "--treatment", "Redirect", now=start)
        self.cli("record", "--settled", "settled", "--override", "settled", "--rule", "r", now=start)
        self.cli("record", "--reject-proposal", "other", "--threads", "settled", now=start)
        self.plan(live("active", updated=start), now="2026-01-02T00:00:00Z")

        self.assertEqual(self.cli("prune", now="2026-01-15T00:00:00Z")["removed_threads"], [])
        result = self.cli("prune", now="2026-03-01T00:00:00Z")
        self.assertEqual(sorted(result["removed_threads"]), ["absent", "settled"])
        state = self.state()
        self.assertEqual(list(state["threads"]), ["active"])
        self.assertEqual(sorted(state["treated_threads"]), ["absent", "active", "settled"])
        self.assertEqual(state["self_audit"]["user_overrides"], 1)
        self.assertEqual(state["rejected_proposals"]["other"]["threads"], ["settled"])

    def test_a_pruned_thread_never_gets_a_second_treatment(self):
        self.seed([live("a")], [l1("a")])
        self.cli("record", "--settled", "a", "--treated", "a", "--treatment", "Redirect")
        self.assertEqual(self.cli("prune", now="2026-03-01T00:00:00Z")["removed_threads"], ["a"])
        again = ("record", "--treated", "a", "--treatment", "Again")
        self.assertEqual(self.cli(*again, code=3)["earlier_treatment"]["treatment"], "Redirect")

        plan = self.plan(live("a"))
        self.assertEqual(reads(plan)["a"]["treated"]["treatment"], "Redirect")
        self.merge(plan, l1("a"))
        self.assertEqual(self.cli(*again, code=3)["earlier_treatment"]["treatment"], "Redirect")

    def test_only_the_newest_plan_directories_are_kept(self):
        for n in range(7):
            path = Path(self.plan(live("a"))["run_dir"]) / "plan.json"
            os.utime(path, (1000 + n, 1000 + n))
        foreign = self.root / "runs" / "notes"
        foreign.mkdir()
        self.assertEqual(self.cli("prune")["removed_runs"], ["run-001", "run-002"])
        self.assertEqual(self.cli("prune", "--keep-runs", 1)["removed_runs"], ["run-003", "run-004", "run-005", "run-006"])
        self.assertEqual(sorted(path.name for path in foreign.parent.iterdir()), ["notes", "run-007"])

    def test_negative_limits_are_refused(self):
        self.cli("prune", "--keep-runs", -1, code=2)
        self.cli("prune", "--days", -1, code=2)
        self.cli("prune", "--days", 999999999, code=2)


if __name__ == "__main__":
    unittest.main()
