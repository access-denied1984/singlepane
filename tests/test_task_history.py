"""The task history: the ordered events of a card and of the runs that provably belong to it, from exact records."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from singlepane.core import task_history

PROJECT = SimpleNamespace(name="p", key="P")
PR_URL = "https://forge.example/own/repo/pulls/7"
FOREIGN_URL = "https://forge.example/other/repo/pulls/7"


def event(kind, run_id, at, **payload):
    return {"kind": kind, "payload": payload or None, "created_at": at, "run_id": run_id}


def run(run_id, profile, outcome, started, ended, *, session=None, metadata=None, summary="private words"):
    return {"id": run_id, "profile": profile, "step_key": None, "status": "done" if ended else "running",
            "outcome": outcome, "summary": summary, "error": None, "metadata": metadata, "worker_pid": 1,
            "started_at": started, "ended_at": ended}


def admitted(run_id, at, session):
    return event("owner_admitted", run_id, at, db="/home/someone/.hermes/profiles/x/state.db", session_id=session,
                 request_id="r", pid=1, birth=1.0)


def shown(task_id, runs, events, *, status="done", parents=(), children=(), key=None):
    return {"task": {"id": task_id, "status": status, "idempotency_key": key}, "latest_summary": None,
            "parents": list(parents), "children": list(children), "comments": [], "events": events, "runs": runs}


class Board:
    """Answers `kanban_run.board_tasks` (`hermes kanban show --json`): a task the board does not know is skipped."""

    def __init__(self, *tasks):
        self.tasks = {t["task"]["id"]: t for t in tasks}
        self.asked = []

    def __call__(self, ids):
        self.asked.append(list(ids))
        return [copy.deepcopy(self.tasks[i]) for i in ids if i in self.tasks]


def card_run(**fields):
    base = {"schema": 2, "id": "P-7", "run_id": "P-7", "kind": "card", "project": "p", "card": 7, "number": 7,
            "branch": "feat/p-7", "parent_run": None, "pr_number": None, "step": None, "phase": "RUNNING",
            "tasks": [], "attempts": [], "fixes": 0, "worker": "codex", "reviewer": "claude"}
    base.update(fields)
    return base


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "kanban").mkdir()

    def put(self, record):
        (self.dir / "kanban" / f"{record['id']}.json").write_text(json.dumps(record))

    def history(self, board, card=7):
        return task_history.history(PROJECT, self.dir, card, board=board)

    def kinds(self, result):
        return [e["kind"] for e in result["events"]]

    def snapshot(self):
        return {p.name: p.read_text() for p in (self.dir / "kanban").iterdir()}


class Attempts(Case):
    def two_retries(self):
        runs = [run(10, "codex", "blocked", 100, 150), run(11, "codex", "review_requested", 200, 260,
                                                           metadata={"worker_session_id": "S-11", "pr_text": "secret"}),
                run(12, "claude", "changes_requested", 300, 360), run(13, "codex", "review_requested", 400, 450),
                run(14, "claude", "completed", 500, 540, metadata={"approved_commit": "a" * 40})]
        events = [admitted(10, 101, "S-10"), event("blocked", 10, 150, reason="needs words"), admitted(11, 201, "S-11"),
                  event("review_requested", 11, 260), admitted(12, 301, "S-12"), event("changes_requested", 12, 360,
                                                                                         reason="fix it"),
                  admitted(13, 401, "S-13"), event("review_requested", 13, 450), admitted(14, 501, "S-14"),
                  event("completed", 14, 540)]
        return shown("t_a", runs, events)

    def test_same_profile_retries_keep_their_own_sessions(self):
        self.put(card_run(tasks=["t_a"]))
        result = self.history(Board(self.two_retries()))
        attempts = [e for e in result["events"] if e["kind"] == "attempt"]
        self.assertEqual([(e["source"]["run"], e["details"]["profile"], e["session"]["id"]) for e in attempts],
                         [(10, "codex", "S-10"), (11, "codex", "S-11"), (12, "claude", "S-12"),
                          (13, "codex", "S-13"), (14, "claude", "S-14")])
        self.assertEqual({(e["session"]["board"], e["session"]["task"]) for e in attempts}, {("default", "t_a")})
        self.assertEqual([e["session"]["run"] for e in attempts], [10, 11, 12, 13, 14])

    def test_a_review_return_stays_apart_from_completion_and_delivery(self):
        self.put(card_run(tasks=["t_a"]))
        result = self.history(Board(self.two_retries()))
        kinds = self.kinds(result)
        for kind in ("review.requested", "review.returned", "board.completed", "board.blocked"):
            self.assertIn(kind, kinds)
        self.assertNotIn("delivery.merged", kinds)
        self.assertEqual([e["details"]["round"] for e in result["events"] if e["kind"] == "review.returned"], [1])
        done = next(e for e in result["events"] if e["kind"] == "board.completed")
        self.assertEqual(done["details"]["approved_commit"], "a" * 40)

    def test_events_are_ordered_by_time_with_stable_unique_ids(self):
        self.put(card_run(tasks=["t_a"]))
        first = self.history(Board(self.two_retries()))
        second = self.history(Board(self.two_retries()))
        self.assertEqual([e["id"] for e in first["events"]], [e["id"] for e in second["events"]])
        ids = [e["id"] for e in first["events"]]
        self.assertEqual(len(ids), len(set(ids)))
        times = [e["at"] for e in first["events"] if e["at"]]
        self.assertEqual(times, sorted(times))

    def test_free_text_of_the_board_never_reaches_the_history(self):
        self.put(card_run(tasks=["t_a"]))
        text = json.dumps(self.history(Board(self.two_retries())))
        for private in ("private words", "needs words", "fix it", "secret", "/home/someone"):
            self.assertNotIn(private, text)

    def test_the_query_is_read_only(self):
        self.put(card_run(tasks=["t_a"]))
        before = self.snapshot()
        board = Board(self.two_retries())
        self.history(board)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(board.asked, [["t_a"]])

    def test_a_session_is_not_taken_from_the_profile_or_another_run(self):
        # run 21 has no admission event; run 20 (same profile) has one: the session of 20 is not borrowed
        runs = [run(20, "codex", "blocked", 100, 150), run(21, "codex", "blocked", 200, 250)]
        events = [admitted(20, 101, "S-20"), event("blocked", 20, 150), event("blocked", 21, 250)]
        self.put(card_run(tasks=["t_a"]))
        result = self.history(Board(shown("t_a", runs, events)))
        second = [e for e in result["events"] if e["kind"] == "attempt"][1]
        self.assertEqual(second["session"]["status"], "missing")
        self.assertIsNone(second["session"]["id"])
        self.assertIn({"source": "board:default:t_a:run:21", "reason": "session_missing"}, result["incomplete"])
        self.assertFalse(result["complete"])


class AmbiguousSession(Case):
    def test_two_admissions_of_one_run_name_no_session(self):
        runs = [run(30, "codex", "review_requested", 100, 150)]
        events = [admitted(30, 101, "S-A"), admitted(30, 102, "S-B"), event("review_requested", 30, 150)]
        self.put(card_run(tasks=["t_a"]))
        result = self.history(Board(shown("t_a", runs, events)))
        session = next(e for e in result["events"] if e["kind"] == "attempt")["session"]
        self.assertEqual((session["status"], session["id"], session["candidates"]), ("ambiguous", None, ["S-A", "S-B"]))
        self.assertIn({"source": "board:default:t_a:run:30", "reason": "session_ambiguous"}, result["incomplete"])

    def test_a_metadata_session_that_disagrees_with_the_admission_is_ambiguous(self):
        runs = [run(31, "codex", "review_requested", 100, 150, metadata={"worker_session_id": "S-B"})]
        events = [admitted(31, 101, "S-A"), event("review_requested", 31, 150)]
        self.put(card_run(tasks=["t_a"]))
        result = self.history(Board(shown("t_a", runs, events)))
        session = next(e for e in result["events"] if e["kind"] == "attempt")["session"]
        self.assertEqual((session["status"], session["id"]), ("ambiguous", None))

    def test_the_same_session_from_both_sources_is_one_known_session(self):
        runs = [run(32, "codex", "review_requested", 100, 150, metadata={"worker_session_id": "S-A"})]
        events = [admitted(32, 101, "S-A"), event("review_requested", 32, 150)]
        self.put(card_run(tasks=["t_a"]))
        result = self.history(Board(shown("t_a", runs, events)))
        session = next(e for e in result["events"] if e["kind"] == "attempt")["session"]
        self.assertEqual((session["status"], session["id"]), ("known", "S-A"))
        self.assertEqual(result["incomplete"], [])


class Snapshots(Case):
    def tasks(self):
        first = shown("t_1", [run(40, "codex", "review_requested", 100, 150)],
                      [admitted(40, 101, "S-40"), event("review_requested", 40, 150)], children=["t_2"],
                      key="harness:P-7")
        second = shown("t_2", [run(41, "claude", "completed", 200, 250)],
                       [admitted(41, 201, "S-41"), event("completed", 41, 250)], parents=["t_1"],
                       key="harness:P-7:fix")
        return first, second

    def test_an_overwritten_snapshot_keeps_the_earlier_task_through_the_board_link(self):
        first, second = self.tasks()
        self.put(card_run(tasks=["t_2"], attempts=[{"attempt": 1, "role": "worker", "board_task": "t_2",
                                                    "board_run": 41, "state": "done"}]))
        result = self.history(Board(first, second))
        self.assertEqual([e["source"]["task"] for e in result["events"] if e["kind"] == "attempt"], ["t_1", "t_2"])
        link = next(t for t in result["tasks"] if t["task"] == "t_1")
        self.assertEqual(link["joined_by"], "board_link")

    def test_a_linked_task_the_run_did_not_create_is_not_joined(self):
        first, second = self.tasks()
        first["task"]["idempotency_key"] = "harness:P-8"
        self.put(card_run(tasks=["t_2"]))
        result = self.history(Board(first, second))
        self.assertEqual([e["source"]["task"] for e in result["events"] if e["kind"] == "attempt"], ["t_2"])
        self.assertIn({"source": "board:default:t_1", "reason": "link_not_proved"}, result["excluded"])

    def test_earlier_qa_records_survive_a_replaced_qa_record(self):
        qa_old = shown("t_q1", [run(50, "claude", "completed", 300, 350)],
                       [admitted(50, 301, "S-50"), event("completed", 50, 350)])
        qa_new = shown("t_q2", [run(51, "claude", "completed", 400, 450)],
                       [admitted(51, 401, "S-51"), event("completed", 51, 450)])
        self.put(card_run(tasks=["t_1"], phase="MERGED", merged="b" * 40, merged_head="c" * 40,
                          qa={"task": "t_q2", "sha": "c" * 40, "stage": "after", "verdict": {"outcome": "pass",
                                                                                           "sha": "c" * 40,
                                                                                           "stage": "after",
                                                                                           "evidence": "QA private evidence"}},
                          qa_history=[{"task": "t_q1", "sha": "d" * 40, "stage": "before",
                                       "verdict": {"outcome": "fail", "sha": "d" * 40, "stage": "before"}}]))
        first, _ = self.tasks()
        result = self.history(Board(first, qa_old, qa_new))
        qa = [e for e in result["events"] if e["kind"] == "qa.verdict"]
        self.assertEqual([(e["details"]["task"], e["details"]["outcome"]) for e in qa],
                         [("t_q1", "fail"), ("t_q2", "pass")])
        self.assertEqual({t["task"] for t in result["tasks"]}, {"t_1", "t_q1", "t_q2"})
        self.assertNotIn("private evidence", json.dumps(result))

    def test_a_task_the_board_cannot_show_is_an_incomplete_source(self):
        first, _ = self.tasks()
        self.put(card_run(tasks=["t_1", "t_gone"]))
        result = self.history(Board(first))
        self.assertIn({"source": "board:default:t_gone", "reason": "unreadable"}, result["incomplete"])
        self.assertFalse(result["complete"])

    def test_a_card_without_a_run_state_is_an_incomplete_history(self):
        result = self.history(Board(), card=99)
        self.assertEqual((result["events"], result["complete"]), ([], False))
        self.assertEqual(result["incomplete"], [{"source": "run_state:p:99", "reason": "missing"}])


class Related(Case):
    def setUp(self):
        super().setUp()
        self.put(card_run(tasks=["t_a"], phase="PR_OPEN", pr={"number": 7, "head": "e" * 40, "url": PR_URL}))
        self.board_a = shown("t_a", [run(60, "codex", "review_requested", 100, 150)],
                             [admitted(60, 101, "S-60"), event("review_requested", 60, 150)])

    def related(self, run_id, kind, url, **fields):
        base = {"schema": 2, "id": run_id, "run_id": run_id, "kind": kind, "project": "p", "card": None,
                "pr_number": 7, "pr": {"number": 7, "head": "f" * 40, "url": url}, "tasks": ["t_x"], "attempts": [],
                "phase": "RUNNING", "branch": "feat/p-7"}
        base.update(fields)
        return base

    def board_x(self, task="t_x", number=70):
        return shown(task, [run(number, "codex", "completed", 200, 250)],
                     [admitted(number, 201, f"S-{number}"), event("completed", number, 250)])

    def test_a_fix_and_a_sync_run_of_the_same_pr_are_joined_by_the_pr_url(self):
        self.put(self.related("P-pr7-aaa", "fix", PR_URL, number=7))
        self.put(self.related("P-sync7", "sync", PR_URL, tasks=["t_y"]))
        result = self.history(Board(self.board_a, self.board_x(), self.board_x("t_y", 71)))
        relations = {r["run_id"]: (r["relation"], r["joined_by"]) for r in result["runs"]}
        self.assertEqual(relations, {"P-7": ("card", "card_number"), "P-pr7-aaa": ("fix", "pr_url"),
                                     "P-sync7": ("sync", "pr_url")})
        self.assertEqual({e["run"] for e in result["events"]}, {"P-7", "P-pr7-aaa", "P-sync7"})

    def test_a_foreign_pr_with_the_same_number_is_not_joined(self):
        self.put(self.related("P-pr7-bbb", "fix", FOREIGN_URL, number=7))
        self.put(self.related("P-sync7", "sync", FOREIGN_URL))
        result = self.history(Board(self.board_a, self.board_x()))
        self.assertEqual([r["run_id"] for r in result["runs"]], ["P-7"])
        self.assertEqual({e["run"] for e in result["events"]}, {"P-7"})
        self.assertEqual(sorted(x["run_id"] for x in result["excluded"] if "run_id" in x), ["P-pr7-bbb", "P-sync7"])
        self.assertTrue(all(x["reason"] == "pr_url_differs" for x in result["excluded"] if "run_id" in x))

    def test_a_fix_run_of_another_card_with_the_same_pr_url_is_not_joined(self):
        self.put(self.related("P-pr7-ccc", "fix", PR_URL, number=8))
        result = self.history(Board(self.board_a, self.board_x()))
        self.assertEqual([r["run_id"] for r in result["runs"]], ["P-7"])

    def test_a_run_without_a_pr_url_is_never_joined_by_its_number(self):
        self.put(self.related("P-sync7", "sync", None))
        result = self.history(Board(self.board_a, self.board_x()))
        self.assertEqual([r["run_id"] for r in result["runs"]], ["P-7"])


class Delivery(Case):
    def board(self):
        runs = [run(80, "codex", "review_requested", 100, 150), run(81, "claude", "completed", 200, 250)]
        events = [admitted(80, 101, "S-80"), event("review_requested", 80, 150), admitted(81, 201, "S-81"),
                  event("completed", 81, 250, approved_commit="a" * 40)]
        return Board(shown("t_a", runs, events))

    def test_a_verification_failure_after_board_completion_is_not_a_delivery(self):
        self.put(card_run(tasks=["t_a"], phase="VERIFY_FIX", fixes=1,
                          verify=[{"sha": "a" * 40, "exit": 1, "tail": "AssertionError: private"}]))
        result = self.history(self.board())
        kinds = self.kinds(result)
        self.assertLess(kinds.index("board.completed"), kinds.index("verify.failed"))
        self.assertNotIn("delivery.pr_opened", kinds)
        self.assertNotIn("delivery.merged", kinds)
        failed = next(e for e in result["events"] if e["kind"] == "verify.failed")
        self.assertEqual((failed["details"]["exit"], failed["details"]["sha"], failed["details"]["tail_chars"]),
                         (1, "a" * 40, len("AssertionError: private")))
        self.assertNotIn("AssertionError", json.dumps(result))
        self.assertEqual(result["state"], {"board_done": True, "verified": False, "verify_failed_after_board": True,
                                           "pr_opened": False, "merged": False})

    def test_a_passed_check_and_an_open_pr_are_still_not_a_merge(self):
        self.put(card_run(tasks=["t_a"], phase="PR_OPEN", verified="a" * 40, pr={"number": 7, "head": "a" * 40,
                                                                                "url": PR_URL},
                          verify=[{"sha": "a" * 40, "exit": 0, "tail": ""}]))
        result = self.history(self.board())
        self.assertEqual(self.kinds(result)[-2:], ["verify.passed", "delivery.pr_opened"])
        self.assertEqual(result["state"], {"board_done": True, "verified": True, "verify_failed_after_board": False,
                                           "pr_opened": True, "merged": False})

    def test_a_merge_is_its_own_event(self):
        self.put(card_run(tasks=["t_a"], phase="MERGED", verified="a" * 40, merged="b" * 40, merged_head="a" * 40,
                          pr={"number": 7, "head": "a" * 40, "url": PR_URL},
                          verify=[{"sha": "a" * 40, "exit": 0, "tail": ""}]))
        result = self.history(self.board())
        self.assertEqual(self.kinds(result)[-3:], ["verify.passed", "delivery.pr_opened", "delivery.merged"])
        merged = result["events"][-1]
        self.assertEqual((merged["details"]["sha"], merged["details"]["head"]), ("b" * 40, "a" * 40))
        self.assertTrue(result["state"]["merged"])

    def test_state_events_carry_no_time_and_name_their_run_file(self):
        self.put(card_run(tasks=["t_a"], verify=[{"sha": "a" * 40, "exit": 1, "tail": ""}]))
        failed = next(e for e in self.history(self.board())["events"] if e["kind"] == "verify.failed")
        self.assertIsNone(failed["at"])
        self.assertEqual(failed["source"], {"type": "run_state", "run": "P-7", "field": "verify", "index": 0})


class Command(Case):
    def test_kanban_history_prints_the_history_as_json(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from singlepane import cli
        from singlepane.core import kanban_run
        from singlepane.settings import config

        project = config.Project(name="p", repo="/p", key="P", delivery="local")
        machine = config.Machine({}, {}, None, {"p": project})
        self.put(card_run(tasks=["t_a"]))
        board = Board(shown("t_a", [run(90, "codex", "blocked", 100, 150)],
                            [admitted(90, 101, "S-90"), event("blocked", 90, 150)]))
        out = io.StringIO()
        args = SimpleNamespace(command="kanban", action="history", project="p", number=7, config="/x/machine.toml")
        with mock.patch.object(cli, "state_dir_of", return_value=self.dir), \
                mock.patch.object(kanban_run, "board_tasks", board), redirect_stdout(out):
            code = cli.run_kanban_command(args, machine)
        self.assertEqual(code, 0)
        printed = json.loads(out.getvalue())
        self.assertEqual((printed["card"], printed["board"]), (7, "default"))
        self.assertEqual(self.kinds(printed), ["attempt", "board.blocked"])


if __name__ == "__main__":
    unittest.main()
