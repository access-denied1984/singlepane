"""Launch of `colleague_review` and `comment_reply` entries: the table of launchers, the review run on the board, the
pin that takes no slot, and the draft the run registers under the full head SHA."""
import argparse
import contextlib
import io
import json
import os
import stat
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

from singlepane import cli
from singlepane.adapters.github import colleague_reviews, comments_to_me
from singlepane.core import controls, kanban_run, queue_dispatch, queue_rule, queue_store, run_steps
from singlepane.settings import config, workflow

REAL_PIN = comments_to_me.corkboard_pin     # before any test replaces it
SHA = "c" * 40
SHA1 = "a" * 40     # the head test_colleague_detection gives its PRs and comments
ME = "owner"
PR = {"number": 7, "sha": SHA, "title": "Faster x", "author": "colleague", "url": "https://github.com/acme/r/pull/7"}
REF = f"7@{SHA}"
COMMENT = {"number": 3, "comment_id": 11, "review": False, "author": "colleague", "url": "https://github.com/acme/r/pull/3#c11",
           "title": "#3 A PR", "text": "please look", "created_at": "2026-12-01T10:00:00Z"}
COMMENT_REF = f"3@{SHA}#11"
FAKE_BOARD = r'''
import json, os, sys
args = sys.argv[1:]
board = os.environ["FAKE_BOARD"]
tasks = json.load(open(board)) if os.path.exists(board) else {}
if args[:2] == ["kanban", "create"]:
    if os.path.exists(board + ".fail"):
        sys.exit("board unavailable")
    task_id = f"t_{len(tasks) + 1}"
    tasks[task_id] = {"task": {"id": task_id, "status": "ready", "title": args[2]}, "runs": [], "events": [], "args": args}
    json.dump(tasks, open(board, "w"))
    print(json.dumps({"id": task_id}))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(tasks[args[2]]))
'''


def project_in(tmp_path, name="a", **table):
    repo = tmp_path / name
    repo.mkdir(exist_ok=True)
    return config.Project(name=name, repo=str(repo), key=name.upper(), tracker="acme", delivery="pr", target="master",
                          workflow=workflow.build(project=table, project_name=name))


@pytest.fixture(autouse=True)
def paused_cron(tmp_path, monkeypatch):
    """Hermes' jobs file of the test: the cron job `pr-review-colleagues` is paused (never the real file, never a real pause)."""
    file = tmp_path / "cron-jobs.json"
    file.write_text(json.dumps({"jobs": [{"name": "pr-review-colleagues", "enabled": False, "state": "paused"}]}))
    monkeypatch.setattr(cli, "CRON_JOBS_FILE", file)


@pytest.fixture
def board(tmp_path, monkeypatch):
    fake = tmp_path / "hermes-fake"
    fake.write_text(f"#!{sys.executable}\n{FAKE_BOARD}")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    path = tmp_path / "board.json"
    monkeypatch.setenv("HARNESS_HERMES", str(fake))
    monkeypatch.setenv("FAKE_BOARD", str(path))

    def set_status(task, status):
        tasks = json.loads(path.read_text())
        tasks[task]["task"]["status"] = status
        path.write_text(json.dumps(tasks))
    def fail_create(on=True):
        Path(f"{path}.fail").touch() if on else Path(f"{path}.fail").unlink()
    return types.SimpleNamespace(path=path, set_status=set_status, fail_create=fail_create,
                                 tasks=lambda: json.loads(path.read_text()) if path.exists() else {})


@pytest.fixture
def drafts(tmp_path, monkeypatch):
    """The pending drafts file of the owner's reviews, in a test directory."""
    path = tmp_path / "drafts" / "pending.json"
    monkeypatch.setattr(colleague_reviews, "DRAFTS", path)
    monkeypatch.setattr(cli, "REVIEW_DRAFTS", path)
    return path


def register(drafts, project, sha=SHA, number=7, name="draft", run=None):
    """What `review-draft` stores for a review of PR `number` at `sha`; `run`: the board run that registered it."""
    return colleague_reviews.add(drafts, repo=project.repo, pr=number, sha=sha, review_file=drafts.parent / f"{name}.json",
                                 author="colleague", title="Faster x", summary="ok", run=run)


def mark(drafts, attempt, **changes):
    """Changes the history record of a registered draft (what the tick does to it)."""
    history = colleague_reviews.history_path(drafts)
    colleague_reviews.save(history, [{**r, **changes} if r["attempt"] == attempt else r for r in colleague_reviews.load(history)])


class TestSettings:
    def test_profile_and_role_are_unset_by_default(self):
        built = workflow.build(project={}, project_name="a")
        assert (built.colleague_review.profile, built.colleague_review.role) == ("", "")

    def test_a_project_may_pin_a_profile_and_name_a_role(self):
        built = workflow.build(project={"colleague_review": {"profile": "claude-x", "role": "roles/review.md"}}, project_name="a")
        assert (built.colleague_review.profile, built.colleague_review.role) == ("claude-x", "roles/review.md")

    @pytest.mark.parametrize("key", ["profile", "role"])
    def test_a_value_that_is_not_text_stops_the_load(self, key):
        with pytest.raises(workflow.WorkflowError, match=f"colleague_review.{key}"):
            workflow.build(project={"colleague_review": {key: 3}}, project_name="a")


