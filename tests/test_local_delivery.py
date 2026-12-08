#!/usr/bin/env python3
"""The local delivery strategy (`delivery = "local"`): one allowed single card without a live step is claimed once,
worked on the board and, after the project check, merged `--no-ff` into the local target branch under
`integration.lock`. The Git remote is never touched; a failed write of the status after the merge is finished by the
next pass without a second merge; nothing turns a failure into READY or DONE.

Real Git repositories in a temporary directory, the Hermes board and the tracker's handoff port are fakes."""
import dataclasses
import fcntl
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import CONFIG_REPO
from singlepane.core import qa_role, delivery, handoff, kanban_run, local_delivery, planning, run_steps  # noqa: E402
from singlepane import cli  # noqa: E402
from singlepane.settings import config  # noqa: E402
from singlepane.settings.config import Project  # noqa: E402
from test_qa_role import RESOURCES, SCOPE, POLICY, Board as QaBoard, Server as AllocationServer  # noqa: E402
from test_kanban_run import FAKE_HERMES, ID, git, plain_graph  # noqa: E402

REFERENCE = "ACME-TRACKER-HARNESS.7 #7"
CARD = "## Problem\nX is slow.\n\n## Intended result\nX is fast."


class FakeHandoff:
    """The tracker side of the strategy as the port promises it (handoff.py)."""

    def __init__(self):
        self.cards = {7: dict(title="Make X fast", reference=REFERENCE, open=True, live=False, holder=None,
                              takeable=True, settled=False)}
        self.claims, self.finished, self.released = [], [], []
        self.finish_fails = 0
        self.settled_as = []             # (number, status) a live card was given by the strategy

    def look(self, number):
        return handoff.Look(number, **self.cards[number])

    def claim(self, number, executor):
        card = self.cards[number]
        if card["holder"] not in (None, executor):
            raise handoff.Claimed(f"#{number} taken: {card['holder']}", card["holder"])
        if card["holder"] is None:
            self.claims.append((number, executor))
        card.update(holder=executor, takeable=False)

    def release(self, number, executor):
        self.released.append((number, executor))
        self.cards[number].update(holder=None, takeable=True)

    def settle(self, number, status, executor, hold=False):
        self.settled_as.append((number, status))
        self.cards[number].update(settled=status == "merged", open=status != "merged",
                                  holder=executor if hold else None)

    def finish(self, number, executor):
        if self.finish_fails:
            self.finish_fails -= 1
            raise handoff.SettlePending(f"#{number}: status step failed, repeat the call")
        if not self.cards[number]["settled"]:
            self.finished.append((number, executor))
        self.cards[number].update(settled=True, open=False, holder=None)


class FakeTracker:
    def __init__(self, port):
        self.port = port

    def issue(self, number):
        card = self.port.cards[number]
        return {"number": number, "title": f"ACME-TRACKER-HARNESS.7 — {card['title']}", "body": CARD, "state": "open"}

    def handoff_port(self, project):
        return self.port

    def set_status(self, number, slug):
        raise AssertionError("a local delivery moved a card by the flat column events")

    def url(self, number):
        return f"https://tracker/t/{number}"


class NoPort:
    """A tracker client without a handoff port."""

    def issue(self, number):
        return {"number": number, "title": "t", "body": CARD, "state": "open"}


class Step:
    """The step `qa`: `(head, stage) -> Verdict | None`."""

    def __init__(self):
        self.calls, self.answers, self.raises = [], {}, []

    def __call__(self, head, stage):
        self.calls.append((head, stage))
        if self.raises:
            raise self.raises.pop(0)
        return self.answers.get((head, stage))

    def says(self, head, stage, outcome="pass", evidence="screens"):
        self.answers[(head, stage)] = qa_role.Verdict(head, stage, outcome, evidence)


class LocalCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-local-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.origin = self.dir / "origin.git"
        git(self.dir, "init", "-q", "--bare", "-b", "master", str(self.origin))
        self.repo = self.dir / "repo"
        git(self.dir, "clone", "-q", str(self.origin), str(self.repo))
        (self.repo / "x.py").write_text("x = 1\nline = 1\n")
        (self.repo / "AGENTS.md").write_text("Project rules\n")
        (self.repo / ".git" / "info" / "exclude").write_text("/AGENTS.md\n/docs/agents\n/.worktrees\nprepared.flag\nok.flag\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "master")
        hooks = self.dir / "hooks"
        hooks.mkdir()
        hook = hooks / "commit-msg"      # a stand-in of .githooks/commit-msg: attribution lines are refused
        hook.write_text("#!/bin/sh\ngrep -Eiq 'co-authored-by|FORBIDDEN' \"$1\" && exit 1\nexit 0\n")
        hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
        git(self.repo, "config", "core.hooksPath", str(hooks))
        fake = self.dir / "hermes"
        fake.write_text(f"#!{sys.executable}\n{FAKE_HERMES}")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.board, self.log = self.dir / "board.json", self.dir / "kanban.log"
        for key, value in (("HARNESS_HERMES", str(fake)), ("FAKE_BOARD", str(self.board)),
                           ("FAKE_KANBAN_LOG", str(self.log))):
            os.environ[key] = value
            self.addCleanup(os.environ.pop, key, None)
        self.state_dir = self.dir / "state"
        self.project = Project(name="p", repo=str(self.repo), key="acme", target="master", delivery="local",
                               prepare="touch prepared.flag", verify="test -f ok.flag",
                               identity="anon <anon@localhost>", utc=True, roles=plain_graph(with_qa=True))
        self.port = FakeHandoff()
        self.tracker = FakeTracker(self.port)
        self.sent = []
        self.asked, self.answer = [], "wait"
        self.step = Step()
        self.origin_refs = self.refs(self.origin)

    # ---- helpers

    def refs(self, repo):
        return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")

    def start(self, number=7):
        return kanban_run.start(self.project, number, self.state_dir, self.tracker, worker="w", reviewer="r")

    def board_set(self, task_id, status):
        tasks = json.loads(self.board.read_text())
        tasks[task_id].update(task={**tasks[task_id]["task"], "id": task_id, "status": status}, runs=[], events=[])
        self.board.write_text(json.dumps(tasks))

    def commit(self, s, text="x = 2\nline = 1\n", message=None):
        tree = Path(s["worktree"])
        (tree / "x.py").write_text(text)
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "--no-verify", "-m", message or f"perf(x): make x fast\n\nTask: {REFERENCE}")
        (tree / "ok.flag").write_text("")

    def no_pr(self, **_):
        raise AssertionError("a local delivery opened a pull request")

    def deliver(self, run_id="acme-7"):
        return kanban_run.deliver(self.project, self.state_dir, run_id, self.tracker, self.sent.append,
                                  open_pr=self.no_pr, gate=self.gate, qa=self.check_for)

    def gate(self, project, action, subject, *, title, question, link=None):
        self.asked.append((action, subject))
        return self.answer

    def check_for(self, project, state_dir, s):
        return self.step

    def run_state(self):
        return kanban_run.load(self.state_dir, "acme-7")

    def finish_work(self, **kw):
        s = self.start()
        self.commit(s, **kw)
        self.board_set(s["tasks"][-1], "done")
        return s

    def merges(self):
        return git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()

    def created(self):
        return [json.loads(line) for line in self.log.read_text().splitlines() if '"create"' in line]

    def body_of(self, create):
        return create[create.index("--body") + 1]

    def assert_remote_untouched(self):
        self.assertEqual(self.refs(self.origin), self.origin_refs)
        self.assertEqual(git(self.repo, "rev-parse", "origin/master"), self.origin_refs.split()[1])


