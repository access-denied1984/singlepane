"""The read-only history view: one page of a task or a colleague PR review, with a cursor, focus on one owner question,
and every missing source named. Nothing is written, sent or run."""
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.adapters.github import colleague_reviews  # noqa: E402
from singlepane.core import history_view, kanban_run  # noqa: E402
from singlepane.settings import config  # noqa: E402
from tests.test_task_history import Board, admitted, card_run, event, run, shown  # noqa: E402


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "kanban").mkdir()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.project = SimpleNamespace(name="p", key="P", repo=str(self.repo))
        self.history = self.dir / "history.json"

    def put(self, record):
        (self.dir / "kanban" / f"{record['id']}.json").write_text(json.dumps(record))

    def show(self, kind, ref, board=None, **kw):
        return history_view.show(kind, self.project, ref, state_dir=self.dir, review_file=self.history, board=board, **kw)

    def snapshot(self):
        return {str(p): p.read_text() for p in self.dir.rglob("*") if p.is_file()}


class Tasks(Case):
    def board(self, blocks=2):
        runs, events, at = [], [], 100
        for n in range(blocks):
            runs.append(run(10 + n, "codex", "blocked", at, at + 50))
            events += [admitted(10 + n, at + 1, f"S-{n}"), event("blocked", 10 + n, at + 50, reason=f"private {n}")]
            at += 100
        return Board(shown("t_a", runs, events))

    def test_pages_follow_the_history_order_without_gaps_or_repeats(self):
        self.put(card_run(tasks=["t_a"]))
        board = self.board(blocks=4)
        whole = self.show("task", 7, board)
        self.assertTrue(whole["ok"])
        seen, after = [], None
        while True:
            got = self.show("task", 7, board, limit=3, after=after)
            self.assertLessEqual(len(got["events"]), 3)
            seen += [e["id"] for e in got["events"]]
            after = got["next"]
            if after is None:
                break
        self.assertEqual(seen, [e["id"] for e in self.show("task", 7, board, limit=200)["events"]])
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(whole["total"], len(seen))

    def test_events_appended_after_the_cursor_are_the_next_pages(self):
        self.put(card_run(tasks=["t_a"]))
        first = self.show("task", 7, self.board(blocks=1), limit=1)
        later = self.show("task", 7, self.board(blocks=3), limit=50, after=first["next"])
        self.assertTrue(later["ok"], later)
        self.assertEqual(len(later["events"]), later["total"] - 1)

    def test_a_cursor_before_a_changed_history_is_stale(self):
        self.put(card_run(tasks=["t_a"]))
        first = self.show("task", 7, self.board(blocks=3), limit=2)
        shorter = Board(shown("t_a", [run(10, "codex", "blocked", 100, 150)], [admitted(10, 101, "S-0")]))
        for other in (shorter, Board(shown("t_a", [run(5, "codex", "blocked", 50, 60)] +
                                                         [run(10, "codex", "blocked", 100, 150)],
                                                         [admitted(5, 51, "S-5"), event("blocked", 5, 60),
                                                          admitted(10, 101, "S-0"), event("blocked", 10, 150)]))):
            got = self.show("task", 7, other, limit=2, after=first["next"])
            self.assertEqual((got["ok"], got["error"]), (False, "stale_cursor"), got)

    def test_a_cursor_that_is_not_ours_or_a_bad_limit_is_refused(self):
        self.put(card_run(tasks=["t_a"]))
        board = self.board()
        for cursor in ("zzz", "e30", "bm90LWpzb24"):
            self.assertEqual(self.show("task", 7, board, after=cursor)["error"], "bad_cursor")
        for limit in (0, -1, 201, True):
            self.assertEqual(self.show("task", 7, board, limit=limit)["error"], "bad_limit")

    def test_a_card_with_no_run_is_an_unknown_subject_not_an_empty_history(self):
        self.put(card_run(tasks=["t_a"]))
        got = self.show("task", 99, self.board())
        self.assertEqual((got["ok"], got["error"]), (False, "unknown_subject"))
        self.assertEqual(self.show("nope", 7, self.board())["error"], "unknown_kind")

    def test_a_board_that_cannot_be_read_still_shows_the_run_file_and_names_the_gap(self):
        self.put(card_run(tasks=["t_a"], verify=[{"sha": "a" * 40, "exit": 0, "tail": "x"}]))
        got = self.show("task", 7, Board())
        self.assertTrue(got["ok"])
        self.assertFalse(got["complete"])
        self.assertIn({"source": "board:default:t_a", "reason": "unreadable"}, got["incomplete"])
        self.assertEqual([e["kind"] for e in got["events"]], ["verify.passed"])

    def test_a_finished_card_stays_reachable(self):
        self.put(card_run(tasks=["t_a"], phase="MERGED", merged="b" * 40))
        got = self.show("task", 7, self.board(blocks=1))
        self.assertIn("delivery.merged", [e["kind"] for e in got["events"]])

    def test_two_owner_questions_are_focused_apart(self):
        self.put(card_run(tasks=["t_a"]))
        board = self.board(blocks=2)
        blocked = [e for e in self.show("task", 7, board, limit=200)["events"] if e["kind"] == "board.blocked"]
        self.assertEqual(len(blocked), 2)
        one, two = (self.show("task", 7, board, question=b["question"]) for b in blocked)
        self.assertNotEqual(blocked[0]["question"], blocked[1]["question"])
        self.assertEqual(one["focus"]["events"], [blocked[0]["id"]])
        self.assertEqual(two["focus"]["events"], [blocked[1]["id"]])
        self.assertEqual(one["events"][0]["id"], blocked[0]["id"])
        self.assertEqual(two["events"][0]["id"], blocked[1]["id"])
        self.assertEqual(self.show("task", 7, board, question="board:default:t_a:run:10:board.blocked:2")["error"],
                         "question_not_found")

    def test_viewing_changes_nothing_and_asks_the_board_only_to_show(self):
        self.put(card_run(tasks=["t_a"]))
        before, board = self.snapshot(), self.board()
        with mock.patch("subprocess.run") as sub, mock.patch("subprocess.Popen") as popen:
            self.show("task", 7, board)
            self.show("task", 7, board, question="board:default:t_a:run:10:board.blocked:1")
        self.assertEqual(self.snapshot(), before)
        sub.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(board.asked, [["t_a"], ["t_a"]])


