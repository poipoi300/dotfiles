import http.server
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
HOOKS = Path(__file__).resolve().parent.parent.parent.parent / "hooks"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(HOOKS))

import gate_runner  # noqa: E402
import model_guard  # noqa: E402
import resource_watch  # noqa: E402


class GateRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="orch-gate-test-")
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _wait_pid_dead(self, pid: int, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"Process {pid} was still alive after {timeout_s}s")

    def test_passing_gate_omits_tail_and_records_git_head(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@e", "add", "a.txt"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "init"],
            check=True,
        )
        handoff = self.root / "handoff.md"
        handoff.write_text("# Handoff\n", encoding="utf-8")
        log = self.root / "gate.log"
        code, summary = gate_runner.run_gate(
            self.root,
            "echo line1 && echo line2",
            log_path=log,
            handoff_path=handoff,
        )
        self.assertEqual(code, 0)
        self.assertEqual(summary["status"], "pass")
        self.assertEqual(len(summary["head"]), 40)
        self.assertTrue(summary["handoff_exists"])
        self.assertNotIn("tail", summary)
        self.assertIn("line2", log.read_text(encoding="utf-8"))

    def test_failing_gate_captures_bounded_tail_including_small_max_chars(self):
        log = self.root / "fail.log"
        code, summary = gate_runner.run_gate(
            self.root,
            "for i in $(seq 1 20); do echo line-$i; done; echo ERR_MARKER >&2; exit 3",
            log_path=log,
            tail_lines=5,
            max_tail_chars=80,
        )
        self.assertEqual(code, 3)
        self.assertEqual(summary["status"], "fail")
        self.assertIn("ERR_MARKER", summary["tail"])
        self.assertLessEqual(len(summary["tail"]), 80)

        # Edge cases: max_chars <= len(TRUNCATION_PREFIX) must never slice negatively or exceed max_chars.
        for limit in (16, 10, 4, 1):
            clipped = gate_runner._read_tail(log, tail_lines=10, max_chars=limit)
            self.assertLessEqual(len(clipped), limit, limit)
            self.assertTrue(clipped.endswith("ERR_MARKER"[-limit:]), (limit, clipped))

    def test_timeout_kills_sigterm_ignoring_grandchild_even_when_shell_exits_fast(self):
        pid_file = self.root / "grandchild.pid"
        log = self.root / "timeout.log"
        # Grandchild ignores SIGTERM; parent bash exits immediately on SIGTERM.
        cmd = (
            f"python3 -I -B -c \"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)\" & "
            f"echo $! > {pid_file}; trap 'exit 0' TERM; while :; do sleep 0.05; done"
        )
        code, summary = gate_runner.run_gate(
            self.root,
            cmd,
            timeout_s=0.4,
            kill_grace_s=0.3,
            log_path=log,
        )
        self.assertEqual(code, 124)
        self.assertEqual(summary["status"], "timeout")
        self.assertTrue(pid_file.is_file())
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self._wait_pid_dead(grandchild_pid)

    def test_cli_entrypoint_and_sigterm_propagation_to_child_group(self):
        # Subprocess CLI happy path.
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS / "gate_runner.py"),
             "--workdir", str(self.root), "--cmd", "echo cli-ok"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "pass")

        # Subprocess CLI cancellation via SIGTERM must also kill detached child process group.
        pid_file = self.root / "runner-child.pid"
        with subprocess.Popen(
            [sys.executable, "-I", "-B", str(SCRIPTS / "gate_runner.py"),
             "--workdir", str(self.root),
             "--cmd", f"sleep 30 & echo $! > {pid_file}; wait"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as runner:
            deadline = time.monotonic() + 5.0
            while not pid_file.is_file() or not pid_file.read_text(encoding="utf-8").strip():
                if time.monotonic() >= deadline:
                    runner.kill()
                    self.fail("Child PID file was never written")
                time.sleep(0.05)
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            runner.send_signal(signal.SIGTERM)
            runner.wait(timeout=10)
            self.assertNotEqual(runner.returncode, 0)
        self._wait_pid_dead(child_pid)

    def test_missing_workdir_returns_error(self):
        code, summary = gate_runner.run_gate(self.root / "missing", "echo hi")
        self.assertEqual(code, 2)
        self.assertEqual(summary["status"], "error")


class ResourceWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="orch-watch-test-")
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def _seed_statev2(
        self,
        rows: list[tuple[str, str, str | None, str | None, str, str, str]],
        *,
        extra_runs: list[tuple[str, int, str, str, str | None]] = (),
        archived_ids: set[str] = frozenset(),
        settled_ids: set[str] = frozenset(),
    ) -> None:
        db = self.home / ".t3/userdata/statev2.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db)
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
        for idx, (tid, title, wt, parent_id, status, updated_at, requested_at) in enumerate(rows):
            payload: dict[str, object] = {"lineage": {"relationshipToParent": "subagent", "parentThreadId": parent_id}}
            if wt is not None:
                payload["worktreePath"] = wt
            if tid in settled_ids:
                payload["settledAt"] = updated_at
            archived_at = "2026-11-26T00:00:00Z" if tid in archived_ids else None
            completed_at = updated_at if status not in ("running", "starting", "preparing", "queued") else None
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?)",
                (tid, title, updated_at, archived_at, None, json.dumps(payload)),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"run-{idx}", tid, 1, status, requested_at, completed_at, "{}"),
            )
        for ridx, (tid, ordinal, status, req_at, comp_at, *source) in enumerate(extra_runs):
            conn.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?)",
                (f"message-{ridx}", json.dumps({"creationSource": source[0] if source else "mcp"})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"extra-{ridx}", tid, ordinal, status, req_at, comp_at,
                 json.dumps({"userMessageId": f"message-{ridx}"})),
            )
        conn.commit()
        conn.close()

    def test_active_delegates_classifies_builders_reviews_research_and_ordinal_order(self):
        self._seed_statev2(
            [
                ("thread:delegated-task:w1", "Implement #10", "/tmp/w1", "parent-a", "running", "2026-11-27T00:00:00Z", "2026-11-27T00:00:00Z"),
                ("thread:delegated-task:fix-preview", "Implement #11 preview", None, "parent-a", "running", "2026-11-27T00:25:00Z", "2026-11-27T00:20:00Z"),
                ("thread:delegated-task:review-10-r1", "Review #10 R1", None, "parent-a", "running", "2026-11-27T00:28:00Z", "2026-11-27T00:28:00Z"),
                ("thread:delegated-task:research-api", "Research codec crate", None, "parent-a", "running", "2026-11-27T00:29:00Z", "2026-11-27T00:29:00Z"),
                ("thread:delegated-task:r-end", "PR #42 review", None, "parent-a", "running", "2026-11-27T00:29:00Z", "2026-11-27T00:29:00Z"),
                ("thread:delegated-task:other", "Implement #99", "/tmp/w99", "parent-b", "running", "2026-11-27T00:00:00Z", "2026-11-27T00:00:00Z"),
                ("thread:delegated-task:done", "Implement #1", "/tmp/w0", "parent-a", "completed", "2026-11-27T00:00:00Z", "2026-11-27T00:00:00Z"),
                ("thread:delegated-task:superseded", "Old superseded", "/tmp/old", "parent-a", "queued", "2026-11-21T19:11:30Z", "2026-11-21T19:11:30Z"),
                ("thread:delegated-task:archived", "Archived", "/tmp/arch", "parent-a", "running", "2026-11-27T00:00:00Z", "2026-11-27T00:00:00Z"),
            ],
            extra_runs=[
                ("thread:delegated-task:superseded", 2, "failed", "2026-11-21T19:25:09Z", "2026-11-21T19:25:11Z"),
                # Second open run at higher ordinal must deterministically supply status='queued' (not scan order).
                ("thread:delegated-task:w1", 2, "queued", "2026-11-27T00:01:00Z", None),
            ],
            archived_ids={"thread:delegated-task:archived"},
        )
        now_ts = resource_watch._parse_iso_ts("2026-11-27T00:30:00Z")
        summary = resource_watch.active_delegates(self.home, parent_thread="parent-a", stale_minutes=20.0, now_ts=now_ts)
        self.assertEqual(summary["active_builders"], 2)
        self.assertEqual(summary["active_reviews"], 3)
        self.assertEqual(summary["active_total"], 5)
        self.assertEqual(len(summary["stale_runs"]), 1)
        self.assertEqual(summary["stale_runs"][0]["thread_id"], "thread:delegated-task:w1")
        self.assertEqual(summary["stale_runs"][0]["status"], "queued")
        self.assertEqual(summary["stale_runs"][0]["age_minutes"], 29.0)

        # Regex parity check between model_guard.py and resource_watch.py so classifications stay aligned.
        self.assertEqual(model_guard.NON_BUILDER_SLUG_RE.pattern, resource_watch.NON_BUILDER_SLUG_RE.pattern)
        self.assertEqual(model_guard.NON_BUILDER_TITLE_RE.pattern, resource_watch.NON_BUILDER_TITLE_RE.pattern)

    def test_evaluate_breaches_and_webhook_validation_and_redirect_rejection(self):
        breaches = resource_watch.evaluate_breaches({
            "mem_avail_gib": 5.5,
            "root_free_gib": 4.0,
            "workspace_free_gib": 3.0,
            "shm_free_gib": 2.0,
            "shm_total_gib": 32.0,
        })
        self.assertEqual(len(breaches), 4)
        self.assertEqual(resource_watch.evaluate_breaches({
            "mem_avail_gib": 20.0,
            "root_free_gib": 20.0,
            "workspace_free_gib": 20.0,
            "shm_free_gib": 2.0,
            "shm_total_gib": 4.0,
        }), [])

        self.assertEqual(resource_watch.validate_webhook_url("https://example.invalid/hook"), "https://example.invalid/hook")
        self.assertEqual(resource_watch.validate_webhook_url("http://127.0.0.1:9000/hook"), "http://127.0.0.1:9000/hook")
        for bad in (
            "file:///etc/passwd",
            "http://example.invalid/hook",
            "ftp://example.invalid",
            "https://user:pass@example.invalid/hook",
            "https://user@",
            "https://:8443/hook",
        ):
            with self.assertRaises(ValueError, msg=bad):
                resource_watch.validate_webhook_url(bad)

        # Real local HTTP server: 200 succeeds, 302 redirect is rejected to prevent redirect SSRF.
        received: list[dict] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                    return
                received.append(json.loads(body.decode("utf-8")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        resource_watch.post_webhook(f"http://127.0.0.1:{port}/ok", {"event": "test"})
        self.assertEqual(received, [{"event": "test"}])
        with self.assertRaisesRegex(ValueError, "redirects"):
            resource_watch.post_webhook(f"http://127.0.0.1:{port}/redirect", {"event": "test"})

    def test_watch_once_on_breach_stop_file_cooldown_and_retry_on_failure(self):
        bad_res = {"mem_avail_gib": 4.0, "root_free_gib": 40.0, "workspace_free_gib": 40.0, "shm_free_gib": 20.0, "shm_total_gib": 32.0}
        with patch.object(resource_watch, "host_resources", return_value=bad_res), \
             patch("sys.stdout", new_callable=io.StringIO) as buf:
            code = resource_watch.run_watch(self.home, once_on_breach=True, max_minutes=5.0)
        self.assertEqual(code, 2)
        emitted = json.loads(buf.getvalue())
        self.assertFalse(emitted["ok"])
        self.assertIn("low_ram", emitted["breaches"][0])

        stop = self.home / "stop"
        stop.write_text("", encoding="utf-8")
        with patch.object(resource_watch, "host_resources") as hr:
            self.assertEqual(resource_watch.run_watch(self.home, stop_file=stop, once_on_breach=True), 0)
            hr.assert_not_called()

        # Webhook failure does not arm cooldown; subsequent success arms cooldown.
        clock = [0.0]

        def fake_sleep(dt: float) -> None:
            clock[0] += dt

        outcomes = [OSError("transient"), None, None]
        with patch.object(resource_watch, "host_resources", return_value=bad_res), \
             patch.object(resource_watch, "post_webhook", side_effect=outcomes) as post, \
             patch("sys.stdout", new_callable=io.StringIO), \
             patch("sys.stderr", new_callable=io.StringIO):
            code = resource_watch.run_watch(
                self.home,
                interval_s=60.0,
                max_minutes=4.5,
                cooldown_s=150.0,
                webhook_url="https://example.invalid/hook",
                sleep_fn=fake_sleep,
                monotonic_fn=lambda: clock[0],
            )
        self.assertEqual(code, 0)
        # t=0 fails -> t=60 retries & succeeds (arms cooldown) -> t=120,180 suppressed -> t=240 fires.
        self.assertEqual(post.call_count, 3)

        with self.assertRaises(ValueError):
            resource_watch.run_watch(self.home, interval_s=0.0)

    def test_cli_snapshot_and_watch_flag_validation(self):
        snap_proc = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS / "resource_watch.py"),
             "snapshot", "--home", str(self.home), "--min-mem", "0", "--min-disk", "0", "--min-shm", "0"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        self.assertEqual(snap_proc.returncode, 0, snap_proc.stderr)
        self.assertTrue(json.loads(snap_proc.stdout)["ok"])

        # Missing webhook env var, missing webhook file, conflicting flags, and invalid thresholds must fail cleanly.
        for bad_args in (
            ["watch", "--home", str(self.home), "--webhook-env", "ORCH_UNSET_TEST_VAR"],
            ["watch", "--home", str(self.home), "--webhook-file", str(self.home / "nope")],
            ["watch", "--home", str(self.home), "--webhook-env", "A", "--webhook-file", str(self.home / "b")],
            ["watch", "--home", str(self.home), "--interval", "0"],
            ["snapshot", "--home", str(self.home), "--max-review-rounds", "-1"],
            ["snapshot", "--home", str(self.home), "--max-builder-runs", "-1"],
            ["snapshot", "--home", str(self.home), "--max-diff-lines", "-1"],
            ["snapshot", "--home", str(self.home), "--lookback-hours", "-1"],
            ["snapshot", "--home", str(self.home), "--base-ref", "invalid-nonexistent-ref"],
            ["snapshot", "--home", str(self.home), "--path", str(self.home / "missing-dir"), "--base-ref", "invalid-nonexistent-ref"],
        ):
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPTS / "resource_watch.py"), *bad_args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, bad_args)

    def test_loop_anomalies_breaches_and_shared_classification_parity(self):
        ts = "2026-11-28T12:00:00Z"
        settled = {f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-old-99-review-r{i}" for i in range(1, 8)}
        # R6: Persist an explicit `role: research` launch with a non-keyword title ("Survey codec options").
        model_guard._record_declared_launch_roles({
            "tool_name": "mcp__t3-code__delegate_task",
            "parent_thread_id": "parent-a",
            "tool_input": {
                "clientRequestId": "survey-codec",
                "title": "Survey codec options",
                "role": "research",
                "task": "Compare candidate decoders.",
            },
        }, home=self.home)
        rows = [
            # R2: Active runaway loop on #42 split across custom IDs, mid-loop descriptive title ("resource guard"),
            # a renamed refresh ID, and generated UUIDs — all must collapse into ONE `#42` loop.
            ("thread:delegated-task:cmd%3Adelegate-task%3Apr42-review-r1", "Review #42 R1: check", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Apr42-review-r2", "Review #42 resource guard R2", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Apr42-refresh-review", "Review #42 R3: refresh", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555551", "Review #42 resource guard R4", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555552", "Review #42 R5: uuid", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3A11111111-2222-3333-4444-555555555553", "Review #42 R6: uuid", None, "parent-a", "completed", ts, ts),
            # R4: Completed R5 on #89 followed by a failed retry run (ordinal 2) must still retain all 5 rounds!
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Apr89-review-r{i}",
               f"Review #89 R{i}", None, "parent-a", "completed", ts, ts)
              for i in range(1, 6)],
            # Explicit distinct waves on #77 must stay separate (3 rounds each -> below warn threshold 4).
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-77-wa-review-r{i}",
               f"Review #77 Wave A R{i}", None, "parent-a", "completed", ts, ts)
              for i in range(1, 4)],
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-77-wb-review-r{i}",
               f"Review #77 Wave B R{i}", None, "parent-a", "completed", ts, ts)
              for i in range(1, 4)],
            # Historical settled R7 loop on #99: visible in anomalies, NOT an active breach.
            *[(f"thread:delegated-task:cmd%3Adelegate-task%3Aorch-old-99-review-r{i}",
               f"Review #99 R{i}: old", None, "parent-a", "completed", ts, ts)
              for i in range(1, 8)],
            # Active bloated builder (6 runs) vs healthy 2-run builder vs 6-run named research
            # vs 6-run declared-role research ("Survey codec options", R6) vs fix-adversary builder.
            ("thread:delegated-task:cmd%3Adelegate-task%3Aworker-42", "Implement #42", "/tmp/w42", "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aworker-ok", "Implement #10", "/tmp/w10", "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aresearch-codec", "Research codec options", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec", "Survey codec options", None, "parent-a", "completed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Afix-42-adversary-findings", "Fix #42 adversary findings", "/tmp/w42f", "parent-a", "completed", ts, ts),
        ]
        extra = [
            *[("thread:delegated-task:cmd%3Adelegate-task%3Aworker-42", i, "completed", ts, ts) for i in range(2, 7)],
            *[("thread:delegated-task:cmd%3Adelegate-task%3Aresearch-codec", i, "completed", ts, ts) for i in range(2, 7)],
            *[("thread:delegated-task:cmd%3Adelegate-task%3Asurvey-codec", i, "completed", ts, ts) for i in range(2, 7)],
            ("thread:delegated-task:cmd%3Adelegate-task%3Apr89-review-r5", 2, "failed", ts, ts),
            ("thread:delegated-task:cmd%3Adelegate-task%3Aworker-ok", 2, "completed", ts, ts),
            # Background-command wake-ups are not follow-ups.
            *[("thread:delegated-task:cmd%3Adelegate-task%3Aworker-ok", i, "completed", ts, ts, source)
              for i, source in enumerate(["provider", "server"] * 5, start=3)],
        ]
        self._seed_statev2(rows, extra_runs=extra, settled_ids=settled)
        now_ts = resource_watch._parse_iso_ts("2026-11-28T12:30:00Z")
        anomalies = resource_watch.loop_anomalies(self.home, parent_thread="parent-a", now_ts=now_ts)
        loop_keys = {(item["loop_key"], item["rounds"], item["active"]) for item in anomalies["review_loops"]}
        self.assertEqual(loop_keys, {("#42", 6, True), ("#89", 5, True), ("#99", 7, False)})
        self.assertEqual(len(anomalies["bloated_builders"]), 1)
        self.assertEqual(anomalies["bloated_builders"][0]["slug"], "worker-42")
        self.assertEqual(anomalies["bloated_builders"][0]["completed_runs"], 6)

        healthy = {"mem_avail_gib": 32.0, "root_free_gib": 50.0, "workspace_free_gib": 50.0, "shm_free_gib": 20.0, "shm_total_gib": 32.0}
        breaches = resource_watch.evaluate_breaches(healthy, anomalies=anomalies)
        self.assertEqual(breaches, [
            "review_loop:#42:review:6r>5r",
            "bloated_builder:worker-42:6runs>=6",
        ])

        # Guard and watcher share identical loop key & role classification helpers from model_guard.
        self.assertEqual(
            resource_watch._review_loop_key("pr42-refresh-review", "Review #42 resource guard"),
            model_guard.canonical_loop_key("pr42-review-r1", "Review #42 R1"),
        )
        self.assertEqual(
            model_guard.canonical_loop_key("", "Review #42 (Wave A)"),
            model_guard.canonical_loop_key("", "Review #42 Wave A"),
        )
        self.assertEqual(model_guard.classify_thread_role("fix-42-adversary-findings", "Fix #42 adversary findings"), "builder")
        self.assertEqual(model_guard.classify_thread_role("research-codec", "Research codec options"), "research")

        # R11: A shared-slug review with an unnumbered title must NOT merge conflicting explicit targets (#42 vs #43),
        # and guard + watchdog must report exact round-count parity on the same fixture.
        with tempfile.TemporaryDirectory(prefix="orch-r11-") as r11_td:
            r11_home = Path(r11_td)
            old_home = self.home
            self.home = r11_home
            try:
                self._seed_statev2([
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ashared-review-r1", "Review #42 R1", None, "p-r11", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ashared-review-r2", "Review #42 R2", None, "p-r11", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ashared-review-r3", "Review #42 R3", None, "p-r11", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ashared-review-r4", "Review #43 R1", None, "p-r11", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ashared-review-r5", "Review #43 R2", None, "p-r11", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Ashared-review-bridge", "Code Review", None, "p-r11", "completed", ts, ts),
                ])
            finally:
                self.home = old_home
            r11_anom = resource_watch.loop_anomalies(
                r11_home, parent_thread="p-r11", warn_review_rounds=1, now_ts=now_ts,
            )
            by_key = {item["loop_key"]: item["rounds"] for item in r11_anom["review_loops"]}
            self.assertEqual(by_key, {"#42": 4, "#43": 3})
            self.assertEqual(resource_watch.evaluate_breaches(healthy, anomalies=r11_anom), [])
            # Exact parity with model_guard._review_rounds_in_statev2.
            g42_n, g42_u = model_guard._review_rounds_in_statev2(
                r11_home, parent_thread="p-r11", title_key="#42", slug_key="shared", lane="review", now_ts=now_ts,
            )
            g43_n, g43_u = model_guard._review_rounds_in_statev2(
                r11_home, parent_thread="p-r11", title_key="#43", slug_key="shared", lane="review", now_ts=now_ts,
            )
            self.assertEqual(model_guard.effective_review_rounds(g42_n, g42_u), by_key["#42"])
            self.assertEqual(model_guard.effective_review_rounds(g43_n, g43_u), by_key["#43"])

        # R11 (free-text non-transitive parity): Five free-text rounds chained via alternating slugs/titles
        # or a titleless shared-slug bridge must NOT join transitively; guard and watchdog must match exactly.
        with tempfile.TemporaryDirectory(prefix="orch-r11-ft-") as ft_td:
            ft_home = Path(ft_td)
            old_home = self.home
            self.home = ft_home
            try:
                self._seed_statev2([
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aslug1-review-a", "Review alpha", None, "p-ft", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aslug2-review-a", "Review alpha", None, "p-ft", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aslug2-review-b", "Review beta", None, "p-ft", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aslug3-review-b", "Review beta", None, "p-ft", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aslug3-review-c", "Review gamma", None, "p-ft", "completed", ts, ts),
                    # Titleless shared-slug bridge between free-text loops auth and billing must not merge them.
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asharedft-review-a1", "Review auth", None, "p-ft2", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asharedft-review-a2", "Review auth", None, "p-ft2", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asharedft-review-b1", "Review billing", None, "p-ft2", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asharedft-review-b2", "Review billing", None, "p-ft2", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Asharedft-review-bridge", "Code Review", None, "p-ft2", "completed", ts, ts),
                ])
            finally:
                self.home = old_home
            ft_anom = resource_watch.loop_anomalies(
                ft_home, parent_thread="p-ft", warn_review_rounds=1, now_ts=now_ts,
            )
            ft_by_key = {item["loop_key"]: item["rounds"] for item in ft_anom["review_loops"]}
            self.assertEqual(ft_by_key, {"alpha": 2, "beta": 2, "gamma": 1})
            for tkey, skey in (("alpha", "slug1"), ("beta", "slug2"), ("gamma", "slug3")):
                gn, gu = model_guard._review_rounds_in_statev2(
                    ft_home, parent_thread="p-ft", title_key=tkey, slug_key=skey, lane="review", now_ts=now_ts,
                )
                self.assertEqual(model_guard.effective_review_rounds(gn, gu), ft_by_key[tkey], tkey)

            ft2_anom = resource_watch.loop_anomalies(
                ft_home, parent_thread="p-ft2", warn_review_rounds=1, now_ts=now_ts,
            )
            ft2_by_key = {item["loop_key"]: item["rounds"] for item in ft2_anom["review_loops"]}
            self.assertEqual(ft2_by_key, {"auth": 3, "billing": 3})
            for tkey in ("auth", "billing"):
                gn, gu = model_guard._review_rounds_in_statev2(
                    ft_home, parent_thread="p-ft2", title_key=tkey, slug_key="sharedft", lane="review", now_ts=now_ts,
                )
                self.assertEqual(model_guard.effective_review_rounds(gn, gu), ft2_by_key[tkey], tkey)

            # R11 (slug-independent parity on titled loops): Two `Review auth` threads under different slugs
            # plus four title-less threads matching one slug must count 6 in BOTH watchdog AND guard regardless of slug!
            with tempfile.TemporaryDirectory(prefix="orch-r11-slugs-") as s_td:
                s_home = Path(s_td)
                old_home2 = self.home
                self.home = s_home
                try:
                    self._seed_statev2([
                        ("thread:delegated-task:cmd%3Adelegate-task%3Aalpha-review-1", "Review auth", None, "p-sl", "completed", ts, ts),
                        ("thread:delegated-task:cmd%3Adelegate-task%3Abeta-review-1", "Review auth", None, "p-sl", "completed", ts, ts),
                        *[(f"thread:delegated-task:cmd%3Adelegate-task%3Abeta-review-{i}", "Code Review", None, "p-sl", "completed", ts, ts)
                          for i in range(2, 6)],
                    ])
                finally:
                    self.home = old_home2
                s_anom = resource_watch.loop_anomalies(
                    s_home, parent_thread="p-sl", warn_review_rounds=1, now_ts=now_ts,
                )
                s_by_key = {item["loop_key"]: item["rounds"] for item in s_anom["review_loops"]}
                self.assertEqual(s_by_key, {"auth": 6})
                for probe_slug in ("alpha", "beta", None):
                    gn, gu = model_guard._review_rounds_in_statev2(
                        s_home, parent_thread="p-sl", title_key="auth", slug_key=probe_slug, lane="review", now_ts=now_ts,
                    )
                    self.assertEqual(model_guard.effective_review_rounds(gn, gu), 6, probe_slug)

        # Parallel council seats with round identity in clientRequestId only (blank-chat titles/prompts):
        # 3 seats in R1 + 2 seats in R2 = 2 rounds across both watcher and guard (and distinct adversary lane = 1).
        with tempfile.TemporaryDirectory(prefix="orch-council-32-") as c_td:
            c_home = Path(c_td)
            old_home3 = self.home
            self.home = c_home
            try:
                self._seed_statev2([
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aissue-42-council-r1-correctness", "Council #42 (correctness)", None, "p-c32", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aissue-42-council-r1-security", "Council #42 (security)", None, "p-c32", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aissue-42-council-r1-testing", "Council #42 (testing)", None, "p-c32", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aissue-42-council-r2-correctness", "Council #42 (correctness)", None, "p-c32", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aissue-42-council-r2-testing", "Council #42 (testing)", None, "p-c32", "completed", ts, ts),
                    ("thread:delegated-task:cmd%3Adelegate-task%3Aissue-42-adversary-r1-data-structures", "Adversary #42 (data-structures)", None, "p-c32", "completed", ts, ts),
                ])
            finally:
                self.home = old_home3
            c_anom = resource_watch.loop_anomalies(
                c_home, parent_thread="p-c32", warn_review_rounds=1, now_ts=now_ts,
            )
            c_by_lane = {(item["loop_key"], item["lane"]): (item["rounds"], item["completed_or_open_threads"]) for item in c_anom["review_loops"]}
            self.assertEqual(c_by_lane, {("#42", "review"): (2, 5), ("#42", "adversary"): (1, 1)})
            self.assertEqual(resource_watch.evaluate_breaches(healthy, anomalies=c_anom), [])
            g_rev = model_guard.query_review_rounds(c_home, title_key="#42", slug_key="#42", lane="review", parent_thread="p-c32", now_ts=now_ts)
            g_adv = model_guard.query_review_rounds(c_home, title_key="#42", slug_key="#42", lane="adversary", parent_thread="p-c32", now_ts=now_ts)
            self.assertEqual(model_guard.effective_review_rounds(*g_rev), 2)
            self.assertEqual(model_guard.effective_review_rounds(*g_adv), 1)

    def test_worktree_diff_anomalies_handles_trunk_staged_explicit_base_active_priority_and_rotation(self):
        git_id = ["-c", "user.name=t", "-c", "user.email=t@e"]

        # R7: Local repo with non-standard default branch `trunk`, no remote.
        # An invalid explicit base must fail even when only the primary worktree exists.
        repo = self.home / "repo-trunk"
        wt = self.home / "wt-staged"
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(repo)], check=True)
        (repo / "base.txt").write_text("seed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), *git_id, "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), *git_id, "commit", "-qm", "init"], check=True)
        with self.assertRaises(ValueError):
            resource_watch.worktree_diff_anomalies(repo, max_diff_lines=10, base_ref="nonexistent-ref")
        self.assertEqual(resource_watch.worktree_diff_anomalies(repo, max_diff_lines=10, base_ref="trunk"), [])

        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat/staged", str(wt)], check=True)
        (wt / "staged.txt").write_text("line\n" * 25, encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "staged.txt"], check=True)

        flagged = resource_watch.worktree_diff_anomalies(repo, max_diff_lines=10)
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["branch"], "feat/staged")
        self.assertEqual(flagged[0]["changed_lines"], 25)
        self.assertEqual(resource_watch.worktree_diff_anomalies(repo, max_diff_lines=10, base_ref="trunk")[0]["changed_lines"], 25)
        with self.assertRaises(ValueError):
            resource_watch.worktree_diff_anomalies(repo, max_diff_lines=10, base_ref="nonexistent-ref")
        self.assertEqual(resource_watch.worktree_diff_anomalies(repo, max_diff_lines=100), [])
        self.assertEqual(resource_watch.worktree_diff_anomalies(repo, max_diff_lines=0), [])

        # R8: 21 secondary worktrees where ONLY the 21st (explicitly backdated!) exceeds the limit.
        wts: list[Path] = [wt]
        for idx in range(2, 22):
            p = self.home / f"wt-{idx:02d}"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", f"feat/wt-{idx:02d}", str(p)], check=True)
            wts.append(p)
        wt21 = wts[-1]
        # Clean the first staged wt so ONLY the 21st worktree is over the limit.
        subprocess.run(["git", "-C", str(wt), "reset", "-q", "--hard", "HEAD"], check=True)
        (wt21 / "overflow.txt").write_text("x\n" * 25, encoding="utf-8")
        subprocess.run(["git", "-C", str(wt21), *git_id, "add", "overflow.txt"], check=True)
        subprocess.run(["git", "-C", str(wt21), *git_id, "commit", "-qm", "big"], check=True)
        # Backdate wt21 so it sits last by mtime, proving both active prioritization and bounded rotation reach it.
        old_ns = 1_000_000_000_000_000_000
        os.utime(wt21, ns=(old_ns, old_ns))
        gitdir = Path((wt21 / ".git").read_text(encoding="utf-8").split(":", 1)[1].strip())
        for fname in ("HEAD", "index"):
            if (gitdir / fname).exists():
                os.utime(gitdir / fname, ns=(old_ns, old_ns))

        # Active worktree prioritization catches wt21 on the very first bounded scan.
        pri = resource_watch.worktree_diff_anomalies(
            repo, max_diff_lines=10, active_worktrees={wt21}, max_worktrees=5, scan_offset=0,
        )
        self.assertEqual([item["branch"] for item in pri], ["feat/wt-21"])

        # R8: Even when 20 active delegates fill the 20-worktree scan budget, reserved rotation capacity
        # still inspects the inactive 21st worktree instead of starving it forever.
        ts = "2026-11-28T12:00:00Z"
        self._seed_statev2([
            (f"thread:delegated-task:cmd%3Adelegate-task%3Aw-{idx}", f"Implement #{idx}", str(p), "parent-w", "running", ts, ts)
            for idx, p in enumerate(wts[:20], start=1)
        ])
        healthy = {"mem_avail_gib": 32.0, "root_free_gib": 50.0, "workspace_free_gib": 50.0, "shm_free_gib": 20.0, "shm_total_gib": 32.0}
        clock = [0.0]

        def advance(dt: float) -> None:
            clock[0] += dt

        with patch.object(resource_watch, "host_resources", return_value=healthy), \
             patch("sys.stdout", new_callable=io.StringIO) as buf:
            code = resource_watch.run_watch(
                self.home,
                workspace_path=repo,
                max_diff_lines=10,
                max_worktrees=20,
                interval_s=60.0,
                max_minutes=10.0,
                once_on_breach=True,
                sleep_fn=advance,
                monotonic_fn=lambda: clock[0],
            )
        self.assertEqual(code, 2)
        emitted = json.loads(buf.getvalue())
        self.assertIn("large_worktree_diff:feat/wt-21:25>10", emitted["breaches"])


if __name__ == "__main__":
    unittest.main()