class Merge(LocalCase):
    def test_finished_work_changes_only_the_local_master(self):
        s = self.finish_work()
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.assertEqual(self.deliver(), "MERGED")
        merge = self.merges()[0]
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", merge), "Merge ACME-TRACKER-HARNESS.7 #7: Make X fast")
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), head)
        self.assertEqual(git(self.repo, "rev-parse", "master"), merge)
        self.assertEqual(self.port.finished, [(7, "harness:acme-7")])
        self.assert_remote_untouched()
        self.assertEqual(self.run_state()["merged"], merge)
        self.assertTrue(any("master" in text for text in self.sent))

    def test_the_title_shows_merging_while_the_local_merge_runs(self):
        self.addCleanup(setattr, kanban_run, "STEP_HOOK", kanban_run.STEP_HOOK)
        kanban_run.STEP_HOOK = run_steps.sync_title
        title = lambda: json.loads(self.board.read_text())["t_1"]["task"]["title"]
        s = self.finish_work()
        bare, seen, merge = title(), [], local_delivery.merge_locked

        def watched(*args, **kw):
            seen.append(title())          # the board as the merge sees it
            return merge(*args, **kw)
        with mock.patch.object(local_delivery, "merge_locked", watched):
            self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(seen, [f"[merging] {bare}"])
        self.assertEqual(title(), bare)
        stored = json.loads((kanban_run.runs_dir(self.state_dir) / f"{s['id']}.json").read_text())
        self.assertEqual(stored["step"]["name"], "run_end")

    def test_a_remote_that_cannot_be_reached_changes_nothing(self):
        git(self.repo, "remote", "set-url", "origin", str(self.dir / "nowhere.git"))
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(len(self.merges()), 1)

    def test_a_failing_project_check_goes_back_to_the_worker_and_merges_nothing(self):
        s = self.finish_work()
        (Path(s["worktree"]) / "ok.flag").unlink()
        before = git(self.repo, "rev-parse", "master")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(git(self.repo, "rev-parse", "master"), before)
        self.assertEqual(self.port.finished, [])

    def test_a_run_that_is_not_done_on_the_board_merges_nothing(self):
        s = self.start()
        self.commit(s)
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.merges(), [])

    def test_a_comment_that_arrives_before_the_local_merge_stops_it(self):
        from singlepane.core.items import Store
        self.finish_work()
        reads = []

        def arrives(project, state_dir, s):          # the first read is the gate of the tick, the second the merge's own
            reads.append(1)
            if len(reads) == 2:
                Store(state_dir).collect("run:acme-7", [dict(id="decision:t_9:1", subject="run:acme-7", source="decision",
                                                             ref="board:t_9", thread=None, author="owner",
                                                             text="Owner decision: wait", created_at="now")])
        before = git(self.repo, "rev-parse", "master")
        with mock.patch.object(kanban_run, "recollect", side_effect=arrives):
            self.assertEqual(self.deliver(), "ITEMS_OPEN")
        self.assertEqual((git(self.repo, "rev-parse", "master"), self.port.finished, self.run_state()["fixes"]),
                         (before, [], 0))


class Empty(LocalCase):
    def test_a_run_with_no_commit_of_its_own_is_never_taken_for_merged(self):
        s = self.start()
        self.board_set(s["tasks"][-1], "done")
        self.assertEqual(self.deliver(), "NO_CHANGES")
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.port.finished, [])


class Crash(LocalCase):
    def test_a_status_write_that_fails_after_the_merge_is_finished_without_a_second_merge(self):
        self.finish_work()
        self.port.finish_fails = 1
        self.assertEqual(self.deliver(), "STATUS_PENDING")
        merge = self.merges()
        self.assertEqual(len(merge), 1)
        self.assertEqual(self.port.finished, [])
        self.assertEqual(self.port.released, [])          # a failure is never turned back into READY
        self.assertFalse(self.port.cards[7]["settled"])
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(self.merges(), merge)
        self.assertEqual(self.port.finished, [(7, "harness:acme-7")])
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(self.port.finished, [(7, "harness:acme-7")])

    def test_a_crash_between_the_merge_and_the_record_is_settled_from_git(self):
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        merge = self.merges()
        self.port.cards[7].update(settled=False, open=True, holder="harness:acme-7")
        self.port.finished.clear()
        lost = self.run_state()                 # the state as it was before the merge was recorded
        for key in ("merged", "merged_head"):
            lost.pop(key, None)
        lost["phase"] = "RUNNING"
        kanban_run.save(self.state_dir, lost)
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(self.merges(), merge)
        self.assertEqual(self.run_state()["merged"], merge[0])
        self.assertEqual(self.port.finished, [(7, "harness:acme-7")])
        self.assert_remote_untouched()

    def test_a_pass_that_cannot_read_the_card_changes_nothing(self):
        self.finish_work()

        def down(number):
            raise handoff.HandoffError("tracker down")
        self.port.look = down
        with self.assertRaises(handoff.HandoffError):
            self.deliver()
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.run_state()["phase"], "RUNNING")


