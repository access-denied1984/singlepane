"""The end of a session records the owner's messages as `owner_correction` events (design §4, acceptance 19).

`notify-done` is the Stop hook of Claude Code and Codex: its stdin carries `transcript_path` (the session journal).
`session-end` is Hermes's `on_session_end` shell hook: its stdin carries `session_id`, and the messages are in the
profile's `state.db` (`$HERMES_HOME/state.db`). Both run as real `harness hook` processes with their own HOME, so
the machine file, the outbox and the store are the ones a session would use.
"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from conftest import SHARED_REPO

ROOT = Path(__file__).resolve().parent.parent.parent
HARNESS = [sys.executable, "-m", "agent_harness"]


class SessionEvents(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="session-events-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.home = self.base / "home"
        (self.home / ".config" / "agent-harness").mkdir(parents=True)
        self.data = self.base / "data"
        self.env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.home),
                    "HARNESS_CONFIG": str(SHARED_REPO), "HERMES_HOME": str(self.base / "hermes")}
        self.bind_store()

    def bind_store(self):
        (self.home / ".config" / "agent-harness" / "machine.toml").write_text(
            f'[retro]\ntype = "dir"\npath = "{self.data}"\n')

    def hook(self, *args, payload):
        return subprocess.run([*HARNESS, "hook", *args], input=json.dumps(payload), capture_output=True, text=True,
                              timeout=60, cwd=ROOT, env=self.env)

    def stored(self):
        path = self.data / "owner_correction.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def outbox(self):
        path = self.home / ".local" / "state" / "harness" / "outbox.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def journal(self, name, records):
        path = self.base / name
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return path

    def claude_journal(self):
        return self.journal("claude.jsonl", [
            {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "I renamed the module."}]}},
            {"type": "user", "uuid": "u1", "timestamp": "2026-11-25T10:00:00Z", "cwd": "/w",
             "message": {"role": "user", "content": "No, keep the old name."}},
            {"type": "user", "uuid": "u2", "message": {"role": "user", "content": "<command-name>/x</command-name>"}},
        ])

    def codex_journal(self):
        return self.journal("codex.jsonl", [
            {"type": "session_meta", "payload": {"id": "cx1", "cwd": "/w"}},
            {"type": "response_item", "timestamp": "t0", "payload": {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "Done."}]}},
            {"type": "response_item", "timestamp": "t1", "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "Run the tests again."}]}},
        ])

    # Claude Code and Codex: notify-done
    def test_notify_done_records_the_owner_message_of_a_claude_session(self):
        done = self.hook("notify-done", "Claude", payload={"transcript_path": str(self.claude_journal()),
                                                            "last_assistant_message": "waiting"})
        self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)
        rows = self.stored()
        self.assertEqual([r["url"] for r in rows], ["session:claude:u1"])
        self.assertEqual((rows[0]["source"], rows[0]["payload"]["body"], rows[0]["payload"]["previous"]),
                         ("claude", "No, keep the old name.", "I renamed the module."))

    def test_notify_done_records_the_owner_message_of_a_codex_session(self):
        done = self.hook("notify-done", "Codex", payload={"transcript_path": str(self.codex_journal())})
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = self.stored()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["source"], rows[0]["payload"]["body"], rows[0]["payload"]["session"]),
                         ("codex", "Run the tests again.", "cx1"))

    def test_notify_done_repeats_without_duplicates(self):
        payload = {"transcript_path": str(self.claude_journal())}
        for _ in range(3):
            self.assertEqual(self.hook("notify-done", "Claude", payload=payload).returncode, 0)
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.outbox(), [])

    def test_notify_done_without_a_transcript_records_nothing(self):
        done = self.hook("notify-done", "Claude", payload={"last_assistant_message": "x"})
        self.assertEqual((done.returncode, self.stored()), (0, []))

    def test_notify_done_with_an_unreadable_transcript_records_nothing(self):
        done = self.hook("notify-done", "Claude", payload={"transcript_path": str(self.base / "nope.jsonl")})
        self.assertEqual((done.returncode, self.stored()), (0, []))

    def test_event_waits_in_the_outbox_when_the_store_is_unbound(self):
        (self.home / ".config" / "agent-harness" / "machine.toml").write_text("")
        done = self.hook("notify-done", "Claude", payload={"transcript_path": str(self.claude_journal())})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["url"] for r in self.outbox()], ["session:claude:u1"])
        self.bind_store()
        self.assertEqual(self.hook("network-up", payload={}).returncode, 0)
        self.assertEqual([r["url"] for r in self.stored()], ["session:claude:u1"])
        self.assertEqual(self.outbox(), [])

    def test_event_waits_in_the_outbox_when_there_is_no_machine_file(self):
        (self.home / ".config" / "agent-harness" / "machine.toml").unlink()
        done = self.hook("notify-done", "Claude", payload={"transcript_path": str(self.claude_journal())})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["url"] for r in self.outbox()], ["session:claude:u1"])

    # Hermes: session-end
    def hermes_db(self, source="tui"):
        home = self.base / "hermes"
        home.mkdir(exist_ok=True)
        db = sqlite3.connect(home / "state.db")
        db.executescript("""
            CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, cwd TEXT);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
                content TEXT, timestamp REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                _compressed_summary INTEGER NOT NULL DEFAULT 0);
        """)
        db.execute("INSERT INTO sessions VALUES ('s1', ?, '/w'), ('s2', ?, '/w')", (source, source))
        for sid, role, text, active, summary in [
                ("s1", "assistant", "Here is the plan.", 1, 0), ("s1", "user", "Drop step two.", 1, 0),
                ("s1", "user", "[SYSTEM NOTIFICATION: compacted]", 1, 0), ("s1", "user", "old, rewound", 0, 0),
                ("s1", "user", "summary of earlier turns", 1, 1), ("s2", "user", "Other session.", 1, 0)]:
            db.execute("INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary) "
                       "VALUES (?, ?, ?, 1.0, ?, ?)", (sid, role, text, active, summary))
        db.commit()
        db.close()

    def test_session_end_records_only_this_hermes_sessions_owner_messages(self):
        self.hermes_db()
        done = self.hook("session-end", payload={"hook_event_name": "on_session_end", "session_id": "s1",
                                                  "extra": {"kanban_task_id": None}})
        self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)
        rows = self.stored()
        self.assertEqual([r["payload"]["body"] for r in rows], ["Drop step two."])
        self.assertEqual((rows[0]["source"], rows[0]["payload"]["previous"], rows[0]["payload"]["session"]),
                         ("hermes", "Here is the plan.", "s1"))
        self.assertTrue(rows[0]["url"].startswith("session:hermes:s1:"))

    def test_session_end_repeats_per_turn_without_duplicates(self):
        self.hermes_db()
        payload = {"hook_event_name": "on_session_end", "session_id": "s1"}
        for _ in range(3):
            self.assertEqual(self.hook("session-end", payload=payload).returncode, 0)
        self.assertEqual(len(self.stored()), 1)

    def test_session_end_skips_sessions_the_owner_did_not_write(self):
        self.hermes_db(source="webhook")
        self.assertEqual(self.hook("session-end", payload={"session_id": "s1"}).returncode, 0)
        self.assertEqual(self.stored(), [])

    def test_session_end_skips_a_kanban_worker_session(self):
        self.hermes_db()
        self.hook("session-end", payload={"session_id": "s1", "extra": {"kanban_task_id": "t_1"}})
        self.assertEqual(self.stored(), [])

    def test_session_end_without_database_or_session_id_records_nothing(self):
        self.assertEqual(self.hook("session-end", payload={"session_id": "s1"}).returncode, 0)
        self.hermes_db()
        self.assertEqual(self.hook("session-end", payload={}).returncode, 0)
        self.assertEqual(self.hook("session-end", payload={"session_id": "unknown"}).returncode, 0)
        self.assertEqual(self.stored(), [])


if __name__ == "__main__":
    unittest.main()