class TestRoleText:
    def jobs(self, tmp_path, *jobs):
        file = tmp_path / "jobs.json"
        file.write_text(json.dumps({"jobs": list(jobs)}))
        return file

    def test_by_default_it_is_the_prompt_of_the_cron_job_pr_review_colleagues(self, tmp_path):
        jobs = self.jobs(tmp_path, {"name": "other", "prompt": "no"}, {"name": "pr-review-colleagues", "prompt": "THE ROLE"})
        assert colleague_reviews.role_text("", jobs, tmp_path) == "THE ROLE"

    def test_a_named_role_is_a_file_of_the_config_repository(self, tmp_path):
        (tmp_path / "roles").mkdir()
        (tmp_path / "roles" / "review.md").write_text("FROM FILE")
        assert colleague_reviews.role_text("roles/review.md", self.jobs(tmp_path), tmp_path) == "FROM FILE"

    @pytest.mark.parametrize("setting", ["", "roles/none.md"])
    def test_a_role_that_cannot_be_read_is_an_error(self, tmp_path, setting):
        with pytest.raises(colleague_reviews.RoleError):
            colleague_reviews.role_text(setting, self.jobs(tmp_path, {"name": "x", "prompt": "y"}), tmp_path)


class TestReviewRun:
    def test_the_board_task_goes_to_the_profile_with_the_role_the_pr_and_the_full_sha(self, tmp_path, board):
        project = project_in(tmp_path)
        s = kanban_run.review_pr(project, PR, tmp_path / "state", profile="claude-x", role_text="THE ROLE")
        create = board.tasks()["t_1"]["args"]
        body = create[create.index("--body") + 1]
        assert create[create.index("--assignee") + 1] == "claude-x"
        assert "THE ROLE" in body and f"--sha {SHA}" in body and "--pr 7" in body and project.repo in body
        assert (s["kind"], s["phase"], s["tasks"], s["worker"], s["pr_number"]) == ("review", "RUNNING", ["t_1"], "claude-x", 7)

    def test_a_head_has_one_run(self, tmp_path, board):
        project = project_in(tmp_path)
        kanban_run.review_pr(project, PR, tmp_path / "state", profile="p", role_text="R")
        assert kanban_run.review_run_exists(project, tmp_path / "state", PR)
        with pytest.raises(kanban_run.KanbanError, match="already has a kanban run"):
            kanban_run.review_pr(project, PR, tmp_path / "state", profile="p", role_text="R")

    def test_a_new_head_has_a_run_of_its_own(self, tmp_path, board):
        project = project_in(tmp_path)
        kanban_run.review_pr(project, PR, tmp_path / "state", profile="p", role_text="R")
        assert not kanban_run.review_run_exists(project, tmp_path / "state", {**PR, "sha": "d" * 40})

    def deliver(self, project, state_dir, s):
        return kanban_run.deliver(project, state_dir, s["id"], None, lambda text: None)

    def test_the_run_holds_its_profile_until_the_board_task_ends(self, tmp_path, board):
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="claude-x", role_text="R")
        files = kanban_run.run_files(state)
        assert kanban_run.held_profiles(files, board=lambda ids: board.tasks().values().__iter__ and list(board.tasks().values())) == ["claude-x"]
        assert self.deliver(project, state, s) == "RUNNING"
        board.set_status("t_1", "done")
        assert kanban_run.held_profiles(files, board=lambda ids: list(board.tasks().values())) == []

    def test_a_done_board_task_with_the_draft_registered_ends_the_run_with_no_pr_and_no_worktree(self, tmp_path, board, drafts):
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        register(drafts, project, run=s["id"])
        board.set_status("t_1", "done")
        assert self.deliver(project, state, s) == "REVIEWED"
        assert kanban_run.load(state, s["id"])["phase"] in run_steps.ENDED

    def test_a_draft_already_posted_and_in_the_history_counts_as_registered(self, tmp_path, board, drafts):
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        register(drafts, project, run=s["id"])
        colleague_reviews.save(drafts, [])      # the tick took it from the pending ones; the history keeps it
        board.set_status("t_1", "done")
        assert self.deliver(project, state, s) == "REVIEWED"

    def test_a_done_board_task_with_no_draft_waits_for_the_owner(self, tmp_path, board, drafts):
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        board.set_status("t_1", "done")
        assert self.deliver(project, state, s) == "WAITING_OWNER"
        stored = kanban_run.load(state, s["id"])
        assert "no draft" in stored["error"] and SHA in stored["error"]

    @pytest.mark.parametrize("registered", [{"sha": "d" * 40}, {"number": 8}])
    def test_a_draft_of_another_head_or_another_pr_is_not_this_runs_draft(self, tmp_path, board, drafts, registered):
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        register(drafts, project, run=s["id"], **registered)
        board.set_status("t_1", "done")
        assert self.deliver(project, state, s) == "WAITING_OWNER"

    def done_with(self, tmp_path, board, drafts, *, own=True, other=None, then=None):
        """A review run whose board task is done; `own`: the run registered its draft; `other`: a draft of the head from
        another source (the cron job: no run id); `then(attempt)`: what happened to the run's draft afterwards."""
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        if other:
            register(drafts, project, name="cron")
        attempt = register(drafts, project, name="run", run=s["id"]) if own else None
        if then:
            then(attempt)
        board.set_status("t_1", "done")
        return self.deliver(project, state, s), kanban_run.load(state, s["id"])

    def test_a_draft_of_the_cron_job_is_not_the_runs_result(self, tmp_path, board, drafts):
        phase, stored = self.done_with(tmp_path, board, drafts, own=False, other=True)
        assert phase == "WAITING_OWNER" and "no draft" in stored["error"]

    @pytest.mark.parametrize("state", ["disabled", "unreadable", "stale_head"])
    def test_a_draft_dropped_without_the_owners_answer_is_not_the_runs_result(self, tmp_path, board, drafts, state):
        phase, stored = self.done_with(tmp_path, board, drafts, then=lambda a: mark(drafts, a, state=state))
        assert phase == "WAITING_OWNER" and "no draft" in stored["error"]

    @pytest.mark.parametrize("state", ["accepted", "declined", "refused"])
    def test_a_draft_that_reached_the_owners_answer_is_the_runs_result(self, tmp_path, board, drafts, state):
        phase, _ = self.done_with(tmp_path, board, drafts, then=lambda a: (colleague_reviews.save(drafts, []), mark(drafts, a, state=state)))
        assert phase == "REVIEWED"

    def test_a_draft_the_cron_job_replaced_with_a_draft_of_the_same_head_is_still_the_runs_result(self, tmp_path, board, drafts):
        """The cron job registered after the run: its draft is the one the owner is asked about, the run's was superseded by it."""
        phase, _ = self.done_with(tmp_path, board, drafts, then=lambda a: register(drafts, project_in(tmp_path), name="cron"))
        assert phase == "REVIEWED"

    def test_a_draft_superseded_by_one_of_a_newer_head_is_not_the_runs_result(self, tmp_path, board, drafts):
        phase, _ = self.done_with(tmp_path, board, drafts, then=lambda a: register(drafts, project_in(tmp_path), sha="d" * 40))
        assert phase == "WAITING_OWNER"

    def test_an_archived_board_task_waits_for_the_owner(self, tmp_path, board):
        project, state = project_in(tmp_path), tmp_path / "state"
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        board.set_status("t_1", "archived")
        assert self.deliver(project, state, s) == "WAITING_OWNER"


    def test_a_board_that_refuses_the_task_leaves_no_run_behind_and_the_next_start_creates_it(self, tmp_path, board):
        project, state = project_in(tmp_path), tmp_path / "state"
        board.fail_create()
        with pytest.raises(kanban_run.KanbanError):
            kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        assert not kanban_run.review_run_exists(project, state, PR) and board.tasks() == {}
        board.fail_create(False)
        s = kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        assert (s["phase"], s["tasks"]) == ("RUNNING", ["t_1"]) and len(board.tasks()) == 1
        assert kanban_run.review_run_exists(project, state, PR)

    def test_a_start_interrupted_before_the_board_task_is_finished_by_the_next_one(self, tmp_path, board):
        project, state = project_in(tmp_path), tmp_path / "state"
        board.fail_create()
        with pytest.raises(kanban_run.KanbanError):
            kanban_run.review_pr(project, PR, state, profile="p", role_text="R")
        (path,) = kanban_run.run_files(state)
        assert json.loads(path.read_text())["phase"] == "PREPARE"      # the file the interrupted start left
        board.fail_create(False)
        kanban_run.review_pr(project, PR, state, profile="q", role_text="R")
        (path,) = kanban_run.run_files(state)
        stored = json.loads(path.read_text())
        assert (stored["phase"], stored["tasks"], stored["worker"]) == ("RUNNING", ["t_1"], "p")     # the profile the first start chose