class Start(LocalCase):
    def test_start_claims_the_card_before_any_work_and_names_the_trailer(self):
        s = self.start()
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
        self.assertTrue(Path(s["worktree"]).is_dir())
        body = self.body_of(self.created()[0])
        self.assertIn(f"Task: {REFERENCE}", body)
        self.assertIn("Never push", body)
        self.assertEqual(s["phase"], "RUNNING")

    def test_a_card_held_by_another_executor_is_not_taken(self):
        self.port.cards[7].update(holder="hermes:other", takeable=False)
        with self.assertRaisesRegex(kanban_run.KanbanError, "hermes:other"):
            self.start()
        self.assertFalse((self.repo / ".worktrees" / "acme-7").exists())
        self.assertFalse(self.log.exists())
        self.assertEqual(self.port.claims, [])
        self.assertFalse((self.state_dir / "kanban" / "acme-7.json").exists())

    def test_losing_the_claim_race_to_a_task_session_leaves_no_run(self):
        real = self.port.claim

        def lost(number, executor):          # /task wrote its marker between the look and the claim
            self.port.cards[number].update(holder="hermes:task", takeable=False)
            real(number, executor)
        self.port.claim = lost
        with self.assertRaises(kanban_run.KanbanError):
            self.start()
        self.assertFalse((self.repo / ".worktrees" / "acme-7").exists())
        self.assertFalse(self.log.exists())
        self.assertFalse((self.state_dir / "kanban" / "acme-7.json").exists())

    def test_two_starts_at_once_make_one_run_and_one_claim(self):
        results = []

        def go():
            try:
                results.append(self.start())
            except kanban_run.KanbanError as error:
                results.append(error)
        threads = [threading.Thread(target=go) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(type(r).__name__ for r in results), ["KanbanError", "dict"])
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
        self.assertEqual(len(self.created()), 1)

    def test_a_card_with_a_live_step_is_taken_like_any_other_its_live_check_is_a_step_of_the_harness(self):
        self.port.cards[7].update(live=True)
        s = self.start()
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
        self.assertTrue((self.repo / ".worktrees" / "acme-7").exists())
        self.assertEqual(s["phase"], "RUNNING")

    def test_a_closed_card_and_a_card_that_is_not_takeable_are_not_started(self):
        self.port.cards[7].update(takeable=False)
        with self.assertRaises(kanban_run.KanbanError):
            self.start()
        self.port.cards[7].update(open=False)
        with self.assertRaises(kanban_run.KanbanError):
            self.start()
        self.assertEqual(self.port.claims, [])

    def test_a_stack_is_refused_and_nothing_is_fetched(self):
        with self.assertRaisesRegex(kanban_run.KanbanError, "stack"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r", on_prs=[3])
        self.assertEqual(self.port.claims, [])

    def test_a_tracker_without_a_handoff_port_cannot_run_local_delivery(self):
        with self.assertRaisesRegex(kanban_run.KanbanError, "handoff port"):
            kanban_run.start(self.project, 7, self.state_dir, NoPort(), worker="w", reviewer="r")
        self.assertFalse((self.repo / ".worktrees" / "acme-7").exists())

    def test_a_worktree_that_cannot_be_made_gives_the_claim_back_to_the_pool(self):
        git(self.repo, "branch", "feat/acme-7/acme-tracker-harness-7-make-x-fast")      # the branch is taken: worktree add fails
        with self.assertRaises(subprocess.CalledProcessError):
            self.start()
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])
        self.assertFalse((self.state_dir / "kanban" / "acme-7.json").exists())


class FailedStart(LocalCase):
    def test_a_failed_prepare_gives_the_claim_back_and_keeps_the_run_for_the_owner(self):
        self.project = Project(**{**self.project.__dict__, "prepare": "exit 3"})
        with self.assertRaisesRegex(kanban_run.KanbanError, "prepare failed"):
            self.start()
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])
        self.assertEqual(self.run_state()["phase"], "PREPARE_FAILED")
        self.assertTrue((self.repo / ".worktrees" / "acme-7").is_dir())
        self.assertFalse(self.log.exists())

    def test_a_start_that_fails_after_the_worktree_removes_it_and_the_branch(self):
        real = kanban_run.save

        def fail(state_dir, s):
            raise OSError("disk full")
        with mock.patch.object(kanban_run, "save", fail), self.assertRaises(OSError):
            self.start()
        self.assertFalse((self.repo / ".worktrees" / "acme-7").exists())
        self.assertEqual(git(self.repo, "branch", "--list", "feat/*"), "")
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])
        self.assertIs(kanban_run.save, real)

    def test_a_start_that_fails_never_removes_a_worktree_it_did_not_make(self):
        other = self.repo / ".worktrees" / "acme-8"          # another start's worktree, made while this one runs
        leftover = self.repo / ".worktrees" / "acme-7"       # a worktree at this run's path that was there before
        git(self.repo, "worktree", "add", "-q", "-b", "feat/leftover", str(leftover), "master")
        real = kanban_run.make_run

        def fails_after_a_neighbour_appeared(*args, **kw):
            git(self.repo, "worktree", "add", "-q", "-b", "feat/acme-8/other", str(other), "master")
            return real(*args, **kw)           # worktree add fails here: the path of this run is taken
        with mock.patch.object(kanban_run, "make_run", fails_after_a_neighbour_appeared), \
                self.assertRaises(subprocess.CalledProcessError):
            self.start()
        self.assertTrue(other.is_dir())
        self.assertTrue(leftover.is_dir())
        self.assertIn("feat/leftover", git(self.repo, "branch", "--list", "feat/*"))
        self.assertIn("feat/acme-8/other", git(self.repo, "branch", "--list", "feat/*"))
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])       # the claim still goes back

    def test_an_outside_worktree_add_that_won_this_runs_path_is_not_removed(self):
        contender = self.repo / ".worktrees" / "acme-7"
        real = kanban_run.make_run

        def outside_wins_the_path(*args, **kw):       # after any snapshot, before this start's own `worktree add`
            git(self.repo, "worktree", "add", "-q", "-b", "feat/outside", str(contender), "master")
            return real(*args, **kw)
        with mock.patch.object(kanban_run, "make_run", outside_wins_the_path), \
                self.assertRaises(subprocess.CalledProcessError):
            self.start()
        self.assertTrue(contender.is_dir())
        self.assertIn("feat/outside", git(self.repo, "branch", "--list", "feat/*"))
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])

    def test_a_worktree_re_made_at_our_path_after_our_add_is_not_removed(self):
        mine = self.repo / ".worktrees" / "acme-7"
        real = kanban_run.save

        def outside_swaps_it_then_save_fails(state_dir, s):
            git(self.repo, "worktree", "remove", "--force", str(mine))
            git(self.repo, "worktree", "add", "-q", "-B", s["branch"], str(mine), "master")   # same path, same branch name
            raise OSError("disk full")
        with mock.patch.object(kanban_run, "save", outside_swaps_it_then_save_fails), self.assertRaises(OSError):
            self.start()
        self.assertTrue(mine.is_dir())
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])
        self.assertIs(kanban_run.save, real)

    def test_a_worktree_whose_git_file_changed_after_our_add_is_left_for_the_owner(self):
        mine = self.repo / ".worktrees" / "acme-7"
        stamp = []

        def touched_then_save_fails(state_dir, s):
            os.chmod(mine / ".git", 0o600)             # any change of the file's metadata: the stamp no longer matches
            stamp.append(1)
            raise OSError("disk full")
        with mock.patch.object(kanban_run, "save", touched_then_save_fails), self.assertRaises(OSError):
            self.start()
        self.assertTrue(mine.is_dir())                 # fails safe: left behind, never removed on a guess
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])

    def test_a_repository_given_by_a_symlink_is_cleaned_after_a_failed_start_all_the_same(self):
        link = self.dir / "link"
        link.symlink_to(self.repo)
        self.project = Project(**{**self.project.__dict__, "repo": str(link)})
        def fail(state_dir, s):
            raise OSError("disk full")
        with mock.patch.object(kanban_run, "save", fail), self.assertRaises(OSError):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")
        self.assertFalse((self.repo / ".worktrees" / "acme-7").exists())       # made through the link, removed
        self.assertEqual(git(self.repo, "branch", "--list", "feat/*"), "")
        self.assertEqual(self.port.released, [(7, "harness:acme-7")])

    def test_a_claim_that_cannot_be_given_back_is_said(self):
        git(self.repo, "branch", "feat/acme-7/acme-tracker-harness-7-make-x-fast")
        self.port.release = mock.Mock(side_effect=handoff.HandoffError("tracker down"))
        with self.assertRaisesRegex(kanban_run.KanbanError, "release it by hand"):
            self.start()


