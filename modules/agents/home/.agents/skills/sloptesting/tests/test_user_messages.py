from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/user_messages.py"


class UserMessagesTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        now = datetime.now(timezone.utc)
        conn = sqlite3.connect(self.state / "statev2.sqlite")
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_messages "
            "(message_id TEXT, thread_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)"
        )
        for number, (thread, role, author, age, text) in enumerate((
            ("mine", "user", "user", 30, "batch the restarts"),
            ("mine", "user", "agent", 2, "HOLD: needs the owner's approval"),
            ("mine", "assistant", "agent", 2, "All gates are green"),
            ("mine", "user", "user", 0.1, "where is my build? " + "x" * 2100),
            ("other", "user", "user", 0.1, "another thread"),
        )):
            at = (now - timedelta(hours=age)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            conn.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?)",
                (str(number), thread, role, at, json.dumps({"createdBy": author, "text": text})),
            )
        conn.commit()
        conn.close()

    def run_script(self, *args: str, state: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "T3CODE_STATE_DIR": str(state or self.state), "T3CODE_THREAD_ID": "mine"}
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False
        )

    def test_prints_only_what_the_user_wrote_in_this_thread(self) -> None:
        out = self.run_script().stdout
        self.assertLess(out.index("batch the restarts"), out.index("where is my build?"))
        self.assertIn("(2 messages from the user)", out)
        for other in ("HOLD", "green", "another thread"):
            self.assertNotIn(other, out)

    def test_hours_limits_the_window_and_long_messages_say_they_are_cut(self) -> None:
        out = self.run_script("--hours", "1").stdout
        self.assertNotIn("batch the restarts", out)
        self.assertIn("[+119 characters]", out)

    def test_a_comment_on_a_quote_reads_as_the_user_wrote_it(self) -> None:
        link = "t3-citation://v1/env/other/" + "m" * 700 + "?text=All+gates%0Aare+green&comment=I+don%27t+care+%28ship+it%29"
        text = f"[Assistant quote]({link}) \n\nlook at [Phone thread](t3-context://v1/thread?id={'i' * 700}) too"
        conn = sqlite3.connect(self.state / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES ('q', 'other', 'user', ?, ?)",
            ("2027-01-02T00:00:00.000Z", json.dumps({"createdBy": "user", "text": text})),
        )
        conn.commit()
        conn.close()
        out = self.run_script("--thread", "other").stdout
        self.assertIn("> All gates are green\nI don't care (ship it)", out)
        self.assertIn("look at [Phone thread] too", out)

    def test_missing_database_is_an_error_not_an_empty_answer(self) -> None:
        result = self.run_script(state=self.state / "absent")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read", result.stderr)


if __name__ == "__main__":
    unittest.main()