class Launching:
    """`launch_entry` over one project, with the starts of the runs and the pin recorded."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, monkeypatch):
        self.tmp_path, self.alarms, self.reviews, self.pins = tmp_path, [], [], []
        self.project = project_in(tmp_path)
        self.machine = config.Machine({}, {}, None, {"a": self.project})
        self.table = {}
        monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path / "state")
        monkeypatch.setattr(cli, "pick_profile", lambda machine, project, named=None: named or "w")
        monkeypatch.setattr(cli.alarms, "report", self.alarms.append)
        monkeypatch.setattr(cli.colleague_reviews, "role_text", lambda *a: "THE ROLE")
        monkeypatch.setattr(cli.kanban_run, "review_pr", lambda project, pr, state, **kw: self.reviews.append((pr, kw)) or {})
        monkeypatch.setattr(cli.comments_to_me, "corkboard_pin", self.pins.append)
        monkeypatch.setattr(cli.modes, "started", lambda *a: None)
        monkeypatch.setattr(colleague_reviews, "DRAFTS", tmp_path / "drafts" / "pending.json")
        monkeypatch.setattr(cli, "REVIEW_DRAFTS", tmp_path / "drafts" / "pending.json")
        self.cron_calls, self.cron_file, self.cron_breaks = [], tmp_path / "cron-jobs.json", False
        self.cron_state("paused")
        monkeypatch.setattr(cli, "CRON_JOBS_FILE", self.cron_file)
        monkeypatch.setattr(cli.subprocess, "run", self.hermes_cron)

    def cron_state(self, state):
        """The job `pr-review-colleagues` in Hermes' jobs file as `hermes cron pause|resume` leaves it."""
        self.cron_file.write_text(json.dumps({"jobs": [{"name": "pr-review-colleagues", "enabled": state != "paused", "state": state}]}))

    def hermes_cron(self, argv, **kwargs):
        self.cron_calls.append(argv)
        if self.cron_breaks:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="no hermes")
        self.cron_state("paused" if argv[2] == "pause" else "scheduled")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def launch(self, kind, ref, payload):
        return cli.launch_entry(self.machine, lambda text: None, tmp_path_mode(self.tmp_path))(
            {"id": f"{kind}:a:{ref}", "kind": kind, "project": "a", "ref": ref, "payload": payload})


def tmp_path_mode(tmp_path):
    return tmp_path / "mode.json"


class TestLaunchTable(Launching):
    def test_every_kind_has_a_launcher(self):
        assert set(cli.LAUNCHERS) == {"pr_fix", "card", "epic", "colleague_review", "comment_reply"}

    def test_the_two_kinds_are_not_held_back_any_more(self):
        assert not hasattr(cli, "UNLAUNCHED_KINDS")