class Guards(LocalCase):
    def test_a_dirty_main_tree_waits_and_the_next_pass_merges(self):
        self.finish_work()
        (self.repo / "stray.txt").write_text("mine")
        before = git(self.repo, "rev-parse", "master")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(git(self.repo, "rev-parse", "master"), before)
        self.assertEqual(self.port.finished, [])
        self.assertEqual(len(self.sent), 1)               # the owner hears it once
        (self.repo / "stray.txt").unlink()
        self.assertEqual(self.deliver(), "MERGED")

    def test_a_main_tree_on_another_branch_waits(self):
        self.finish_work()
        git(self.repo, "checkout", "-q", "-b", "elsewhere")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.merges(), [])
        git(self.repo, "checkout", "-q", "master")
        self.assertEqual(self.deliver(), "MERGED")

    def test_the_integration_lock_is_waited_for_and_nothing_merges_without_it(self):
        self.finish_work()
        common = git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        with open(Path(common) / "integration.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with mock.patch.object(local_delivery, "LOCK_WAIT", 0.3):
                self.assertEqual(self.deliver(), "RUNNING")       # another integration holds the lock
            self.assertEqual(self.merges(), [])
        self.assertEqual(self.deliver(), "MERGED")

    def test_a_card_that_gained_a_live_step_is_not_merged_without_the_owner_s_yes_and_is_not_finished_as_merged(self):
        self.finish_work()
        self.port.cards[7].update(live=True)
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.merges(), [])
        self.assertEqual((self.port.finished, self.port.released), ([], []))
        self.assertEqual(self.port.settled_as, [])

    def test_a_card_someone_else_holds_now_is_not_merged(self):
        self.finish_work()
        self.port.cards[7].update(holder="hermes:task")
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.port.finished, [])

    def test_the_head_that_was_checked_is_the_head_that_is_merged(self):
        s = self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        merge = self.merges()[0]
        self.assertEqual(self.run_state()["verified"], git(s["worktree"], "rev-parse", "HEAD"))
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), self.run_state()["verified"])

    def test_a_card_released_while_the_check_ran_is_not_merged(self):
        self.finish_work()

        def released_meanwhile(*args, **kw):      # the project check took long: the card moved under the run
            self.port.cards[7].update(holder="hermes:task")
        with mock.patch.object(local_delivery, "precheck", side_effect=lambda *a, **k: released_meanwhile()):
            self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.port.finished, [])

    def test_a_wait_that_comes_again_after_a_conflict_is_told_again(self):
        self.finish_work()
        (self.repo / "stray.txt").write_text("mine")
        self.deliver()
        self.assertEqual(len(self.sent), 1)
        (self.repo / "stray.txt").unlink()
        (self.repo / "x.py").write_text("x = 3\nline = 1\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "other work")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertNotIn("waiting", self.run_state())


class WorktreeStatus(LocalCase):
    def setUp(self):
        super().setUp()
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.write_text(exclude.read_text().replace("/.worktrees\n", ""))
        tracked = self.repo / ".worktrees" / "tracked"
        tracked.parent.mkdir()
        tracked.write_text("tracked")
        git(self.repo, "add", ".worktrees/tracked")
        git(self.repo, *ID, "commit", "-q", "-m", "track a file in the folder")
        self.tree = self.repo / ".worktrees" / "task with space"
        git(self.repo, "worktree", "add", "-q", "-b", "task/space", str(self.tree), "master")
        (self.tree / 'extra "line\nbreak').write_text("untracked")
        (self.tree / "x.py").write_text("x = 2\nline = 1\n")
        git(self.tree, "add", "x.py")
        git(self.tree, *ID, "commit", "-q", "-m", "task")
        self.head = git(self.tree, "rev-parse", "HEAD")

    def merge(self):
        return local_delivery.merge_locked(self.project, {"target": "master"}, self.head, "title", "ref")

    def conflict(self):
        (self.repo / "x.py").write_text("x = 3\nline = 1\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "other")

    def test_registered_worktree_does_not_block_merge(self):
        self.assertEqual(self.merge()[0], "merged")

    def test_registered_worktree_does_not_mask_clean_abort(self):
        self.conflict()
        self.assertEqual(self.merge()[0], "conflict")

    def test_other_changes_block_before_merge(self):
        for name in ("outside", ".worktrees/stray", ".worktrees/task with space-sibling/file", "x.py", ".worktrees/tracked"):
            with self.subTest(path=name):
                path = self.repo / name
                original = path.read_text() if path.exists() else None
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("changed")
                self.assertEqual(self.merge()[0], "wait")
                if original is None:
                    path.unlink()
                else:
                    path.write_text(original)

    def test_other_changes_after_abort_are_reported(self):
        self.conflict()
        real = subprocess.run
        for name in ("outside", ".worktrees/stray", "x.py", ".worktrees/tracked"):
            with self.subTest(path=name):
                path = self.repo / name
                original = path.read_text() if path.exists() else None

                def dirty_after_abort(argv, *args, **kwargs):
                    result = real(argv, *args, **kwargs)
                    if argv[0] == "git" and argv[-2:] == ["merge", "--abort"]:
                        path.write_text("changed")
                    return result

                with mock.patch.object(subprocess, "run", side_effect=dirty_after_abort):
                    with self.assertRaisesRegex(kanban_run.KanbanError, "not as it was"):
                        self.merge()
                if original is None:
                    path.unlink()
                else:
                    path.write_text(original)


class Conflict(LocalCase):
    def move_master(self):
        (self.repo / "x.py").write_text("x = 3\nline = 1\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "other work")

    def test_a_conflict_aborts_cleanly_and_goes_back_to_the_task_branch(self):
        self.finish_work()
        self.move_master()
        master = git(self.repo, "rev-parse", "master")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(git(self.repo, "rev-parse", "master"), master)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(self.run_state()["fixes"], 1)
        body = self.body_of(self.created()[-1])
        self.assertIn("git merge master", body)
        self.assertIn(f"Task: {REFERENCE}", body)
        self.assertIn("x.py", body)
        self.assertEqual(self.port.finished, [])
        self.assertEqual(self.port.released, [])
        self.assert_remote_untouched()

    def test_after_the_resolution_the_check_runs_again_and_the_merge_follows(self):
        s = self.finish_work()
        self.move_master()
        self.deliver()
        tree = Path(s["worktree"])
        subprocess.run(["git", "-C", str(tree), *ID, "merge", "-q", "--no-edit", "master"], capture_output=True)
        (tree / "x.py").write_text("x = 3\nline = 2\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "--no-verify", "-m", f"Merge master\n\nTask: {REFERENCE}")
        self.board_set(self.run_state()["tasks"][-1], "done")
        checks = len(self.run_state()["verify"])
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(len(self.run_state()["verify"]), checks + 1)
        self.assertEqual(len(self.merges()), 1)

    def test_a_conflict_that_keeps_coming_ends_with_the_owner_not_with_a_merge(self):
        self.finish_work()
        self.move_master()
        for _ in range(self.project.workflow.limits.verify.max_fixes):
            self.assertEqual(self.deliver(), "VERIFY_FIX")
            self.board_set(self.run_state()["tasks"][-1], "done")
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertEqual(self.merges(), [])


class Messages(LocalCase):
    def done(self, message):
        s = self.start()
        self.commit(s, message=message)
        self.board_set(s["tasks"][-1], "done")

    def test_a_commit_without_the_task_line_goes_back_to_the_worker(self):
        self.done("perf(x): make x fast")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertIn(f"Task: {REFERENCE}", self.body_of(self.created()[-1]))
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.port.finished, [])

    def test_a_trailer_of_another_card_is_not_the_cards_trailer(self):
        self.done("perf(x): make x fast\n\nTask: ACME-OTHER.1 #99")
        self.assertEqual(self.deliver(), "VERIFY_FIX")

    def test_the_repository_hook_judges_every_commit_message(self):
        self.done(f"perf(x): make x fast\n\nTask: {REFERENCE}\nCo-Authored-By: a bot <b@c>")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.merges(), [])

    def test_a_hook_that_refuses_the_merge_message_stops_with_the_owner_and_leaves_a_clean_tree(self):
        self.port.cards[7]["title"] = "Make x FORBIDDEN"
        self.finish_work()
        before = git(self.repo, "rev-parse", "master")
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertEqual(git(self.repo, "rev-parse", "master"), before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(self.port.finished, [])
        self.assertEqual(self.port.released, [])


class Sweep(LocalCase):
    def sweep(self, **extra):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.no_pr, **extra)

    def test_a_sweep_delivers_a_local_project_without_gh_or_a_fetch(self):
        self.finish_work()

        def boom(*_a, **_k):
            raise AssertionError("a pull-request call from a local delivery")
        real = subprocess.run

        def guarded(argv, *a, **k):
            if argv[0] == "gh" or "fetch" in argv or "push" in argv:
                raise AssertionError(f"a remote call from a local delivery: {argv}")
            return real(argv, *a, **k)
        with mock.patch.object(subprocess, "run", guarded):
            changed = self.sweep(pr_view=boom, merge=boom, retarget=boom, is_ancestor=boom, latest_release=boom)
        self.assertEqual(changed, {"acme-7": "MERGED"})

    def test_a_sweep_finishes_a_pending_status(self):
        self.finish_work()
        self.port.finish_fails = 1
        self.assertEqual(self.sweep(), {"acme-7": "STATUS_PENDING"})
        self.assertEqual(self.sweep(), {"acme-7": "MERGED"})
        self.assertEqual(len(self.merges()), 1)


class Author(LocalCase):
    def test_the_merge_is_made_in_the_name_the_project_gives_as_its_commit_author(self):
        import dataclasses
        self.project = dataclasses.replace(self.project, identity="someone <else@x>", commit_author="bot <bot@localhost>")
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>", self.merges()[0]),
                         "bot <bot@localhost>|bot <bot@localhost>")

    def test_the_commit_author_wins_over_the_git_identity_of_the_environment(self):
        import dataclasses
        self.project = dataclasses.replace(self.project, commit_author="bot <bot@localhost>")
        self.finish_work()
        names = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
        with mock.patch.dict(os.environ, {name: "other@localhost" for name in names}):
            self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>", self.merges()[0]),
                         "bot <bot@localhost>|bot <bot@localhost>")

    def test_the_remote_of_the_project_is_empty_by_default_and_a_local_delivery_never_touches_one(self):
        self.assertEqual(self.project.remote, "")
        self.finish_work()
        self.deliver()
        self.assert_remote_untouched()


