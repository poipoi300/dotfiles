"""Unit tests for the ~/.agents Skydive launcher and persistent-memory contract."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


AGENTS = Path(os.path.abspath(__file__)).parents[1]


def load_skydive_memory():
    spec = importlib.util.spec_from_file_location("skydive_memory", AGENTS / "skydive_memory.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sm = load_skydive_memory()


def write_sample_store(root: Path, account: str = "a1b2c3d4e5f60718") -> Path:
    account_dir = root / account
    account_dir.mkdir(parents=True, exist_ok=True)
    state_path = account_dir / "state.json"
    state = {
        "schema_version": 1,
        "format": "skydive-v1-state",
        "updated_at": 1700000000.0,
        "history_session_number": 3,
        "retention_days": 30,
        "applied_updates": [{"update_id": "upd-7", "revision": 7}],
        "snapshot": {
            "version": 1,
            "revision": 7,
            "last_update_id": "upd-7",
            "next_task_id": 3,
            "tasks": [
                {
                    "id": 1,
                    "title": "Done task",
                    "request": "Remember favorite fruit is yuzu",
                    "source": "typed",
                    "state": "done",
                    "hidden": True,
                    "created": 100.0,
                    "nested": {"ciphertext": "AQAAnestedLeak"},
                    "secret_blob": "AQAAunexpectedLeak",
                },
                {
                    "id": 2,
                    "title": "Open task",
                    "request": "Keep watching build",
                    "source": "typed",
                    "state": "queued",
                    "hidden": False,
                    "created": 200.0,
                },
            ],
            "files": [
                {
                    "id": "file-perm",
                    "revision": 2,
                    "ciphertext": "AQAAsecretOpaquePermanentBlob",
                    "referenced_task_ids": [],
                },
                {
                    "id": "file-task-2",
                    "owner_task_id": 2,
                    "revision": 3,
                    "ciphertext": "AQAAsecretOpaqueTaskBlob",
                    "referenced_task_ids": [1, 2],
                    "referenced_item_ids": ["session1/window0/item000001"],
                },
                {
                    "id": "file-task-1",
                    "owner_task_id": 1,
                    "revision": 1,
                    "ciphertext": "AQAAsecretOpaqueDoneTaskBlob",
                    "referenced_task_ids": [1],
                },
            ],
            "items": [
                {
                    "id": "session1/window0/item000001",
                    "kind": "user_text",
                    "task_ids": [1],
                    "created": 100.0,
                    "expires_at": 9000.0,
                    "revision": 1,
                    "text": "Remember favorite fruit is yuzu",
                },
                {
                    "id": "session1/window0/item000002",
                    "kind": "reasoning",
                    "task_ids": [1],
                    "created": 101.0,
                    "expires_at": 9000.0,
                    "revision": 1,
                    "ciphertext": "AQAAsecretOpaqueReasoningBlob",
                },
            ],
        },
    }
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state_path


class SkydiveMemoryTests(unittest.TestCase):
    def test_memory_root_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            agents = base / ".agents"
            self.assertEqual(sm.memory_root(agents, {}), agents / "memory" / "skydive")
            self.assertEqual(
                sm.memory_root(agents, {"FREEFALL_MEMORY_DIR": "   "}),
                agents / "memory" / "skydive",
            )
            self.assertEqual(
                sm.memory_root(agents, {"AGENTS_MEMORY_DIR": str(base / "shared")}),
                base / "shared" / "skydive",
            )
            self.assertEqual(
                sm.memory_root(
                    agents,
                    {
                        "AGENTS_MEMORY_DIR": str(base / "shared"),
                        "FREEFALL_MEMORY_DIR": str(base / "override"),
                    },
                ),
                base / "override",
            )

    def test_find_executable_precedence_and_wrapper_loop_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            agents = base / ".agents"
            (agents / "bin").mkdir(parents=True)
            wrapper = agents / "bin" / "agent-skydive"
            wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
            wrapper.chmod(0o755)

            path_dir = base / "path"
            path_dir.mkdir()
            path_bin = path_dir / "freefall"
            path_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            path_bin.chmod(0o755)

            machine_bin = base / "machine-freefall"
            machine_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            machine_bin.chmod(0o755)

            env_bin = base / "env-freefall"
            env_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            env_bin.chmod(0o755)

            self.assertEqual(sm.find_executable(agents, {"PATH": str(path_dir)}), path_bin)

            (agents / "machine.json").write_text(
                json.dumps({"providers": {"skydive": str(machine_bin)}}),
                encoding="utf-8",
            )
            self.assertEqual(sm.find_executable(agents, {"PATH": str(path_dir)}), machine_bin)

            self.assertEqual(
                sm.find_executable(agents, {"PATH": str(path_dir), "FREEFALL_BIN": str(env_bin)}),
                env_bin,
            )

            with self.assertRaises(sm.SkydiveMemoryError):
                sm.find_executable(agents, {"FREEFALL_BIN": str(wrapper)})

    def test_status_and_export_redact_all_ciphertexts_and_preserve_plaintext_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skydive"
            write_sample_store(root)

            summary = sm.summarize_store(root)
            self.assertEqual(len(summary["accounts"]), 1)
            acct = summary["accounts"][0]
            self.assertEqual(acct["revision"], 7)
            self.assertEqual(acct["history_session_number"], 3)
            self.assertEqual(acct["permanent_files"], 1)
            self.assertEqual(acct["task_files"], 2)
            self.assertEqual(acct["tasks"], 2)
            self.assertEqual(acct["active_tasks"], 1)
            self.assertEqual(acct["plaintext_items"], 1)
            self.assertEqual(acct["sealed_items"], 1)
            self.assertFalse(acct["locked"])

            exported = sm.export_store(root)
            dumped = json.dumps(exported)
            self.assertNotIn("AQAA", dumped)
            self.assertNotIn("nested", dumped)
            self.assertNotIn("secret_blob", dumped)
            self.assertEqual(exported["opaque_files_sealed_by"], "openai-skydive")
            exp_acct = exported["accounts"][0]
            self.assertEqual(len(exp_acct["user_items"]), 1)
            self.assertEqual(exp_acct["user_items"][0]["text"], "Remember favorite fruit is yuzu")
            scopes = {f["id"]: f["scope"] for f in exp_acct["files"]}
            self.assertEqual(scopes, {"file-perm": "permanent", "file-task-2": "task", "file-task-1": "task"})

            # Allowlisted plaintext fields starting with AQAA must be preserved verbatim while
            # files[].ciphertext and non-user_text items remain excluded by kind/field.
            plain_aqaa = json.loads((root / "a1b2c3d4e5f60718" / "state.json").read_text(encoding="utf-8"))
            plain_aqaa["snapshot"]["tasks"][0]["title"] = "AQAA user literal title"
            plain_aqaa["snapshot"]["items"][0]["text"] = "AQAA user literal utterance"
            (root / "a1b2c3d4e5f60718" / "state.json").write_text(json.dumps(plain_aqaa), encoding="utf-8")
            exported2 = sm.export_store(root)
            self.assertEqual(exported2["accounts"][0]["tasks"][0]["title"], "AQAA user literal title")
            self.assertEqual(exported2["accounts"][0]["user_items"][0]["text"], "AQAA user literal utterance")
            self.assertNotIn("AQAAsecretOpaque", json.dumps(exported2))

    def test_symlinks_and_corrupt_stores_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "skydive"
            root.mkdir()
            outside = base / "outside"
            outside_state = write_sample_store(outside, "victim")
            before = outside_state.read_text(encoding="utf-8")

            # Symlinked memory root must be rejected directly, with or without a trailing slash.
            linked_root = base / "linked-root"
            os.symlink(outside, linked_root)
            for candidate in (linked_root, Path(f"{linked_root}/")):
                with self.assertRaises(sm.SkydiveMemoryError):
                    sm.summarize_store(candidate)
                with self.assertRaises(sm.SkydiveMemoryError):
                    sm.reset_store(candidate)

            # Non-account sibling directory under a shared root must be ignored even by reset --all.
            unrelated = root / "other-tool"
            unrelated.mkdir()
            unrelated_state = unrelated / "state.json"
            unrelated_state.write_text('{"unrelated": true}\n', encoding="utf-8")
            self.assertEqual(sm.summarize_store(root)["accounts"], [])
            self.assertEqual(sm.reset_store(root, wipe_all=True), [])
            self.assertTrue(unrelated_state.exists())

            # Symlinked account directory must be skipped by discovery and rejected by --account.
            os.symlink(outside / "victim", root / "0011223344556677")
            self.assertEqual(sm.summarize_store(root)["accounts"], [])
            self.assertEqual(sm.reset_store(root), [])
            self.assertEqual(outside_state.read_text(encoding="utf-8"), before)
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.summarize_store(root, account="0011223344556677")
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.reset_store(root, account="0011223344556677")

            # Symlinked state.json and state.lock inside a real account dir must be rejected by status, export, and reset.
            acct_key = "1122334455667788"
            acct_dir = root / acct_key
            acct_dir.mkdir()
            os.symlink(outside_state, acct_dir / "state.json")
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.summarize_store(root)
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.export_store(root)
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.reset_store(root, wipe_all=True)
            self.assertTrue(outside_state.exists())
            (acct_dir / "state.json").unlink()

            write_sample_store(root, acct_key)
            outside_lock = outside / "outside.lock"
            outside_lock.write_text("", encoding="utf-8")
            os.symlink(outside_lock, acct_dir / "state.lock")
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.summarize_store(root)
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.export_store(root)
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.reset_store(root)
            (acct_dir / "state.lock").unlink()

            # Export must NOT acquire the writer lock (must succeed cleanly while lock is held).
            lock_fd = os.open(acct_dir / "state.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                exported = sm.export_store(root, account=acct_key)
                self.assertEqual(len(exported["accounts"]), 1)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

            # Unrelated format, invalid last_update_id, huge integer overflow, incomplete task entry,
            # and non-list fields must all fail cleanly with SkydiveMemoryError.
            bad_payloads = [
                {
                    "schema_version": 1,
                    "format": "other-app-state",
                    "updated_at": 1.0,
                    "history_session_number": 1,
                    "retention_days": 30,
                    "snapshot": {"version": 1, "revision": 0, "next_task_id": 1, "tasks": [], "files": [], "items": []},
                },
                {
                    "schema_version": 1,
                    "format": "skydive-v1-state",
                    "updated_at": 10**400,
                    "history_session_number": 1,
                    "retention_days": 30,
                    "snapshot": {"version": 1, "revision": 0, "next_task_id": 1, "tasks": [], "files": [], "items": []},
                },
                {
                    "schema_version": 1,
                    "format": "skydive-v1-state",
                    "updated_at": 1.0,
                    "history_session_number": 1,
                    "retention_days": 30,
                    "snapshot": {
                        "version": 1,
                        "revision": 1,
                        "last_update_id": ["not-a-string"],
                        "next_task_id": 1,
                        "tasks": [],
                        "files": [],
                        "items": [],
                    },
                },
                {
                    "schema_version": 1,
                    "format": "skydive-v1-state",
                    "updated_at": 1.0,
                    "history_session_number": 1,
                    "retention_days": 30,
                    "snapshot": {
                        "version": 1,
                        "revision": 1,
                        "next_task_id": 1,
                        "tasks": [{}],
                        "files": [],
                        "items": [],
                    },
                },
                {"schema_version": 1, "snapshot": {"tasks": "not-a-list"}},
            ]
            for payload in bad_payloads:
                (acct_dir / "state.json").write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(sm.SkydiveMemoryError):
                    sm.summarize_store(root)
                with self.assertRaises(sm.SkydiveMemoryError):
                    sm.reset_store(root)
                with self.assertRaises(sm.SkydiveMemoryError):
                    sm.reset_store(root, wipe_all=True)

            # Bulk reset must be all-or-nothing: a corrupt second store must leave the first intact.
            good_acct = "0123456789abcdef"
            good_state = write_sample_store(root, good_acct)
            good_before = good_state.read_text(encoding="utf-8")
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.reset_store(root, wipe_all=True)
            self.assertTrue(good_state.exists())
            self.assertEqual(good_state.read_text(encoding="utf-8"), good_before)

            # Explicit --account --all --yes can recover by deleting the corrupt store and leftover temp files.
            leftover_tmp = acct_dir / ".state.9999.deadbeef.tmp"
            leftover_tmp.write_text('{"private":"temp"}\n', encoding="utf-8")
            self.assertEqual(sm.reset_store(root, account=acct_key, wipe_all=True), [acct_key])
            self.assertFalse((acct_dir / "state.json").exists())
            self.assertFalse(leftover_tmp.exists())

            # reset --all cleans leftover temp snapshots even when state.json is already absent.
            orphan_tmp = acct_dir / ".state.1234.cafebabe.tmp"
            orphan_tmp.write_text('{"private":"orphan"}\n', encoding="utf-8")
            self.assertEqual(sm.reset_store(root, wipe_all=True), [good_acct, acct_key])
            self.assertFalse(orphan_tmp.exists())

            # Partial reset pre-serializes UTF-8 before writing so a surrogate error leaves earlier stores intact.
            first_acct = "0000000000000001"
            second_acct = "0000000000000002"
            first_state = write_sample_store(root, first_acct)
            first_before = first_state.read_text(encoding="utf-8")
            second_state = write_sample_store(root, second_acct)
            raw_second = second_state.read_text(encoding="utf-8").replace(
                '"Keep watching build"', '"\\ud800"'
            )
            second_state.write_text(raw_second, encoding="utf-8")
            with self.assertRaises(sm.SkydiveMemoryError):
                sm.reset_store(root)
            self.assertEqual(first_state.read_text(encoding="utf-8"), first_before)

    def test_reset_respects_active_lock_and_preserves_unfinished_tasks_unless_wipe_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skydive"
            state_path = write_sample_store(root)
            lock_path = state_path.parent / "state.lock"

            # Hold the lock like a running Freefall session; reset must refuse cleanly.
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(sm.summarize_store(root)["accounts"][0]["locked"])
                with self.assertRaises(sm.SkydiveMemoryError):
                    sm.reset_store(root)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            # Default reset clears permanent files, done tasks, and history items, keeping queued task 2.
            touched = sm.reset_store(root)
            self.assertEqual(touched, ["a1b2c3d4e5f60718"])
            after = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(after["history_session_number"], 3)
            self.assertEqual(after["snapshot"]["version"], 1)
            self.assertEqual(after["snapshot"]["revision"], 7)
            self.assertNotIn("last_update_id", after["snapshot"])
            self.assertNotIn("applied_updates", after)
            self.assertEqual([t["id"] for t in after["snapshot"]["tasks"]], [2])
            self.assertEqual([f["id"] for f in after["snapshot"]["files"]], ["file-task-2"])
            self.assertEqual(after["snapshot"]["files"][0]["referenced_task_ids"], [2])
            self.assertNotIn("referenced_item_ids", after["snapshot"]["files"][0])
            self.assertEqual(after["snapshot"]["items"], [])
            self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

            # When all tasks are done, default reset clears tasks/files/items while preserving monotonic next_task_id.
            after["snapshot"]["tasks"][0]["state"] = "done"
            state_path.write_text(json.dumps(after), encoding="utf-8")
            sm.reset_store(root)
            cleared = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(cleared["snapshot"]["revision"], 0)
            self.assertEqual(cleared["snapshot"]["next_task_id"], 3)
            self.assertEqual(cleared["snapshot"]["tasks"], [])
            self.assertEqual(cleared["snapshot"]["files"], [])
            self.assertEqual(cleared["snapshot"]["items"], [])

            # Task ID at i64::MAX stays valid through partial reset without overflowing Rust i64.
            max_id_state = write_sample_store(root)
            max_data = json.loads(max_id_state.read_text(encoding="utf-8"))
            max_data["snapshot"]["tasks"][1]["id"] = sm.I64_MAX
            max_data["snapshot"]["next_task_id"] = sm.I64_MAX
            max_id_state.write_text(json.dumps(max_data), encoding="utf-8")
            sm.reset_store(root)
            reloaded_max = json.loads(max_id_state.read_text(encoding="utf-8"))
            self.assertEqual(reloaded_max["snapshot"]["next_task_id"], sm.I64_MAX)

            # --all physically removes state.json with no leftover temp/backup copies.
            sm.reset_store(root, wipe_all=True)
            self.assertFalse(state_path.exists())
            self.assertEqual(list(state_path.parent.glob("*.bak")), [])

    def test_cli_reset_wrapper_forwarding_no_eager_mkdir_and_recursion_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "skydive"
            write_sample_store(root)
            env = {**os.environ, "FREEFALL_MEMORY_DIR": str(root)}

            refused = subprocess.run(
                [str(AGENTS / "bin" / "skydive-memory"), "reset"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(refused.returncode, 2)
            self.assertIn("--yes", refused.stderr)

            status_out = subprocess.run(
                [str(AGENTS / "bin" / "skydive-memory"), "status", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(status_out.stdout)["accounts"][0]["revision"], 7)

            export_out = subprocess.run(
                [str(AGENTS / "bin" / "skydive-memory"), "export"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("AQAA", export_out.stdout)

            # Verify arcus-style symlinked ~/.agents layout resolves ~/.agents/memory/skydive
            # without creating the directory before Freefall honors --no-memory.
            fake_agents = base / "home" / ".agents"
            (fake_agents / "bin").mkdir(parents=True)
            os.symlink(AGENTS / "skydive_memory.py", fake_agents / "skydive_memory.py")
            os.symlink(AGENTS / "bin" / "agent-skydive", fake_agents / "bin" / "agent-skydive")
            os.symlink(AGENTS / "bin" / "skydive-memory", fake_agents / "bin" / "skydive-memory")

            stub = base / "stub-freefall"
            stub.write_text(
                "#!/bin/sh\nprintf '%s|%s\\n' \"$FREEFALL_MEMORY_DIR\" \"$*\"\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            launch_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(base / "home"),
                "FREEFALL_BIN": str(stub),
            }
            launched = subprocess.run(
                [str(fake_agents / "bin" / "agent-skydive"), "--mode", "linux", "--bar"],
                env=launch_env,
                capture_output=True,
                text=True,
                check=True,
            )
            expected_mem = fake_agents / "memory" / "skydive"
            self.assertEqual(launched.stdout.strip(), f"{expected_mem}|--mode linux --bar")
            self.assertFalse(expected_mem.exists())

            # Uncreatable env memory path with --no-memory must still reach Freefall.
            no_mem = subprocess.run(
                [str(fake_agents / "bin" / "agent-skydive"), "--no-memory"],
                env={**launch_env, "FREEFALL_MEMORY_DIR": "/dev/null/skydive"},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(no_mem.stdout.strip(), "/dev/null/skydive|--no-memory")

            # Indirect recursion via another launcher script must fail immediately instead of looping.
            reentrant = base / "fake-skydive-launcher"
            reentrant.write_text(
                f"#!/bin/sh\nexec \"{fake_agents / 'bin' / 'agent-skydive'}\" \"$@\"\n",
                encoding="utf-8",
            )
            reentrant.chmod(0o755)
            looped = subprocess.run(
                [str(reentrant), "--help"],
                env={**launch_env, "FREEFALL_BIN": str(reentrant)},
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            self.assertEqual(looped.returncode, 1)
            self.assertIn("Recursive Skydive launcher invocation", looped.stderr)

            path_out = subprocess.run(
                [str(fake_agents / "bin" / "skydive-memory"), "path"],
                env=launch_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(path_out.stdout.strip(), str(expected_mem))


if __name__ == "__main__":
    unittest.main()