class TestColleagueReviewLaunch(Launching):
    def test_it_starts_the_review_run_on_the_least_busy_profile(self):
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"
        (pr, kw), = self.reviews
        assert pr == PR and kw == {"profile": "w", "role_text": "THE ROLE"}

    def test_a_pinned_profile_is_used_instead(self):
        self.project = project_in(self.tmp_path, colleague_review={"profile": "claude-pin"})
        self.machine.projects["a"] = self.project
        self.launch("colleague_review", REF, PR)
        assert self.reviews[0][1]["profile"] == "claude-pin"

    def test_a_failed_start_is_a_launch_failure_and_is_told(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise kanban_run.KanbanError("no board")
        monkeypatch.setattr(cli.kanban_run, "review_pr", refuse)
        with pytest.raises(queue_dispatch.LaunchFailed, match="no board"):
            self.launch("colleague_review", REF, PR)
        assert self.alarms

    def test_a_role_that_cannot_be_read_is_a_launch_failure(self, monkeypatch):
        def missing(*args):
            raise colleague_reviews.RoleError("no job")
        monkeypatch.setattr(cli.colleague_reviews, "role_text", missing)
        with pytest.raises(queue_dispatch.LaunchFailed, match="no job"):
            self.launch("colleague_review", REF, PR)

    def test_a_head_that_has_its_run_is_already_started(self, monkeypatch):
        monkeypatch.setattr(cli.kanban_run, "review_run_exists", lambda project, state, pr: True)
        with pytest.raises(queue_dispatch.AlreadyStarted):
            self.launch("colleague_review", REF, PR)
        assert self.reviews == []

    def test_a_profile_nobody_may_take_is_a_launch_failure(self, monkeypatch):
        def none(*args, **kwargs):
            raise cli.assign.AssignError("no open pool")
        monkeypatch.setattr(cli, "pick_profile", none)
        with pytest.raises(queue_dispatch.LaunchFailed, match="no open pool"):
            self.launch("colleague_review", REF, PR)


    def run_file(self, **fields):
        directory = kanban_run.runs_dir(self.tmp_path / "state")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{kanban_run.review_run_id(self.project, PR)}.json").write_text(json.dumps(
            {"id": kanban_run.review_run_id(self.project, PR), "kind": "review", **fields}))

    def test_a_run_that_has_its_board_task_makes_the_head_already_started(self):
        self.run_file(phase="RUNNING", tasks=["t_1"])
        with pytest.raises(queue_dispatch.AlreadyStarted):
            self.launch("colleague_review", REF, PR)

    def test_a_start_that_never_reached_the_board_is_started_again(self):
        self.run_file(phase="PREPARE", tasks=[])
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"
        assert [pr["number"] for pr, kw in self.reviews] == [7]

    def test_a_draft_the_cron_job_registered_for_the_head_makes_it_already_started(self, drafts):
        register(drafts, self.project)
        with pytest.raises(queue_dispatch.AlreadyStarted):
            self.launch("colleague_review", REF, PR)
        assert self.reviews == []

    def test_a_draft_already_handled_and_in_the_history_makes_it_already_started(self, drafts):
        register(drafts, self.project)
        colleague_reviews.save(drafts, [])
        with pytest.raises(queue_dispatch.AlreadyStarted):
            self.launch("colleague_review", REF, PR)

    @pytest.mark.parametrize("state", ["disabled", "unreadable", "stale_head", "superseded"])
    def test_a_draft_dropped_without_an_answer_does_not_make_it_already_started(self, drafts, state):
        mark(drafts, register(drafts, self.project), state=state)
        colleague_reviews.save(drafts, [])
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"

    def test_the_head_the_cron_job_is_writing_makes_it_already_started(self, drafts):
        """The cron job writes its draft files before it registers them: the head is taken from then on."""
        drafts.parent.mkdir(parents=True)
        (drafts.parent / f"7-{SHA}.md").write_text("draft")
        with pytest.raises(queue_dispatch.AlreadyStarted):
            self.launch("colleague_review", REF, PR)
        assert self.reviews == []

    def test_a_head_another_starter_holds_is_already_started(self, drafts):
        """The claim of a start that has no run file or draft yet (it is picking its profile, or creating its board task)."""
        assert colleague_reviews.claim(drafts, self.project.repo, 7, SHA, "another-start")
        with pytest.raises(queue_dispatch.AlreadyStarted):
            self.launch("colleague_review", REF, PR)
        assert self.reviews == []

    def test_a_started_review_holds_the_head_against_a_later_start_of_the_other_kind(self, drafts):
        """A run started first: the cron side's claim of the same head is refused (the order run, then cron)."""
        self.launch("colleague_review", REF, PR)
        assert not colleague_reviews.claim(drafts, self.project.repo, 7, SHA, "cron")

    def test_a_start_that_failed_gives_the_head_back(self, drafts, monkeypatch):
        def refuse(*args, **kwargs):
            raise kanban_run.KanbanError("no board")
        monkeypatch.setattr(cli.kanban_run, "review_pr", refuse)
        with pytest.raises(queue_dispatch.LaunchFailed):
            self.launch("colleague_review", REF, PR)
        monkeypatch.setattr(cli.kanban_run, "review_pr", lambda project, pr, state, **kw: self.reviews.append(pr) or {})
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"

    def test_a_start_after_one_that_stopped_before_its_board_task_goes_on(self, drafts):
        """The claim of the interrupted start is the same run's: the next start finishes it."""
        colleague_reviews.claim(drafts, self.project.repo, 7, SHA, kanban_run.review_run_id(self.project, PR))
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"

    def test_the_two_sides_claim_the_head_once_even_at_the_same_moment(self, drafts):
        import threading
        won, barrier = [], threading.Barrier(8)

        def side(n):
            barrier.wait()
            won.append(colleague_reviews.claim(drafts, self.project.repo, 7, SHA, f"holder{n}"))
        threads = [threading.Thread(target=side, args=(n,)) for n in range(8)]
        [th.start() for th in threads]
        [th.join() for th in threads]
        assert won.count(True) == 1

    def test_the_cron_job_registering_after_the_run_started_leaves_one_question_for_the_owner(self, drafts):
        self.launch("colleague_review", REF, PR)
        register(drafts, self.project, name="cron")
        register(drafts, self.project, name="run", run=kanban_run.review_run_id(self.project, PR))
        assert [i["sha"] for i in colleague_reviews.load(drafts)] == [SHA]

    def test_a_head_the_owner_already_sent_is_not_queued_again_by_a_second_draft(self, drafts):
        first = register(drafts, self.project, name="cron")
        colleague_reviews.save(drafts, [])
        mark(drafts, first, state="accepted")
        assert register(drafts, self.project, name="run", run="r") == first
        assert colleague_reviews.load(drafts) == []

    def test_a_draft_of_an_earlier_head_does_not(self, drafts):
        register(drafts, self.project, sha="d" * 40)
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"

    def test_a_draft_the_cron_job_registers_after_the_run_replaces_the_pending_one_not_adds_to_it(self, drafts):
        register(drafts, self.project, name="run")
        register(drafts, self.project, name="cron")
        assert [item["review_file"] for item in colleague_reviews.load(drafts)] == [str(drafts.parent / "cron.json")]