class LiveSingle(LocalCase):
    """A single card with a live step follows the runbook's table through the step `qa`, as a batch does."""

    def setUp(self):
        super().setUp()
        import dataclasses
        self.project = dataclasses.replace(self.project, deliveries={"server": ("server/",)})
        self.port.cards[7].update(live=True)

    def work(self, path="x.py", text="x = 2\nline = 1\n"):
        s = self.start()
        tree = Path(s["worktree"])
        (tree / path).parent.mkdir(exist_ok=True)
        (tree / path).write_text(text)
        git(tree, "add", path)
        git(tree, *ID, "commit", "-q", "--no-verify", "-m", f"perf(x): make x fast\n\nTask: {REFERENCE}")
        (tree / "ok.flag").write_text("")
        self.board_set(s["tasks"][-1], "done")
        return git(tree, "rev-parse", "HEAD")

    def test_a_delivery_path_means_the_check_before_the_merge_and_the_card_is_merged_after_it(self):
        head = self.work("server/app.py", "app = 1\n")
        master = git(self.repo, "rev-parse", "master")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual((self.step.calls, git(self.repo, "rev-parse", "master")), ([(head, "before")], master))
        self.assertIn("проверк", self.run_state()["waiting"])
        self.assertEqual((self.asked, self.port.settled_as, self.port.finished), ([], [], []))
        self.step.says(head, "before")
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual((self.port.settled_as, self.port.finished), ([], [(7, "harness:acme-7")]))

    def test_a_failed_check_goes_back_to_the_worker_and_merges_nothing(self):
        head = self.work("server/app.py", "app = 1\n")
        self.step.says(head, "before", "fail", "the door stays shut")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.merges(), [])
        self.assertIn("the door stays shut", self.body_of(self.created()[-1]))

    def test_a_change_of_master_in_a_delivery_path_after_the_check_voids_it_and_merges_nothing(self):
        head = self.work("server/app.py", "app = 1\n")
        self.deliver()
        self.step.says(head, "before")
        (self.repo / "server").mkdir(exist_ok=True)
        (self.repo / "server" / "other.py").write_text("other = 1\n")
        git(self.repo, "add", "server/other.py")
        git(self.repo, *ID, "commit", "-q", "-m", "other work")
        master = git(self.repo, "rev-parse", "master")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual((git(self.repo, "rev-parse", "master"), self.port.settled_as), (master, []))
        self.assertIn("server/other.py", self.body_of(self.created()[-1]))

    def test_an_allocation_that_is_not_closed_is_deleted_again_by_the_next_pass_and_the_card_goes_on(self):
        head = self.work("server/app.py", "app = 1\n")
        self.step.raises.append(qa_role.AllocationOpen("allocation a-1 is not closed: DELETE was refused (500)"))
        self.assertEqual(self.deliver(), "RUNNING")                       # not WAITING_OWNER: the sweep takes it again
        self.assertIn("a-1", self.run_state()["waiting"])
        self.assertEqual(self.merges(), [])
        self.step.says(head, "before")
        self.assertEqual(self.deliver(), "MERGED")

    def test_a_server_that_stays_down_is_asked_for_the_lease_in_every_pass_and_takes_no_result_through_the_real_check_and_the_card_goes_on(self):
        import dataclasses
        head = self.work("server/app.py", "app = 1\n")
        board, server = QaBoard(), AllocationServer()
        self.project = dataclasses.replace(self.project, stand={
            "adapter": "allocation_server", "url": "https://stand:9000", "policy": POLICY, "scope": SCOPE,
            "resources": RESOURCES})

        def real_check(project, state_dir, s):          # the real check: its heartbeat and its DELETE, in their order
            return qa_role.RoleQa(project, state_dir, s, role=local_delivery.qa_role_of(project), scenario="## Сценарий\n1. Зайти.", kanban=board.kanban,
                                         board_task=board.board_task, http=server, save=lambda r: kanban_run.save(state_dir, r),
                                         qa=lambda taken: "qa-profile")
        self.check_for = real_check
        self.assertEqual(self.deliver(), "RUNNING")                       # the Allocation is made, the QA works
        board.finish("t_1", verdict="pass", sha=head, evidence="seen")
        server.down = True                                                # the stand is gone when the QA is done
        for _ in range(3):
            server.calls.clear()
            self.assertEqual(self.deliver(), "RUNNING")                   # never WAITING_OWNER: the next pass tries again
            self.assertIn("a-1", self.run_state()["waiting"])
            self.assertIn(("POST", "allocations/a-1/heartbeat"), server.verbs())      # the lease is asked first ...
            self.assertNotIn("DELETE", [m for m, _ in server.verbs()])               # ... and a DELETE does not stand in for it
        self.assertEqual((self.merges(), self.port.settled_as, self.asked), ([], [], []))
        server.down = False
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual((server.alive, len(self.merges())), (set(), 1))

    def test_the_real_check_is_an_attempt_of_the_qa_and_its_step_until_it_answers(self):
        head = self.work("server/app.py", "app = 1\n")
        board, server = QaBoard(), AllocationServer()
        self.project = dataclasses.replace(self.project, stand={
            "adapter": "allocation_server", "url": "https://stand:9000", "policy": POLICY, "scope": SCOPE,
            "resources": RESOURCES})
        self.check_for = lambda project, state_dir, s: qa_role.RoleQa(
            project, state_dir, s, role=local_delivery.qa_role_of(project), scenario="## Сценарий\n1. Зайти.", kanban=board.kanban, board_task=board.board_task,
            http=server, save=lambda r: kanban_run.write(state_dir, r), qa=lambda taken: "qa-profile")
        self.assertEqual(self.deliver(), "RUNNING")
        run = self.run_state()
        qa = run["attempts"][-1]
        self.assertEqual((qa["role"], qa["board_task"], qa["state"], run["step"]["name"]), ("qa", "t_1", "running", "agent:qa"))
        board.finish("t_1", verdict="pass", sha=head, evidence="seen")
        self.assertEqual(self.deliver(), "MERGED")
        run = self.run_state()
        qa = run["attempts"][-1]
        self.assertEqual((qa["role"], qa["state"], qa["outcome"], bool(qa["ended_at"])), ("qa", "done", "pass", True))
        self.assertEqual(run["step"]["name"], "run_end")

    def test_a_result_for_another_head_merges_nothing(self):
        head = self.work("server/app.py", "app = 1\n")
        self.step.answers[(head, "before")] = qa_role.Verdict("0" * 40, "before", "pass", "x")
        self.deliver()
        self.assertEqual((self.merges(), self.port.settled_as), ([], []))

    def test_outside_the_delivery_paths_the_gate_comes_first_then_the_merge_then_the_check(self):
        head = self.work()
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual((self.merges(), self.port.settled_as, self.step.calls), ([], [], []))
        self.assertEqual(len(self.asked), 1)
        self.assertIn(head[:9], self.asked[0][1])
        self.answer = "go"
        self.assertEqual(self.deliver(), "STATUS_PENDING")             # merged, the check of the head is awaited
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual((self.port.settled_as, self.step.calls), ([], [(head, "after")]))
        self.step.says(head, "after")
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual((self.port.settled_as, self.port.finished), ([], [(7, "harness:acme-7")]))
        self.assertEqual(len(self.merges()), 1)

    def test_no_from_the_gate_ends_the_run_without_a_merge(self):
        self.work()
        self.answer = "stop"
        self.assertEqual(self.deliver(), "DECLINED")
        self.assertEqual(self.merges(), [])

    def test_a_card_without_a_live_step_is_merged_as_before_and_the_step_is_never_asked(self):
        self.port.cards[7].update(live=False)
        self.work()
        self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual((self.step.calls, self.asked, self.port.finished), ([], [], [(7, "harness:acme-7")]))