class Reviews(Case):
    def register(self, pr=489, sha="a" * 40, session="S-1", name="r", **fields):
        review = self.dir / f"{name}.json"
        review.write_text("{}")
        pending = self.dir / "pending.json"
        colleague_reviews.add(pending, repo=self.repo, pr=pr, sha=sha, review_file=review, author="rkot1",
                              title="fix: rules", summary="2 blockers", history=self.history,
                              origin={"session_id": session} if session else None)
        return colleague_reviews.attempt_id(self.repo, pr, sha, review)

    def test_a_pending_review_is_shown_with_its_session_and_question(self):
        self.register()
        got = self.show("review", 489)
        self.assertEqual([e["kind"] for e in got["events"]], ["review.registered"])
        e = got["events"][0]
        self.assertEqual((e["session"]["status"], e["session"]["id"]), ("known", "S-1"))
        self.assertEqual(e["question"], "harness:post_review:489@" + "a" * 40)
        self.assertEqual(e["details"]["author"], "rkot1")
        self.assertTrue(got["complete"])

    def test_every_outcome_stays_reachable_after_the_review_is_done(self):
        self.register()
        records = json.loads(self.history.read_text())
        records[0].update(state="accepted", confirmed=True, review_id=5, updated_at=records[0]["registered_at"] + 5)
        self.history.write_text(json.dumps(records))
        got = self.show("review", 489)
        self.assertEqual([e["kind"] for e in got["events"]], ["review.registered", "review.accepted"])
        self.assertEqual(got["events"][1]["details"]["confirmed"], True)

    def test_a_superseded_draft_and_its_replacement_are_both_listed_in_order(self):
        self.register(sha="a" * 40, name="one")
        time.sleep(0.01)
        self.register(sha="b" * 40, name="two", session=None)
        got = self.show("review", 489)
        self.assertEqual([e["kind"] for e in got["events"]],
                         ["review.registered", "review.superseded", "review.registered"])
        self.assertEqual([e["session"]["status"] for e in got["events"] if e["kind"] == "review.registered"],
                         ["known", "missing"])
        self.assertIn("session_missing", [i["reason"] for i in got["incomplete"]])
        self.assertFalse(got["complete"])

    def test_two_drafts_are_two_separate_questions(self):
        self.register(sha="a" * 40, name="one")
        self.register(sha="b" * 40, name="two")
        a = self.show("review", 489, question="harness:post_review:489@" + "a" * 40)
        b = self.show("review", 489, question="harness:post_review:489@" + "b" * 40)
        self.assertEqual({e["details"]["sha"] for e in a["events"][:1]}, {"a" * 40})
        self.assertEqual({e["details"]["sha"] for e in b["events"][:1]}, {"b" * 40})
        self.assertTrue(set(a["focus"]["events"]).isdisjoint(b["focus"]["events"]))

    def test_a_pr_of_another_repository_or_no_record_is_an_unknown_subject(self):
        self.register()
        self.assertEqual(self.show("review", 7)["error"], "unknown_subject")
        other = Path(tempfile.mkdtemp())
        self.project = SimpleNamespace(name="p", key="P", repo=str(other))
        self.assertEqual(self.show("review", 489)["error"], "unknown_subject")

    def test_a_missing_or_unreadable_history_file_is_a_named_gap(self):
        got = self.show("review", 489)
        self.assertEqual((got["ok"], got["events"], got["complete"]), (True, [], False))
        self.assertEqual(got["incomplete"], [{"source": "review_history:history.json", "reason": "missing"}])
        self.history.write_text("{not json")
        self.assertEqual(self.show("review", 489)["incomplete"][0]["reason"], "unreadable")

    def test_untrusted_text_loses_control_characters_and_is_capped(self):
        self.register()
        records = json.loads(self.history.read_text())
        records[0].update(title="\x1b[31m<script>alert(1)</script>\u202e", summary="x" * 5000, state="refused",
                          error="bad\x00\x07 news", updated_at=records[0]["registered_at"] + 1)
        self.history.write_text(json.dumps(records))
        got = self.show("review", 489)
        text = json.dumps(got, ensure_ascii=False)
        for bad in ("\x1b", "\u202e", "\x00", "\x07"):
            self.assertNotIn(bad, text)
        self.assertEqual(got["events"][0]["details"]["title"], "[31m<script>alert(1)</script>")  # text, never markup
        self.assertEqual(len(got["events"][0]["details"]["summary"]), history_view.TEXT_CAP + 1)
        self.assertEqual(got["events"][1]["details"]["error"], "bad news")

    def test_viewing_writes_nothing(self):
        self.register()
        before = self.snapshot()
        with mock.patch("subprocess.run") as sub, mock.patch("subprocess.Popen") as popen:
            self.show("review", 489)
        self.assertEqual(self.snapshot(), before)
        sub.assert_not_called()
        popen.assert_not_called()