class TestCronJobAndEntries(Launching):
    """The cron job `pr-review-colleagues` and the entries review the same heads: only one of them is on."""

    def controls_file(self, on=True):
        controls.update(self.tmp_path / "controls.json", jobs={"review_colleagues": on})
        return self.tmp_path / "controls.json"

    def own_reviews(self):
        self.project = project_in(self.tmp_path, queue={"sources": ["colleague_review", "card", "epic", "pr_fix", "comment_reply"]})
        self.machine.projects["a"] = self.project

    def test_a_cron_job_still_on_is_paused_before_the_entry_starts(self):
        self.cron_state("scheduled")
        self.own_reviews()
        self.controls_file()
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"
        assert self.cron_calls == [["hermes", "cron", "pause", "pr-review-colleagues"]]
        assert not cli.cron_scheduled("pr-review-colleagues")

    def test_a_cron_job_that_cannot_be_paused_fails_the_start_and_holds_no_head(self, drafts):
        self.cron_state("scheduled")
        self.cron_breaks = True
        self.own_reviews()
        self.controls_file()
        with pytest.raises(queue_dispatch.LaunchFailed, match="could not be paused"):
            self.launch("colleague_review", REF, PR)
        assert self.reviews == [] and self.alarms
        assert colleague_reviews.claim(drafts, self.project.repo, 7, SHA, "cron")

    def two_projects(self, cron_project_on=True):
        """Project a has the entries, project b keeps its reviews with the cron job (one global job for both)."""
        self.own_reviews()
        self.machine.projects["b"] = project_in(self.tmp_path, "b")
        path = self.controls_file()
        controls.update(path, project="b", jobs={"review_colleagues": cron_project_on})
        return path

    def test_a_cron_job_another_project_keeps_on_fails_the_start_of_an_entry_and_holds_no_head(self, drafts):
        self.cron_state("scheduled")
        self.two_projects()
        with pytest.raises(queue_dispatch.LaunchFailed, match="another project"):
            self.launch("colleague_review", REF, PR)
        assert self.reviews == [] and self.alarms and self.cron_calls == []
        assert cli.cron_scheduled("pr-review-colleagues")      # the project on the cron job keeps working
        assert colleague_reviews.claim(drafts, self.project.repo, 7, SHA, "cron")

    def test_the_entry_starts_once_the_other_project_gives_the_cron_job_up(self):
        self.cron_state("scheduled")
        self.two_projects(cron_project_on=False)
        assert self.launch("colleague_review", REF, PR) == f"review:{REF}"
        assert not cli.cron_scheduled("pr-review-colleagues")

    def test_a_paused_cron_job_is_not_touched(self):
        self.own_reviews()
        self.controls_file()
        self.launch("colleague_review", REF, PR)
        assert self.cron_calls == []

    def test_a_project_that_keeps_reviews_with_the_cron_job_leaves_it_on(self):
        self.cron_state("scheduled")
        self.controls_file()
        assert cli.pause_taken_over_crons(self.tmp_path / "controls.json", self.machine.projects) == []
        assert self.cron_calls == []

    def test_the_tick_pauses_the_cron_job_when_the_entries_take_over(self):
        self.cron_state("scheduled")
        self.own_reviews()
        path = self.controls_file()
        assert cli.pause_taken_over_crons(path, self.machine.projects) == []
        assert not cli.cron_scheduled("pr-review-colleagues")

    def test_the_tick_pauses_a_cron_job_whose_switch_is_off_and_never_resumes_one(self):
        self.cron_state("scheduled")
        path = self.controls_file(on=False)
        cli.pause_taken_over_crons(path, self.machine.projects)
        assert self.cron_calls == [["hermes", "cron", "pause", "pr-review-colleagues"]]
        self.controls_file(on=True)
        cli.pause_taken_over_crons(path, self.machine.projects)      # paused by hand, wanted: stays as it is
        assert len(self.cron_calls) == 1

    def test_the_switch_does_not_resume_the_cron_job_of_a_project_with_entries(self):
        self.own_reviews()
        path = self.tmp_path / "controls.json"
        cli.set_controls(path, json.dumps({"jobs": {"review_colleagues": True}}), self.machine.projects)
        assert self.cron_calls == [["hermes", "cron", "pause", "pr-review-colleagues"]]

    def test_the_switch_resumes_the_cron_job_of_a_project_without_entries(self):
        path = self.tmp_path / "controls.json"
        cli.set_controls(path, json.dumps({"jobs": {"review_colleagues": True}}), self.machine.projects)
        assert self.cron_calls == [["hermes", "cron", "resume", "pr-review-colleagues"]]

    def test_an_entry_start_and_a_cron_job_that_comes_back_are_never_both_on(self):
        """The start first (it pauses the job), then the owner's switch (it keeps the job paused)."""
        self.cron_state("scheduled")
        self.own_reviews()
        path = self.controls_file()
        self.launch("colleague_review", REF, PR)
        cli.set_controls(path, json.dumps({"jobs": {"review_colleagues": True}}), self.machine.projects)
        assert not cli.cron_scheduled("pr-review-colleagues")