class Planner(unittest.TestCase):
    class Port:
        def access(self):
            return planning.Access(True)

        def card(self, number):
            return planning.Card(number, True, None, (), frozenset(), "t")

    def plan(self, delivery_name, *numbers):
        project = Project(name="p", repo="/r", key="acme", delivery=delivery_name)
        return planning.plan(self.Port(), [{"kind": "card", "number": n} for n in numbers], delivery.for_project(project))

    def test_a_card_with_a_live_step_is_ready_under_a_local_delivery_like_the_others(self):
        found = self.plan("local", 1, 2)
        self.assertEqual((found.ready, found.waiting), ([1, 2], {}))

    def test_other_deliveries_do_not_know_a_live_step(self):
        for name in ("push", "pr"):
            self.assertEqual(self.plan(name, 2).ready, [2])

    def test_local_is_an_acting_delivery_that_has_no_pull_requests(self):
        project = Project(name="p", repo="/r", key="acme", delivery="local")
        self.assertTrue(delivery.acts(project))
        self.assertFalse(delivery.uses_prs(project))
        self.assertTrue(delivery.uses_prs(Project(name="p", repo="/r", key="x", delivery="pr")))
        self.assertFalse(delivery.acts(Project(name="p", repo="/r", key="x", delivery="preview")))