class Command(Case):
    def run_cli(self, machine, **fields):
        args = SimpleNamespace(command="history", kind="task", project="p", ref=7, after=None, limit=None,
                               question=None, json=True, config="/x/machine.toml", **fields)
        out = io.StringIO()
        with mock.patch.object(cli, "state_dir_of", return_value=self.dir), \
                mock.patch.object(cli, "REVIEW_DRAFTS", self.dir / "pending.json"), redirect_stdout(out):
            code = cli.run_history_command(args, machine)
        return code, json.loads(out.getvalue())

    def test_the_command_prints_a_page_as_json(self):
        project = config.Project(name="p", repo=str(self.repo), key="P", delivery="local")
        self.put(card_run(tasks=["t_a"]))
        board = Board(shown("t_a", [run(90, "codex", "blocked", 100, 150)], [admitted(90, 101, "S-90"), event("blocked", 90, 150)]))
        with mock.patch.object(kanban_run, "board_tasks", board):
            code, printed = self.run_cli(config.Machine({}, {}, None, {"p": project}))
        self.assertEqual((code, printed["ok"], printed["subject"]), (0, True, {"project": "p", "ref": 7}))

    def test_a_project_the_machine_does_not_have_is_unauthorised(self):
        project = config.Project(name="p", repo=str(self.repo), key="P", delivery="local")
        code, printed = self.run_cli(config.Machine({}, {}, None, {"q": project}))
        self.assertEqual((code, printed["ok"], printed["error"]), (0, False, "unauthorised_subject"))
        self.assertNotIn(str(self.repo), json.dumps(printed))


if __name__ == "__main__":
    unittest.main()