class TestCommentReplyLaunch(Launching):
    def test_it_pins_the_comment_with_no_agent(self):
        assert self.launch("comment_reply", COMMENT_REF, COMMENT) == f"pin:{COMMENT_REF}"
        (note,) = self.pins
        assert note["key"] == "gh:11" and note["link"] == COMMENT["url"]
        assert "colleague" in note["title"] and "please look" in note["title"] and "A PR" in note["title"]
        assert self.reviews == []

    def test_a_pin_that_cannot_be_made_is_a_launch_failure(self, monkeypatch):
        def broken(note):
            raise OSError("no hermes")
        monkeypatch.setattr(cli.comments_to_me, "corkboard_pin", broken)
        with pytest.raises(queue_dispatch.LaunchFailed, match="no hermes"):
            self.launch("comment_reply", COMMENT_REF, COMMENT)
        assert self.alarms

    def test_a_pin_that_timed_out_is_a_launch_failure(self, monkeypatch):
        def slow(note):
            raise cli.subprocess.TimeoutExpired("hermes", 60)
        monkeypatch.setattr(cli.comments_to_me, "corkboard_pin", slow)
        with pytest.raises(queue_dispatch.LaunchFailed):
            self.launch("comment_reply", COMMENT_REF, COMMENT)


class TestPinsAreOnePerComment:
    def gh(self):
        comment = {"id": 11, "user": {"login": "colleague"}, "body": f"@{ME} please look", "created_at": "2026-12-01T10:00:00Z",
                   "issue_url": "https://api/x/issues/3", "html_url": COMMENT["url"]}
        return types.SimpleNamespace(issue_comments=lambda since: [comment], review_comments=lambda since: [],
                                     author_of=lambda url: "colleague", title_of=lambda url: "#3 A PR",
                                     head_of=lambda url: SHA)

    def corkboard(self, code=0):
        board = set()

        def run(argv, **kwargs):
            board.add(argv[argv.index("--dedupe-key") + 1])
            return types.SimpleNamespace(returncode=code, stderr=b"no corkboard")
        return board, run

    def test_an_entry_pins_a_comment_under_the_key_of_its_id_and_a_second_pin_is_the_same_one(self):
        board, run = self.corkboard()
        detected, = comments_to_me.replies(self.gh(), ME, True, "2026-12-01T00:00:00Z")
        with mock.patch.object(comments_to_me.subprocess, "run", run):
            comments_to_me.corkboard_pin(comments_to_me.reply_note(detected["payload"]))
            comments_to_me.corkboard_pin(comments_to_me.reply_note(detected["payload"]))
        assert board == {"harness:comment:gh:11"}

    def test_the_job_pins_the_trackers_notifications_and_never_a_comment_on_github(self, tmp_path):
        state, pinned = tmp_path / "pins.json", []
        state.write_text(json.dumps({"since": "2026-12-01T00:00:00Z", "seen": []}))
        event = {"id": "n1", "type": "task_comment_created", "isRead": False, "eventData": {"taskTitle": "T"}}
        comments_to_me.run([event], state, pinned.append, "2026-12-01T12:00:00Z", tracker="acme")
        assert [p["key"] for p in pinned] == ["acme:n1"]

    @pytest.mark.parametrize("table", [{}, {"sources": ["comment_reply"]}, {"sources": ["card"], "kinds": ["comment_reply"]},
                                       {"sources": ["comment_reply"], "kinds": ["card"]}])
    def test_the_job_never_reads_github_whatever_the_project_enables(self, tmp_path, monkeypatch, table):
        """Only the entries pin the comments on GitHub: with the kind enabled or not, the job makes no pin of them."""
        project = project_in(tmp_path, queue=table)
        monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path / "state")
        monkeypatch.setattr(cli.tracker, "build", lambda project: None)
        monkeypatch.setattr(cli.tracker, "notification_events", lambda project, port: [])
        monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("the job talks to GitHub"))
        monkeypatch.setattr(comments_to_me, "GhApi", lambda repo: pytest.fail("the job reads GitHub"))
        assert cli.pin_comments(project) == []

    def test_a_pin_the_corkboard_refuses_raises_in_the_job_and_keeps_its_state_for_the_next_pass(self, tmp_path):
        state = tmp_path / "pins.json"
        state.write_text(json.dumps({"since": "2026-12-01T00:00:00Z", "seen": []}))
        event = {"id": "n1", "type": "task_comment_created", "isRead": False, "eventData": {"taskTitle": "T"}}

        def refused(argv, **kwargs):
            return types.SimpleNamespace(returncode=1, stderr=b"locked")
        with mock.patch.object(comments_to_me.subprocess, "run", refused), pytest.raises(comments_to_me.PinError):
            comments_to_me.run([event], state, comments_to_me.corkboard_pin, "2026-12-01T12:00:00Z", tracker="acme")
        assert json.loads(state.read_text())["seen"] == []