class Surroundings(unittest.TestCase):
    """The machine-wide parts of a pass that read GitHub leave a local project out."""

    def machine(self):
        projects = {"loc": Project(name="loc", repo="/loc", key="loc", delivery="local"),
                    "pr": Project(name="pr", repo="/pr", key="pr", delivery="pr")}
        return config.Machine({}, {}, None, projects)

    def test_the_doctor_asks_for_the_github_login_only_for_a_pull_request_project(self):
        from singlepane.core import doctor
        projects = self.machine().projects
        names = lambda *keys: [check[0] for check in doctor.checks(config.Machine({}, {}, None, {k: projects[k] for k in keys}))]
        self.assertNotIn("GitHub login", names("loc"))
        self.assertIn("GitHub login", names("pr"))

    def test_the_watch_does_not_ask_github_about_a_local_project(self):
        from singlepane.adapters.github import watch
        asked = []
        with mock.patch.object(watch, "repo_slug", side_effect=lambda repo: asked.append(repo) or "o/r"):
            watch.urls(self.machine())
        self.assertEqual(asked, ["/pr"])


class Configuration(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-local-config-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.projects = self.dir / "projects"
        self.projects.mkdir()

    def load(self, machine_extra="", project_file=None, name="p"):
        if project_file is not None:
            (self.projects / f"{name}.toml").write_text(project_file, encoding="utf-8")
        path = self.dir / "machine.toml"
        path.write_text(f'[pools.a]\nclient = "claude"\nprofile = "claude-a"\n[projects.{name}]\nrepo = "/r"\n'
                        f'key = "{name}"\n' + machine_extra)
        return config.load(path, shared=None, projects_dir=self.projects)

    def test_an_isolated_machine_configuration_can_enable_it(self):
        machine = self.load('delivery = "local"\ntarget = "master"\n')
        self.assertEqual(machine.projects["p"].delivery, "local")

    def test_a_preview_project_file_can_be_turned_into_a_local_delivery_by_the_machine(self):
        self.assertEqual(self.load('delivery = "local"\n', 'delivery = "preview"\n').projects["p"].delivery, "local")

    def test_a_preview_project_file_cannot_be_turned_into_a_pushing_delivery(self):
        with self.assertRaisesRegex(config.ConfigError, "preview"):
            self.load('delivery = "push"\n', 'delivery = "preview"\n')

    def test_a_project_file_of_the_playbook_cannot_enable_it_for_everyone(self):
        with self.assertRaisesRegex(config.ConfigError, "machine file"):
            self.load("", 'delivery = "local"\n')

    def test_a_release_pattern_target_is_refused_because_it_needs_a_fetch(self):
        with self.assertRaisesRegex(config.ConfigError, "target"):
            self.load('delivery = "local"\ntarget = "release-*"\n')

    def test_production_acme_stays_a_preview_in_its_file_and_the_machine_enables_only_the_local_delivery(self):
        acme = CONFIG_REPO / "projects" / "acme.toml"
        text = acme.read_text(encoding="utf-8")
        self.assertEqual(tomllib.loads(text)["delivery"], "preview")
        self.assertEqual(self.load('delivery = "local"\n', text, name="acme").projects["acme"].delivery, "local")
        for acting in ("push", "pr"):
            with self.subTest(acting=acting), self.assertRaisesRegex(config.ConfigError, "preview"):
                self.load(f'delivery = "{acting}"\n', text, name="acme")


class Tick(unittest.TestCase):
    """A real tick of a local project sweeps and starts it, shows a live card as waiting, and never calls `gh`.
    The sweep and the start are stubs here: the real ones are the `Sweep` and `Start` cases."""

    class Port:
        def access(self):
            return planning.Access(True)

        def card(self, number):
            return planning.Card(number, True, None, (), frozenset(), f"card {number}")

    def tick(self, dry_run):
        from singlepane.core import controls
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        controls_file, mode = work / "controls.json", work / "mode.json"
        (work / "state").mkdir()
        from singlepane.core import queue_intents
        queue_intents.save(queue_intents.of_machine(controls_file), [{"kind": "card", "project": "p", "number": n} for n in (1, 2)], now=0.0)
        controls.update(controls_file,
                        jobs={"comments_to_me": True, "stack_sync": True})
        project = Project(name="p", repo=str(work), key="acme", delivery="local")
        machine = config.Machine({}, {}, None, {"p": project})
        out, started, swept = [], [], []
        forbidden = mock.Mock(side_effect=AssertionError("a pull-request path of a local project"))
        with mock.patch.object(cli, "controls_path_of_mode", return_value=controls_file), \
                mock.patch.object(cli, "state_dir_of", return_value=work / "state"), \
                mock.patch.object(cli, "tracker_for", return_value=object()), \
                mock.patch.object(cli, "pick_pair", return_value=("w", "r")), \
                mock.patch.object(cli.planning, "build_port", return_value=self.Port()), \
                mock.patch.object(cli.workers, "reconcile"), \
                mock.patch.object(cli.kanban_run, "sweep", side_effect=lambda projects, *a, **k: swept.append(projects) or {}), \
                mock.patch.object(cli.kanban_run, "start", side_effect=lambda *a, **k: started.append(a[1])), \
                mock.patch.object(cli.modes, "started"), \
                mock.patch.object(cli, "pin_comments", forbidden), \
                mock.patch.object(cli, "sync_stacks", forbidden), \
                mock.patch.object(cli.subprocess, "run", forbidden), \
                mock.patch.object(cli.modes, "load", return_value={"kind": "nonstop"}), \
                mock.patch.object(cli.modes, "allowed", return_value=(3, "")), \
                mock.patch.object(cli.modes, "last_start", return_value=None), \
                mock.patch.object(cli.modes, "describe", return_value="mode"), \
                mock.patch.object(cli, "active_runs", return_value=0), \
                mock.patch.object(cli, "doctor_pass", return_value={"problems": [], "stop": False}), \
                mock.patch.object(cli, "collect_pr_fixes", return_value=[]), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(a[0] if a else "")):
            cli.run_tick(machine, out.append, dry_run, mode, as_json=dry_run)
        return out, started, swept

    def test_a_dry_tick_shows_the_live_card_as_ready_like_the_other(self):
        out, started, swept = self.tick(dry_run=True)
        shown = json.loads(out[-1])
        self.assertEqual([item["ref"] for item in shown["queue"]], ["ACME-1", "ACME-2"])
        self.assertEqual(shown["waiting"], [])
        self.assertEqual((started, swept), ([], []))

    def test_a_real_tick_sweeps_and_starts_the_ready_cards_only_without_gh(self):
        out, started, swept = self.tick(dry_run=False)
        self.assertEqual(started, [1, 2])
        self.assertEqual([[p.name for p in projects] for projects in swept], [["p"]])


