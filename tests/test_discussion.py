"""The discussion draft of an orchestrator: which profile it opens on and what starter it offers for a task or a
colleague PR review. It is read-only: no message is sent, no run or board file is written, no history is copied."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import discussion, kanban_run  # noqa: E402
from singlepane.settings import config  # noqa: E402
from test_history_view import Case, Reviews  # noqa: E402
from test_task_history import Board, admitted, card_run, event, run, shown  # noqa: E402


class Task(Case):
    """A card whose history has no orchestrator in it: one worker run, blocked with a private reason."""

    def setUp(self):
        super().setUp()
        self.put(card_run(tasks=["t_a"]))
        self.board = Board(shown("t_a", [run(10, "codex", "blocked", 100, 150)],
                                 [admitted(10, 101, "S-0"), event("blocked", 10, 150, reason="private reason")]))

    def draft(self, kind="task", ref=7, *, profile=None, machine=None, board="own"):
        project = SimpleNamespace(name="p", key="P", repo=str(self.repo), discussion_profile=profile)
        return discussion.draft(kind, project, ref, machine_profile=machine, state_dir=self.dir, review_file=self.history,
                                board=self.board if board == "own" else board)

    def test_the_project_profile_wins_and_the_machine_default_is_the_fallback(self):
        got = self.draft(profile="lead", machine="fallback")
        self.assertEqual((got["ok"], got["profile"], got["source"]), (True, "lead", "project"))
        got = self.draft(machine="fallback")
        self.assertEqual((got["ok"], got["profile"], got["source"]), (True, "fallback", "machine"))

    def test_a_subject_with_no_orchestrator_in_its_history_still_gets_a_draft(self):
        got = self.draft(profile="lead")
        self.assertEqual(got["subject"], {"project": "p", "ref": 7})
        self.assertIn("P-7", got["starter"])
        self.assertIn("p", got["starter"])

    def test_no_profile_anywhere_says_why_and_names_no_fallback(self):
        got = self.draft()
        self.assertEqual((got["ok"], got["error"]), (False, "no_profile"))
        self.assertIn("discussion_profile", got["detail"])
        self.assertNotIn("starter", got)
        self.assertNotIn("profile", got)

    def test_an_unknown_subject_or_kind_is_refused_before_a_profile_is_offered(self):
        self.assertEqual(self.draft(ref=99, profile="lead", board=Board(shown("t_a", [], [])))["error"], "unknown_subject")
        self.assertEqual(self.draft(kind="chat", profile="lead")["error"], "unknown_kind")

    def test_a_profile_name_that_is_not_a_plain_name_is_refused(self):
        for bad in ("a b", "x;rm", "../x", "", "a" * 70, 5):
            with self.subTest(profile=bad):
                self.assertEqual(self.draft(profile=bad)["error"], "bad_profile")

    def test_the_starter_is_short_and_copies_nothing_from_the_history(self):
        got = self.draft(profile="lead")
        self.assertLessEqual(len(got["starter"]), 300)
        self.assertNotIn("private", json.dumps(got))
        self.assertNotIn("S-0", json.dumps(got))

    def test_the_draft_sends_nothing_and_writes_nothing(self):
        before = self.snapshot()
        with mock.patch("subprocess.run") as sub, mock.patch("subprocess.Popen") as popen:
            self.draft(profile="lead")
            self.draft()
            self.draft(profile="lead", ref=99, board=Board(shown("t_a", [], [])))
        self.assertEqual(self.snapshot(), before)
        sub.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(self.board.asked, [["t_a"]] * 2)   # the board is only asked to show


class Review(Reviews):
    def test_a_colleague_review_with_no_orchestrator_gets_a_draft_naming_the_pr(self):
        self.register()
        project = SimpleNamespace(name="p", key="P", repo=str(self.repo), discussion_profile=None)
        before = self.snapshot()
        got = discussion.draft("review", project, 489, machine_profile="lead", state_dir=self.dir, review_file=self.history)
        self.assertEqual((got["ok"], got["profile"], got["source"]), (True, "lead", "machine"))
        self.assertIn("489", got["starter"])
        self.assertNotIn("rkot1", json.dumps(got))   # the draft's author and title stay in the history
        self.assertEqual(self.snapshot(), before)


class Command(Case):
    def run_cli(self, machine, kind="task"):
        args = SimpleNamespace(command="discussion", kind=kind, project="p", ref=7, json=True, config="/x/machine.toml")
        out = io.StringIO()
        with mock.patch.object(cli, "state_dir_of", return_value=self.dir), \
                mock.patch.object(cli, "REVIEW_DRAFTS", self.dir / "pending.json"), redirect_stdout(out):
            code = cli.run_discussion_command(args, machine)
        return code, json.loads(out.getvalue())

    def test_the_command_prints_the_draft_as_json_with_the_machine_default(self):
        project = config.Project(name="p", repo=str(self.repo), key="P", delivery="local")
        self.put(card_run(tasks=["t_a"]))
        board = Board(shown("t_a", [run(90, "codex", "blocked", 100, 150)], [admitted(90, 101, "S-90"), event("blocked", 90, 150)]))
        machine = config.Machine({}, {}, None, {"p": project}, discussion_profile="lead")
        with mock.patch.object(kanban_run, "board_tasks", board):
            code, printed = self.run_cli(machine)
        self.assertEqual((code, printed["ok"], printed["profile"], printed["source"]), (0, True, "lead", "machine"))

    def test_a_project_the_machine_does_not_have_is_unauthorised_and_leaks_no_path(self):
        project = config.Project(name="p", repo=str(self.repo), key="P", delivery="local")
        code, printed = self.run_cli(config.Machine({}, {}, None, {"q": project}, discussion_profile="lead"))
        self.assertEqual((code, printed["ok"], printed["error"]), (0, False, "unauthorised_subject"))
        self.assertNotIn(str(self.repo), json.dumps(printed))


if __name__ == "__main__":
    unittest.main()