class TestCorkboardRefusal(Launching):
    def refused(self, monkeypatch):
        monkeypatch.setattr(cli.comments_to_me, "corkboard_pin", REAL_PIN)
        monkeypatch.setattr(comments_to_me.subprocess, "run",
                            lambda argv, **kw: types.SimpleNamespace(returncode=1, stderr=b"corkboard locked"))

    def test_a_pin_command_that_fails_is_an_error_naming_what_it_said(self, monkeypatch):
        self.refused(monkeypatch)
        with pytest.raises(comments_to_me.PinError, match="corkboard locked"):
            REAL_PIN(comments_to_me.reply_note(COMMENT))

    def test_a_pin_command_that_fails_is_a_launch_failure_and_is_told(self, monkeypatch):
        self.refused(monkeypatch)
        with pytest.raises(queue_dispatch.LaunchFailed, match="corkboard locked"):
            self.launch("comment_reply", COMMENT_REF, COMMENT)
        assert self.alarms


class TestDefaultSources:
    """The job no longer pins the comments on GitHub: a project that sets nothing gets them from the entries."""

    def test_comment_reply_is_a_source_by_default(self):
        settings = queue_rule.settings_of(workflow.build(project={}, project_name="a").queue)
        assert queue_rule.accepts(settings, "comment_reply") and "comment_reply" in settings.kinds
        assert not queue_rule.accepts(settings, "colleague_review")     # the cron job still reviews until the cutover

    def test_the_document_shows_what_the_rule_uses(self):
        assert "comment_reply" in workflow.build(project={}, project_name="a").queue.sources


class TestSlots:
    """A started review holds its slot; a pin frees it at once. One tick, the entries detected by the real sources."""
    SINCE = "2026-12-01T00:00:00Z"

    def run(self, tmp_path, budget, prs, comments=(), jobs=None, pin=None):
        from test_colleague_detection import FakeGh, TestTick, comment, pull
        helper = TestTick()
        tick = helper.tick(tmp_path, kinds=("pr_fix", "comment_reply", "colleague_review", "card", "epic"))
        controls.update(tick.controls_file, jobs={"review_colleagues": True, "comments_to_me": True, **(jobs or {})})
        state = tick.state("a")
        state.mkdir(parents=True)
        (state / "comment-replies.json").write_text(json.dumps({"since": self.SINCE, "last": []}))
        gh = FakeGh([comment(cid, f"@{ME} hi") for cid in comments], authors={"3": "colleague"})
        pins, reviews = [], []
        with mock.patch.object(comments_to_me, "GhApi", lambda repo: gh), \
                mock.patch.object(cli.comments_to_me, "corkboard_pin", pin or pins.append), \
                mock.patch.object(cli.colleague_reviews, "role_text", lambda *a: "R"), \
                mock.patch.object(cli, "pick_profile", lambda machine, project, named=None: "w"), \
                mock.patch.object(cli, "REVIEW_DRAFTS", tmp_path / "drafts" / "pending.json"), \
                mock.patch.object(cli.kanban_run, "review_run_exists", lambda *a: False), \
                mock.patch.object(cli.kanban_run, "review_pr", lambda project, pr, state, **kw: reviews.append(pr["number"]) or {}):
            prs_listed = [pull(number, reviewers=[ME]) for number in prs]
            with mock.patch.object(colleague_reviews, "gh_me", lambda repo: ME), \
                    mock.patch.object(colleague_reviews, "gh_open_prs", lambda repo: prs_listed), \
                    mock.patch.object(cli, "pr_projects", lambda machine: list(machine.projects.values())):
                tick.run(budget=budget)
        store = queue_store.Store(queue_store.path_of(tick.controls_file))
        return pins, reviews, {e["ref"]: e["state"] for e in store.entries()}

    def test_a_pin_takes_no_slot(self, tmp_path):
        pins, reviews, states = self.run(tmp_path, 1, prs=(1, 2), comments=(11,))
        assert len(pins) == 1 and reviews == [1]
        assert states == {f"3@{SHA1}#11": "done", f"1@{SHA1}": "done", f"2@{SHA1}": "queued"}

    def test_a_started_review_holds_the_slot(self, tmp_path):
        pins, reviews, states = self.run(tmp_path, 1, prs=(1, 2))
        assert reviews == [1] and pins == [] and states[f"2@{SHA1}"] == "queued"

    def test_two_comments_are_two_pins_and_no_run(self, tmp_path):
        pins, reviews, states = self.run(tmp_path, 1, prs=(), comments=(11, 12))
        assert [p["key"] for p in pins] == ["gh:11", "gh:12"] and reviews == []

    def test_a_review_waits_while_the_job_review_colleagues_is_off(self, tmp_path):
        pins, reviews, states = self.run(tmp_path, 2, prs=(1,), jobs={"review_colleagues": False})
        assert reviews == [] and states == {f"1@{SHA1}": "queued"}

    def test_a_pin_waits_while_the_job_comments_to_me_is_off(self, tmp_path):
        pins, reviews, states = self.run(tmp_path, 2, prs=(), comments=(11,), jobs={"comments_to_me": False})
        assert pins == [] and states == {f"3@{SHA1}#11": "queued"}

    def test_a_pin_the_corkboard_refuses_leaves_the_entry_failed_and_not_done(self, tmp_path):
        def refused(note):
            raise comments_to_me.PinError("corkboard locked")
        pins, reviews, states = self.run(tmp_path, 1, prs=(), comments=(11,), pin=refused)
        assert states == {f"3@{SHA1}#11": "failed"}