class Commands(LocalCase):
    def run_command(self, action, **fields):
        machine = config.Machine({}, {}, None, {"p": self.project})
        args = SimpleNamespace(config=str(self.dir / "machine.toml"), action=action, project="p", run="acme-7", number=7,
                               pr=1, on=None, on_pr="", json=False, all=False, worker="w", reviewer="r", **fields)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(cli, "state_dir_of", return_value=self.state_dir), \
                mock.patch.object(cli, "tracker_for", return_value=self.tracker), \
                mock.patch.object(cli, "pick_pair", return_value=("w", "r")), \
                mock.patch.object(cli, "notifier", return_value=self.sent.append):
            code = cli.run_kanban_command(args, machine)
        return code, out.getvalue(), err.getvalue()

    def test_a_manual_start_runs_the_local_strategy(self):
        code, out, err = self.run_command("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])

    def test_a_manual_start_of_a_started_card_is_refused(self):
        self.run_command("start")
        code, out, err = self.run_command("start")
        self.assertEqual(code, 1)
        self.assertIn("already", err)

    def test_pull_request_commands_are_refused_for_a_local_project(self):
        for action in ("fix-pr", "publish"):
            code, out, err = self.run_command(action)
            self.assertEqual(code, 1, action)
            self.assertIn("local", err)


class ChooseQa(unittest.TestCase):
    """`choose_qa`: the pool for the role `qa` from this machine's pools and their limits."""

    def machine(self):
        from singlepane.settings.config import Pool
        from singlepane.accounts.governor import Limits
        return SimpleNamespace(
            pools={"a": Pool("a", "claude", "claude", profile="pa"), "b": Pool("b", "codex", "codex", profile="pb")},
            limits=Limits(five_hour_max=85, weekly_max=95, weekly_buffer=10), projects={})

    def read(self, now, week_a=10, week_b=20, fail=()):
        from singlepane.accounts import usage
        from singlepane.accounts.usage import Window

        def read(pool, at):
            if pool.name in fail:
                raise usage.UsageError("unreadable")
            return Window(0, at + timedelta(hours=4)), Window(week_a if pool.name == "a" else week_b, at + timedelta(days=6))
        return read

    def test_the_least_busy_pool_that_wrote_or_reviewed_nothing(self):
        now = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        self.assertEqual(local_delivery.choose_qa(set(), self.machine(), self.read(now), now), "pa")
        self.assertEqual(local_delivery.choose_qa({"pa"}, self.machine(), self.read(now), now), "pb")

    def test_another_role_is_run_by_a_pool_that_lists_it(self):
        from dataclasses import replace
        now = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        machine = self.machine()
        machine.pools["b"] = replace(machine.pools["b"], roles=("docs",))
        machine.pools["a"] = replace(machine.pools["a"], roles=("worker",))
        self.assertEqual(local_delivery.choose_qa(set(), machine, self.read(now), now, role="docs"), "pb")
        with self.assertRaisesRegex(qa_role.QaError, "no open pool for the design"):
            local_delivery.choose_qa(set(), machine, self.read(now), now, role="design")

    def test_no_pool_that_can_be_read_is_a_check_error(self):
        now = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        with self.assertRaises(qa_role.QaError):
            local_delivery.choose_qa(set(), self.machine(), self.read(now, fail=("a", "b")), now)


class InstallAfterMerge(LocalCase):
    """A local merge into the clone singlepane is installed from installs the next version beside the running one."""

    def installed(self):
        from singlepane.core import versions
        root = self.dir / "share"
        commit = versions.install(self.repo, root, self.dir / "bin", "singlepane")
        versions.switch(root, commit, self.dir / "bin", "singlepane")
        patch = mock.patch.object(versions, "default_root", lambda: root)
        patch.start()
        self.addCleanup(patch.stop)
        return versions, root, commit

    def test_the_merge_installs_the_merge_commit_and_the_command_keeps_the_running_version(self):
        versions, root, first = self.installed()
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        merge = git(self.repo, "rev-parse", "master")
        self.assertEqual((versions.pending(root), versions.current(root)), (merge, first))
        self.assertTrue(versions.version_dir(root, merge).is_dir())

    def test_a_project_that_is_not_the_installed_clone_installs_nothing(self):
        from singlepane.core import versions
        patch = mock.patch.object(versions, "default_root", lambda: self.dir / "nothing-installed")
        patch.start()
        self.addCleanup(patch.stop)
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        self.assertFalse((self.dir / "nothing-installed").exists())

    def test_an_install_that_fails_is_told_and_the_merge_stands(self):
        versions, root, first = self.installed()
        self.finish_work()
        with mock.patch.object(versions, "install", side_effect=OSError("disk full")):
            self.assertEqual(self.deliver(), "MERGED")
        self.assertEqual(len(self.merges()), 1)
        self.assertTrue(any("disk full" in text for text in self.sent))
        self.assertIsNone(versions.pending(root))


if __name__ == "__main__":
    unittest.main()
