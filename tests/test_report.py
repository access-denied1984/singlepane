#!/usr/bin/env python3
"""Spend per 1% of a limit window, from the journal: usage readings bracket the turns between them."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import report  # noqa: E402


def pick(at, pool, five_hour, week):
    return {"at": at, "event": "pick", "tier": "standard", "chosen": f"{pool}:sonnet",
            "usage": {pool: [five_hour, week]}}


def turn(at, pool, model, output, cost, cache_write=0):
    return {"at": at, "role": "worker", "pool": pool, "model": model, "outcome": "DONE", "cost_usd": cost,
            "tokens": {"input": 1, "cache_write": cache_write, "cache_read": 100, "output": output}}


class Report(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-report-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def journal(self, lines):
        path = self.dir / "journal.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return path

    def test_turns_between_two_readings_get_the_difference(self):
        rows = report.spend([self.journal([
            pick("t1", "work", 10, 50),
            turn("t2", "work", "sonnet", 1000, 0.2, cache_write=3000),
            turn("t3", "work", "sonnet", 1000, 0.2),
            pick("t4", "work", 14, 51),
        ])])
        row = rows[("work", "sonnet")]
        self.assertEqual((row["turns"], row["output"], row["cache_write"]), (2, 2000, 3000))
        self.assertEqual((row["five_hour_pct"], row["week_pct"]), (4, 1))

    def test_a_reset_between_readings_drops_that_segment(self):
        rows = report.spend([self.journal([
            pick("t1", "work", 80, 50), turn("t2", "work", "sonnet", 500, 0.1), pick("t3", "work", 3, 51),
            turn("t4", "work", "sonnet", 700, 0.3), pick("t5", "work", 5, 52),
        ])])
        row = rows[("work", "sonnet")]
        self.assertEqual((row["turns"], row["output"], row["five_hour_pct"]), (1, 700, 2))
        self.assertEqual(row["dropped_turns"], 1)

    def test_turns_after_the_last_reading_are_not_counted(self):
        rows = report.spend([self.journal([pick("t1", "w", 1, 1), turn("t2", "w", "m", 9, 0.1)])])
        self.assertEqual(rows.get(("w", "m"), {}).get("turns", 0), 0)

    def test_table_has_tokens_per_percent_and_no_money(self):
        rows = report.spend([self.journal([pick("2026-11-15T10:00", "work", 10, 50),
                                           turn("2026-11-15T10:01", "work", "sonnet", 1000, 0.2, cache_write=4000),
                                           pick("2026-11-15T10:02", "work", 12, 50)])])
        text = report.table(rows)
        self.assertIn("500", text)     # output tokens per 1% of the 5h window
        self.assertIn("2000", text)    # cache writes per 1%
        self.assertNotIn("$", text)

    def test_only_entries_since_the_start_count(self):
        lines = [pick("2026-11-01T10:00", "work", 10, 10), turn("2026-11-01T10:01", "work", "sonnet", 900, 0),
                 pick("2026-11-01T10:02", "work", 19, 11),
                 pick("2026-11-15T10:00", "work", 10, 50), turn("2026-11-15T10:01", "work", "sonnet", 100, 0),
                 pick("2026-11-15T10:02", "work", 11, 50)]
        rows = report.spend([self.journal(lines)], since="2026-11-08")
        self.assertEqual((rows[("work", "sonnet")]["output"], rows[("work", "sonnet")]["five_hour_pct"]), (100, 1))


    def test_group_by_role_and_effort(self):
        a = dict(turn("t2", "work", "opus", 900, 0.2), role="architect", effort="medium")
        b = dict(turn("t3", "work", "opus", 100, 0.2), role="critic", effort="high")
        rows = report.spend([self.journal([pick("t1", "work", 10, 50), a, b, pick("t4", "work", 20, 52)])],
                            by=("role", "effort"))
        self.assertEqual(sorted(rows), [("architect", "medium"), ("critic", "high")])
        self.assertAlmostEqual(rows[("architect", "medium")]["five_hour_pct"], 9)
        self.assertIn("effort", report.table(rows, by=("role", "effort")).splitlines()[0])


class Compare(unittest.TestCase):
    def test_workers_are_compared_per_task(self):
        from agent_harness import report
        states = [{"tasks": [
            {"status": "accepted", "rejects": 1, "task": {"worker": ["claude-work", "sonnet"], "rounds": 3, "turns": 6,
                                                         "verify_failures": 1, "worker_session": "s1"}},
            {"status": "accepted", "rejects": 0, "task": {"worker": ["codex", "gpt-6.1-terra"], "rounds": 1, "turns": 3,
                                                         "verify_failures": 0, "worker_session": "s2"}},
            {"status": "working", "blocked": ["x"], "rejects": 0, "task": {"worker": ["codex", "gpt-6.1-terra"], "rounds": 0, "turns": 1,
                                                            "verify_failures": 0, "worker_session": "s3"}},
            {"status": "queued", "rejects": 0, "task": None}]}]
        rows = report.compare_rows(states, [])
        self.assertEqual(rows[("codex", "gpt-6.1-terra")]["tasks"], 2)
        self.assertEqual((rows[("codex", "gpt-6.1-terra")]["done"], rows[("codex", "gpt-6.1-terra")]["blocked"]), (1, 1))
        self.assertEqual(rows[("claude-work", "sonnet")]["rounds"], 3)
        table = report.compare_table(rows)
        self.assertIn("codex:gpt-6.1-terra", table)
        self.assertIn("claude-work:sonnet", table)


if __name__ == "__main__":
    unittest.main()


class EpicCost(unittest.TestCase):
    def test_turns_are_counted_per_role_for_the_sessions_the_epic_holds(self):
        import tempfile
        state = {"sessions": {"architect": {"id": "a1"}}, "tasks": [{"task": {"worker_session": "w1", "reviewer_session": "r1"}}]}
        lines = [
            {"at": "t1", "role": "architect", "pool": "codex", "session_id": "a1", "cost_usd": 0.0,
             "tokens": {"output": 10, "cache_read": 100}},
            {"at": "t2", "role": "worker", "pool": "codex", "session_id": "w1", "tokens": {"output": 5, "cache_read": 300}},
            {"at": "t3", "role": "worker", "pool": "codex", "session_id": "w1", "tokens": {"output": 5, "cache_read": 600}},
            {"at": "t4", "role": "reviewer", "pool": "claude-work", "session_id": "r1", "cost_usd": 0.4,
             "tokens": {"output": 2, "cache_read": 50}},
            {"at": "t5", "role": "worker", "pool": "codex", "session_id": "other", "tokens": {"output": 99}},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as handle:
            handle.write("\n".join(json.dumps(line) for line in lines))
        rows = report.epic_cost([handle.name], state)
        self.assertEqual(rows[("worker", "codex")]["turns"], 2)
        self.assertEqual(rows[("worker", "codex")]["cache_read"], 900)
        self.assertEqual(rows[("reviewer", "claude-work")]["cost"], 0.4)
        self.assertNotIn(99, [r["output"] for r in rows.values()])
        self.assertIn("n/a", report.cost_table(rows))


class AcrossMachines(unittest.TestCase):
    def test_rows_of_two_machines_sit_side_by_side_and_keep_their_own_numbers(self):
        mine = {("claude-work", "opus"): {"turns": 2, "five_hour_pct": 3.0, "week_pct": 1.0, "dropped_turns": 0,
                                           "input": 1, "cache_write": 2, "cache_read": 3, "output": 4}}
        theirs = report.rows_from_json(report.rows_to_json(mine), "home server")
        both = {**report.tag(mine, "laptop"), **theirs}
        self.assertEqual(set(both), {("laptop", "claude-work", "opus"), ("home server", "claude-work", "opus")})
        text = report.table(both, by=("machine", "pool", "model"))
        self.assertIn("laptop", text)
        self.assertIn("home server", text)