class TestDraftOfTheRun:
    """What the review agent does with the brief: it registers the draft with `review-draft` and the full SHA."""
    FULL = SHA

    def test_the_draft_of_a_started_review_is_stored_under_the_full_sha_and_goes_to_the_approval_path(self, tmp_path, board, monkeypatch):
        project = project_in(tmp_path)
        s_id = kanban_run.review_pr(project, PR, tmp_path / "state", profile="p", role_text="THE ROLE")["id"]
        create = board.tasks()["t_1"]["args"]
        body = create[create.index("--body") + 1]
        line = next(l for l in body.splitlines() if "review-draft" in l and "--sha" in l)
        words = line.split()
        sha = words[words.index("--sha") + 1]
        assert sha == SHA and len(sha) == 40
        assert words[words.index("--run") + 1] == s_id and f"{SHA}-board" in body     # the run's own draft files
        machine, pending, review = tmp_path / "machine.toml", tmp_path / "pending.json", tmp_path / "r.json"
        machine.write_text(f'[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "{project.repo}"\nkey = "ACME"\n')
        review.write_text(json.dumps({"event": "COMMENT", "body": "ok", "comments": []}))
        with mock.patch.object(cli, "REVIEW_DRAFTS", pending), \
                mock.patch.object(colleague_reviews, "gh_head", lambda repo, pr: SHA), \
                mock.patch.object(cli.subprocess, "Popen"), \
                contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["--config", str(machine), "review-draft", "--repo", project.repo, "--pr", "7", "--sha", sha,
                             "--review", str(review), "--author", "colleague", "--title", "Faster x", "--summary", "s",
                             "--run", s_id])
        assert code == 0
        assert [(i["sha"], i["run"]) for i in colleague_reviews.load(pending)] == [(SHA, s_id)]
        gated = []
        controls_file = tmp_path / "controls.json"
        controls.update(controls_file, jobs={"review_colleagues": True})
        colleague_reviews.run(pending, lambda project, action, subject, **q: gated.append((action, subject)) or "wait",
                              lambda repo, pr: SHA, lambda *a: {}, lambda text: None,
                              projects={"acme": types.SimpleNamespace(repo=project.repo)}, controls_path=controls_file)
        assert gated == [("post_review", f"7@{SHA}")]


class TestPickingTheProfile:
    """`[colleague_review] profile` pins one account; the limits, the roles and the concurrency still hold for it."""
    NOW = cli.datetime(2026, 12, 4, 12, 0, tzinfo=cli.timezone.utc)

    def machine(self, tmp_path, monkeypatch, readings, **pools):
        project = project_in(tmp_path)
        made = {name: config.Pool(name, "claude", "claude", profile=f"{name}-profile", **kw) for name, kw in pools.items()}
        monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path / "state")
        monkeypatch.setattr(cli, "read_pool", lambda pool, now: readings[pool.name])
        return config.Machine(made, {}, None, {"a": project}), project

    def up(self):
        return cli.endpoint.Reading(True, "ok")

    def down(self):
        return cli.endpoint.Reading(False, "the limit window is closed")

    def test_no_profile_pinned_it_is_the_least_busy_open_account_and_one_open_account_is_enough(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"x": self.down(), "y": self.up()}, x={}, y={})
        assert cli.pick_profile(machine, project) == "y-profile"

    def test_a_pinned_open_profile_is_taken(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"x": self.up(), "y": self.up()}, x={}, y={})
        assert cli.pick_profile(machine, project, "y-profile") == "y-profile"

    def test_a_pinned_profile_whose_limit_window_is_closed_is_refused(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"x": self.up(), "y": self.down()}, x={}, y={})
        with pytest.raises(cli.assign.AssignError, match="closed"):
            cli.pick_profile(machine, project, "y-profile")

    def test_a_pinned_profile_at_its_concurrency_is_refused(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"x": self.up()}, x={"concurrency": 1})
        monkeypatch.setattr(cli, "busy_profiles", lambda files, board=None: ["x-profile"])
        with pytest.raises(cli.assign.AssignError, match="concurrency of 1"):
            cli.pick_profile(machine, project, "x-profile")

    def test_a_pinned_profile_no_pool_runs_is_refused(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"x": self.up()}, x={})
        with pytest.raises(cli.assign.AssignError, match="no pool runs"):
            cli.pick_profile(machine, project, "nobody")

    def test_a_pinned_profile_that_may_not_work_is_refused(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"x": self.up()}, x={"roles": ("reviewer",)})
        with pytest.raises(cli.assign.AssignError, match="may not work"):
            cli.pick_profile(machine, project, "x-profile")

    def test_a_pinned_profile_whose_limits_cannot_be_read_is_refused(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {}, x={})
        monkeypatch.setattr(cli, "read_pool", lambda pool, now: (_ for _ in ()).throw(cli.usage.UsageError("no data")))
        monkeypatch.setattr(cli.alarms, "report", lambda text: None)
        with pytest.raises(cli.assign.AssignError, match="not read"):
            cli.pick_profile(machine, project, "x-profile")

    def test_a_pinned_unavailable_profile_stops_the_start_as_a_launch_failure(self, tmp_path, monkeypatch):
        machine, project = self.machine(tmp_path, monkeypatch, {"y": self.down()}, y={})
        machine.projects["a"] = project_in(tmp_path, colleague_review={"profile": "y-profile"})
        monkeypatch.setattr(cli.alarms, "report", lambda text: None)
        monkeypatch.setattr(cli.colleague_reviews, "role_text", lambda *a: "R")
        started = []
        monkeypatch.setattr(cli.kanban_run, "review_pr", lambda *a, **kw: started.append(kw))
        with pytest.raises(queue_dispatch.LaunchFailed, match="closed"):
            cli.launch_entry(machine, lambda text: None, tmp_path / "mode.json")(
                {"id": "x", "kind": "colleague_review", "project": "a", "ref": REF, "payload": PR})
        assert started == []
