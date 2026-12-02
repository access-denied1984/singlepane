#!/usr/bin/env python3
"""Contracts with the outside systems, checked against the real ones (read-only, plus one corkboard pin that is
dismissed at once). The unit tests' fakes copy these shapes; when a contract here fails, the fakes are wrong too.

Run: `HARNESS_LIVE=1 python3 -m pytest -q tests/live` from harness/ (machine config and logins of this laptop).
Each assertion names what our code relies on.
"""
import json
import os
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from singlepane.core import approvals, blocked_hook, doctor, test_gate  # noqa: E402
from singlepane.settings import config  # noqa: E402

LIVE = os.environ.get("HARNESS_LIVE") == "1"


def sh(*argv, cwd=None):
    done = subprocess.run(list(argv), capture_output=True, text=True, timeout=120, cwd=cwd, env=doctor.clean_env())
    if done.returncode:
        raise AssertionError(f"{' '.join(argv)}: {done.stderr.strip()[-300:]}")
    return done.stdout


@unittest.skipUnless(LIVE, "set HARNESS_LIVE=1 to check the contracts against the live systems")
class GitHub(unittest.TestCase):
    repo = None

    @classmethod
    def setUpClass(cls):
        cls.repo = config.load().projects["acme-cc"].repo
        cls.token = sh("gh", "auth", "token").strip()

    def get(self, url, etag=None):
        headers = {"Authorization": f"Bearer {self.token}", **({"If-None-Match": etag} if etag else {})}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                return r.status, r.headers.get("ETag"), r.headers.get("X-RateLimit-Remaining")
        except urllib.error.HTTPError as error:
            return error.code, error.headers.get("ETag"), error.headers.get("X-RateLimit-Remaining")

    def test_an_unchanged_feed_answers_304_without_spending_the_limit(self):
        # watch.py relies on this; If-Modified-Since did not do it (measured 2026-11-19)
        url = "https://api.github.com/notifications"
        status, etag, _ = self.get(url)
        self.assertEqual(status, 200)
        before = self.get(url, etag)
        after = self.get(url, etag)
        self.assertEqual((before[0], after[0]), (304, 304))
        self.assertEqual(before[2], after[2])

    def test_pr_view_has_the_fields_the_sweep_reads(self):
        from singlepane.core import kanban_run
        number = json.loads(sh("gh", "pr", "list", "--state", "all", "--limit", "1", "--json", "number",
                               cwd=self.repo))[0]["number"]
        info = json.loads(sh("gh", "pr", "view", str(number), "--json", kanban_run.PR_FIELDS, cwd=self.repo))
        self.assertEqual(set(kanban_run.PR_FIELDS.split(",")), set(info))


@unittest.skipUnless(LIVE, "set HARNESS_LIVE=1 to check the contracts against the live systems")
class Hermes(unittest.TestCase):
    def test_the_corkboard_runs_in_the_machine_environment(self):
        sh("hermes", "corkboard", "list")

    def test_a_yes_no_pin_is_found_in_the_corkboard_database_and_a_dismissal_reads_as_no(self):
        key = "harness:contract:probe"
        sh("hermes", "corkboard", "add", "Contract probe (dismissed at once)", "--kind", "yes_no", "--question",
           "probe", "--dedupe-key", key)
        self.assertEqual(approvals.pinned(approvals.DB, key)[0], "open")
        pin = next(line.split()[0] for line in sh("hermes", "corkboard", "list").splitlines() if "Contract probe" in line)
        sh("hermes", "corkboard", "dismiss", pin)
        self.assertEqual(approvals.pinned(approvals.DB, key)[0], "dismissed")

    def test_the_board_json_has_the_keys_owner_decision_and_doctor_read(self):
        tasks = json.loads(sh("hermes", "kanban", "list", "--json"))
        self.assertTrue(tasks and {"id", "status", "title"} <= set(tasks[0]))
        shown = json.loads(sh("hermes", "kanban", "show", tasks[0]["id"], "--json"))
        self.assertTrue({"task", "events", "comments"} <= set(shown))
        if shown["events"]:
            self.assertTrue({"kind", "created_at"} <= set(shown["events"][0]))
            self.assertIsInstance(shown["events"][0]["created_at"], (int, float))

    def test_the_board_database_has_the_columns_the_test_gate_reads(self):
        # tests/test_test_gate.py writes a board file with these columns; the gate reads the real one the same way
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(f"file:{test_gate.board_db()}?mode=ro", uri=True, timeout=5)) as conn:
            tasks = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            events = {row[1] for row in conn.execute("PRAGMA table_info(task_events)")}
        self.assertTrue({"id", "title", "status", "idempotency_key"} <= tasks)
        self.assertTrue({"id", "task_id", "run_id", "kind", "payload", "created_at"} <= events)

    def test_the_webhook_route_takes_a_signed_probe_without_running_an_agent(self):
        body = json.dumps({"event_type": "harness_doctor_probe"}).encode()
        request = urllib.request.Request(blocked_hook.URL, data=body, method="POST",
                                         headers=blocked_hook.signed_headers(body, blocked_hook.route_secret()))
        with urllib.request.urlopen(request, timeout=20) as response:
            self.assertEqual(json.loads(response.read())["status"], "ignored")


if __name__ == "__main__":
    unittest.main()
