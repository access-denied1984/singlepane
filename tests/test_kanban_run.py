#!/usr/bin/env python3
"""A card run on the Hermes Kanban board: start makes the worktree and the board task; deliver verifies, pushes and
opens the PR, or hands a failed check back to the worker; sweep delivers what the board finished."""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import events, kanban_run  # noqa: E402
from singlepane.settings import roles as role_data, workflow  # noqa: E402
from singlepane.settings.config import Project  # noqa: E402

ENV = {**os.environ, "TZ": "UTC"}
ID = ("-c", "user.name=anon", "-c", "user.email=anon@localhost")

FAKE_HERMES = r'''
import json, os, sys
log, board = os.environ["FAKE_KANBAN_LOG"], os.environ["FAKE_BOARD"]
args = sys.argv[1:]
with open(log, "a") as f:
    f.write(json.dumps(args) + "\n")
tasks = json.load(open(board)) if os.path.exists(board) else {}
if args[:2] == ["kanban", "create"]:
    key = args[args.index("--idempotency-key") + 1] if "--idempotency-key" in args else None
    known = [i for i, row in tasks.items() if key and row["task"].get("idempotency_key") == key]
    if known:       # the board hands the existing task back for a key it knows
        print(json.dumps({"id": known[0]}))
        sys.exit(0)
    task_id = f"t_{len(tasks) + 1}"
    tasks[task_id] = {"task": {"id": task_id, "status": "ready", "title": args[2], "idempotency_key": key}, "runs": [], "events": []}
    json.dump(tasks, open(board, "w"))
    print(json.dumps({"id": task_id}))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(tasks[args[2]]))
elif args[:2] == ["kanban", "edit"]:
    assert args[3] == "--title", args
    tasks[args[2]]["task"]["title"] = args[4]
    json.dump(tasks, open(board, "w"))
elif args[:2] == ["kanban", "unblock"]:
    tasks[args[2]]["task"]["status"] = "ready"
    json.dump(tasks, open(board, "w"))
'''

def plain_graph(with_qa=False):
    """The shipped `default` roles without the stand's step: the reviewer's `go` delivers. The tests of the mechanisms that
    do not concern the check on a stand (items, review rounds, the merge offer) run on it; the check is tested on the
    shipped graph itself. `with_qa` keeps the role `qa` in the graph, disabled, so no merge condition waits for it: the brief a delivery's live
    check is made from (local_delivery.qa_role_of)."""
    shipped = role_data.shipped()[role_data.DEFAULT_PRESET]
    roles = {name: role for name, role in shipped.roles.items() if name != "qa"}
    if with_qa:
        roles["qa"] = replace(shipped.roles["qa"], enabled=False)
    roles["reviewer"] = replace(roles["reviewer"], on={**roles["reviewer"].on, "go": "deliver"})
    roles["orchestrator"] = replace(roles["orchestrator"], on={**roles["orchestrator"].on, "accept": "deliver"})
    return replace(shipped, roles=roles)


CARD = "## Problem\nX is slow.\n\n## Intended result\nX is fast.\n\n## Scope\n- Make X fast."


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


class FakeStand:
    """Port `stand` as the adapter of a project answers it: a lease per allocate, released on the stand's word."""

    def __init__(self):
        self.calls, self.released, self.count = [], [], 0

    def allocate(self, run, head, resources):
        self.calls.append(("allocate", head))
        self.count += 1
        return {"id": f"s-{self.count}", "lease_until": None}

    def extend(self, id):
        self.calls.append(("extend", id))

    def release(self, id):
        self.released.append(id)
        return "released"

    def status(self, id):
        return "active"


class FakeTracker:
    def __init__(self):
        self.moves = []
        self.issues = {7: {"number": 7, "title": "Make X fast", "body": CARD, "state": "open"},
                       8: {"number": 8, "title": "Use X", "body": CARD, "state": "open"}}

    def issue(self, number):
        return dict(self.issues[number])

    def set_status(self, number, slug):
        self.moves.append((number, slug))

    def url(self, number):
        return f"https://tracker/t/{number}"


class KanbanRun(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-kanban-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        origin = self.dir / "origin.git"
        git(self.dir, "init", "-q", "--bare", "-b", "master", str(origin))
        self.repo = self.dir / "repo"
        git(self.dir, "clone", "-q", str(origin), str(self.repo))
        (self.repo / "x.py").write_text("x = 1\n")
        (self.repo / "AGENTS.md").write_text("Project rules\n")
        (self.repo / ".git" / "info" / "exclude").write_text("/AGENTS.md\n/docs/agents\nprepared.flag\nok.flag\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "master")
        fake = self.dir / "hermes"
        fake.write_text(f"#!{sys.executable}\n{FAKE_HERMES}")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.board = self.dir / "board.json"
        self.log = self.dir / "kanban.log"
        for key, value in (("HARNESS_HERMES", str(fake)), ("FAKE_BOARD", str(self.board)),
                           ("FAKE_KANBAN_LOG", str(self.log))):
            os.environ[key] = value
            self.addCleanup(os.environ.pop, key, None)
        self.state_dir = self.dir / "state"
        self.project = Project(name="p", repo=str(self.repo), key="nt", target="master", delivery="pr",
                               branch_type="feat", prepare="touch prepared.flag", verify="test -f ok.flag",
                               roles=plain_graph(),
                               notes="Run the tests with make test.",
                               areas=({"name": "backend", "paths": ["x.py"], "reviewers": ["alice"]},),
                               labels=({"label": "backend only", "requires": ["backend"]},),
                               statuses={"started": "in-progress", "pr_open": "pr-review", "fix": "fix",
                                         "published": "pr-review", "merged": "deployed-for-testing"})
        self.tracker = FakeTracker()
        self.sent, self.opened = [], []

    # ---- helpers

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def board_set(self, task_id, status, runs=None, events=()):
        if runs is None:
            runs = []
        if not runs or all(run.get('profile') == 'reviewer' for run in runs):
            runs = [{'profile': 'worker', 'outcome': 'review_requested', 'summary': 'Done',
                     'metadata': {'pr_text': '## What changed\n- X is cached now.\n\n## Checks\n- Tests passed.'}}, *runs]
        tasks = json.loads(self.board.read_text())
        tasks[task_id].update(task={**tasks[task_id]["task"], "id": task_id, "status": status}, runs=list(runs),
                              events=list(events))
        self.board.write_text(json.dumps(tasks))

    def work(self, s, ok=True):
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 2\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "-m", "perf(x): make x fast [NT-7]")
        if ok:
            (tree / "ok.flag").write_text("")   # an ignored file the verify command looks for

    def retry(self, s):
        """A worker round that ends on a new commit, as a fix task does."""
        git(s["worktree"], *ID, "commit", "-q", "--allow-empty", "-m", "fix(x): another try [NT-7]")

    def open_pr(self, **kw):
        self.opened.append(kw)
        return "https://pr/1"

    def deliver(self, run_id="nt-7"):
        return kanban_run.deliver(self.project, self.state_dir, run_id, self.tracker, self.sent.append,
                                  open_pr=self.open_pr)

    # ---- start

    def test_the_task_goes_to_the_chosen_profiles_and_the_body_says_who_does_what(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="claude-work", reviewer="codex")
        create = self.calls()[0]
        self.assertEqual(create[create.index("--assignee") + 1], "claude-work")
        body = create[create.index("--body") + 1]
        self.assertIn('reviewer "codex"', body)
        self.assertIn("- claude-work: worker, follow ", body)
        self.assertIn("- codex: reviewer, follow ", body)
        self.assertIn("roles/worker.md", body)
        self.assertIn("roles/reviewer.md", body)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["worker"], "claude-work")

    def test_start_makes_the_branch_worktree_and_board_task(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        tree = Path(s["worktree"])
        self.assertEqual(s["branch"], "feat/nt-7/make-x-fast")
        self.assertEqual(git(tree, "rev-parse", "--abbrev-ref", "HEAD"), "feat/nt-7/make-x-fast")
        self.assertFalse((tree / "AGENTS.md").is_symlink())            # a copy: Hermes skips links out of the root
        self.assertEqual((tree / "AGENTS.md").read_text(), "Project rules\n")
        self.assertTrue((tree / "prepared.flag").exists())
        create = self.calls()[0]
        self.assertEqual(create[:2], ["kanban", "create"])
        self.assertEqual(create[create.index("--assignee") + 1], "worker")
        self.assertEqual(create[create.index("--workspace") + 1], f"dir:{tree}")
        body = create[create.index("--body") + 1]
        self.assertIn("## Scope\n- Make X fast.", body)
        self.assertIn('reviewer "reviewer"', body)
        self.assertIn("Never push", body)
        self.assertIn("verdict `split`", body)          # a too big card stops before code, for the architect
        self.assertIn("never block it", body)
        self.assertIn("Run the tests with make test.", body)
        self.assertEqual((s["phase"], s["tasks"]), ("RUNNING", ["t_1"]))

    def test_a_second_start_of_the_same_card_is_refused(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        with self.assertRaisesRegex(kanban_run.KanbanError, "already has a kanban run"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")

    def test_a_closed_card_is_refused(self):
        self.tracker.issues[7]["state"] = "closed"
        with self.assertRaisesRegex(kanban_run.KanbanError, "closed"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")

    # ---- deliver

    def test_nothing_happens_while_the_board_task_runs(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "review")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])

    def sweep(self):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.open_pr, latest_release=lambda project: None)

    def test_an_archived_board_task_turns_its_run_into_waiting_for_the_owner(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "archived")
        self.assertEqual(self.sweep(), {"nt-7": "WAITING_OWNER"})
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s["error"]), ("WAITING_OWNER", "board task t_1 archived while RUNNING"))
        self.assertEqual(self.opened, [])

    def test_a_done_board_task_still_goes_through_delivery(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        self.assertEqual(self.sweep(), {"nt-7": "PR_OPEN"})

    def test_pr_text_is_separate_from_owner_summary(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested",
                                             "summary": "Изменения готовы", "metadata": {"pr_text": "## What changed\n- Cache X.\n\n## Checks\n- Tests passed."}}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertIn("Cache X.", self.opened[0]["body"])
        self.assertNotIn("Изменения", self.opened[0]["body"])

    # ---- the PR text of a run: any board task of it

    def second_task(self, s, runs):
        """A later board task of the run (a service task, a fix round) with the given runs."""
        created = json.loads(kanban_run.kanban("create", "service task", "--json"))
        s["tasks"].append(created["id"])
        kanban_run.save(self.state_dir, s)
        self.board_set(created["id"], "done", runs=runs)
        return created["id"]

    NO_TEXT = [{"profile": "worker", "outcome": "review_requested", "metadata": {"items": []}}]

    def worker_text(self, text):
        return [{"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": text}}]

    def test_the_pr_text_of_an_earlier_task_is_used_when_the_last_one_has_none(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=self.worker_text("## What changed\n- Cached X.\n\n## Checks\n- Passed."))
        self.second_task(s, self.NO_TEXT)
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertIn("Cached X.", self.opened[0]["body"])

    def test_a_newer_pr_text_wins_over_an_earlier_one(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=self.worker_text("## What changed\n- Old text.\n\n## Checks\n- Passed."))
        self.second_task(s, self.worker_text("## What changed\n- Newer text.\n\n## Checks\n- Passed."))
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertIn("Newer text.", self.opened[0]["body"])
        self.assertNotIn("Old text.", self.opened[0]["body"])

    def test_the_newest_handoff_wins_even_when_an_earlier_task_has_it(self):
        def timed(text, started):
            return [{"profile": "worker", "outcome": "review_requested", "started_at": started, "metadata": {"pr_text": text}}]
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=timed("## What changed\n- Later text.\n\n## Checks\n- Passed.", 1100))
        self.second_task(s, timed("## What changed\n- Earlier text.\n\n## Checks\n- Passed.", 1000))
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertIn("Later text.", self.opened[0]["body"])
        self.assertNotIn("Earlier text.", self.opened[0]["body"])

    def test_no_pr_text_in_any_task_still_goes_back_to_the_worker(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=self.NO_TEXT)
        self.second_task(s, self.NO_TEXT)
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.opened, [])

    def test_a_reviewers_pr_text_is_not_taken_for_the_workers(self):
        runs = [{"profile": "reviewer", "outcome": "review_requested", "metadata": {"pr_text": "## What changed\n- Reviewer."}}]
        self.assertIsNone(kanban_run.handoff([{"runs": runs}], "worker"))

    def test_handoff_takes_the_newest_run_by_start_time_across_tasks(self):
        def run(text, started):
            return {"profile": "worker", "outcome": "review_requested", "started_at": started, "metadata": {"pr_text": text}}
        shown = [{"runs": [run("late", 30)]}, {"runs": [run("early", 10), run("mid", 20)]}]
        self.assertEqual(kanban_run.handoff(shown, "worker"), "late")
        self.assertEqual(kanban_run.handoff({"runs": [run("a", 1), run("b", 2)]}, "worker"), "b")

    # ---- the PR body

    def test_a_pr_text_that_starts_with_the_card_link_gets_no_second_link(self):
        text = "[NT-7](https://tracker/t/7)\n\n## What changed\n- X."
        body = kanban_run.pr_body("NT-7", "https://tracker/t/7", text, "pytest", None)
        self.assertEqual(body.count("https://tracker/t/7"), 1)
        self.assertTrue(body.startswith("[NT-7](https://tracker/t/7)"))
        self.assertIn("passed (exit 0)", body)

    def test_a_pr_text_that_links_another_card_keeps_the_own_link_line(self):
        body = kanban_run.pr_body("NT-7", "https://tracker/t/7", "[NT-8](https://tracker/t/8)\n\n- X.", None, None)
        self.assertTrue(body.startswith("[NT-7](https://tracker/t/7)\n"))

    def test_a_leading_title_line_is_not_in_the_body(self):
        text = "Title: feat: cache X [NT-7]\n\n[NT-7](https://tracker/t/7)\n\n## What changed\n- X."
        body = kanban_run.pr_body("NT-7", "https://tracker/t/7", text, None, None)
        self.assertNotIn("Title:", body)
        self.assertEqual(body.count("https://tracker/t/7"), 1)
        self.assertEqual(kanban_run.pr_body("NT-7", "", "Title: t\n\n- X.", None, None).count("Title"), 0)

    def test_a_title_line_not_at_the_start_stays(self):
        body = kanban_run.pr_body("NT-7", "", "- X.\n\nTitle: kept", None, None)
        self.assertIn("Title: kept", body)

    def test_a_text_without_a_link_gets_the_card_link_line(self):
        body = kanban_run.pr_body("NT-7", "https://tracker/t/7", "## What changed\n- X.", None, None)
        self.assertTrue(body.startswith("[NT-7](https://tracker/t/7)\n"))

    def test_the_clone_path_in_a_pr_text_becomes_relative(self):
        text = f"- `{self.repo}/.venv/bin/python -m pytest` passed in {self.repo}."
        body = kanban_run.pr_body("NT-7", "", text, None, None, repo=str(self.repo))
        self.assertIn("`.venv/bin/python -m pytest` passed in .", body)
        self.assertNotIn(str(self.repo), body)

    def test_the_home_directory_becomes_a_tilde(self):
        home = str(Path.home())
        body = kanban_run.pr_body("NT-7", "", "- X.", f"cd {home} && pytest", None, repo=str(self.repo))
        self.assertIn("cd ~ && pytest", body)

    def test_another_home_path_in_a_pr_text_is_refused(self):
        for path in (f"{Path.home()}/projects/other/.venv/bin/python", "/home/someone/x/y"):
            with self.subTest(path=path):
                with self.assertRaises(kanban_run.KanbanError):
                    kanban_run.pr_body("NT-7", "", f"- ran {path}", None, None, repo=str(self.repo))

    def test_a_pr_text_with_another_home_path_sends_the_run_back_to_the_worker(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        text = f"## What changed\n- ran {Path.home()}/projects/other/x"
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested",
                                             "summary": "Done", "metadata": {"pr_text": text}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.opened, [])

    # ---- the branch moved on the remote before the push

    def push_elsewhere(self, branch, name, content):
        """Another clone adds a commit to `branch` on origin (the stack sync, a colleague)."""
        other = self.dir / f"other-{name}"
        git(self.dir, "clone", "-q", str(self.dir / "origin.git"), str(other))
        remote = git(other, "branch", "-r").split()
        git(other, "checkout", "-q", "-B", "tmp", f"origin/{branch if f'origin/{branch}' in remote else 'master'}")
        (other / name).write_text(content)
        git(other, "add", name)
        git(other, *ID, "commit", "-q", "-m", f"chore: {name}")
        git(other, "push", "-q", "origin", f"tmp:refs/heads/{branch}")

    def test_a_card_branch_that_moved_on_the_remote_is_merged_before_the_push(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        self.push_elsewhere(s["branch"], "sync.txt", "from the sync\n")
        self.assertEqual(self.deliver(), "PR_OPEN")
        origin = self.dir / "origin.git"
        self.assertEqual(git(origin, "show", f"{s['branch']}:sync.txt"), "from the sync")
        self.assertEqual(git(origin, "show", f"{s['branch']}:x.py"), "x = 2")
        self.assertEqual(len(git(origin, "rev-list", "--merges", f"{s['branch']}").split()), 1)

    def test_a_card_branch_that_conflicts_with_the_remote_goes_back_to_the_worker(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        self.push_elsewhere(s["branch"], "x.py", "x = 9\n")
        before = git(self.dir / "origin.git", "rev-parse", s["branch"])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.opened, [])
        self.assertEqual(git(self.dir / "origin.git", "rev-parse", s["branch"]), before)
        self.assertEqual(git(s["worktree"], "status", "--porcelain"), "")

    def test_script_validation_known_unknown_and_mixed(self):
        for code, text in [('en', 'Changed cache. Исправлено.'), ('ru', 'Исправлено и проверено. Tests passed.'),
                           ('ja', '修正しました'), ('zz', 'Исправлено')]:
            with self.subTest(code=code):
                self.assertIsNone(kanban_run.pr_text_problem(text, code))
        for code, text in [('en', 'Проверка исправлена'), ('ru', 'Changed the cache'),
                           ('el', 'Исправлено'), ('ja', 'Исправлено')]:
            with self.subTest(code=code):
                self.assertIsNotNone(kanban_run.pr_text_problem(text, code))

    def test_unknown_language_keeps_english_service_labels(self):
        self.assertIn('passed (exit 0)', kanban_run.pr_body('X-1', '', 'Text', 'pytest', None))
        self.assertIn('No project check is configured.', kanban_run.pr_body('X-1', '', 'Text', None, None))

    def test_missing_pr_text_does_not_open_pr(self):
        self.assert_pr_text_refused(None)

    def test_cyrillic_pr_text_does_not_open_english_pr(self):
        self.assert_pr_text_refused("## What changed\n- Исправлено\n\n## Checks\n- Проверено")

    def assert_pr_text_refused(self, text):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested",
                                             "summary": "Готово", "metadata": {"pr_text": text}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.opened, [])
        self.assertNotIn("feat/nt-7/make-x-fast", git(self.dir / "origin.git", "branch"))

    def test_russian_pr_text_is_accepted_for_russian_colleagues(self):
        from dataclasses import replace
        self.project = replace(self.project, language={"owner": "ru", "colleagues": "ru"})
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested",
                                             "summary": "Готово", "metadata": {"pr_text": "## Изменения\n- Исправлено\n\n## Проверки\n- Успешно"}}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertIn("Исправлено", self.opened[0]["body"])
        self.assertIn("passed (exit 0)", self.opened[0]["body"])

    def test_corrected_pr_text_after_failed_check_is_used(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s, ok=False)
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": "Old text"}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        (Path(s["worktree"]) / "ok.flag").write_text("")
        self.board_set("t_2", "done", runs=[{"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": "## What changed\n- Corrected.\n\n## Checks\n- Passed."}}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertIn("Corrected.", self.opened[0]["body"])
        body = next(call[call.index("--body") + 1] for call in self.calls() if call[:2] == ["kanban", "create"] and "fix: the project check" in call[2])
        self.assertIn("metadata.pr_text", body)

    def test_done_and_verified_opens_the_pr(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested",
                                             "summary": "X is cached now.",
                                             "metadata": {"pr_text": "## What changed\n- X is cached now.\n\n## Checks\n- Tests passed."}}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        pr = self.opened[0]
        self.assertEqual((pr["base"], pr["head"], pr["title"]), ("master", "feat/nt-7/make-x-fast",
                                                                 "perf: make x fast [NT-7]"))
        self.assertTrue(pr["body"].startswith("[NT-7](https://tracker/t/7)\n\n## What changed\n- X is cached now."))
        self.assertIn("`test -f ok.flag` — passed (exit 0).", pr["body"])
        self.assertNotIn("## Notes", pr["body"])
        self.assertIn("X is cached now.", pr["body"])
        self.assertEqual((pr["labels"], pr["reviewers"]), (["backend only"], ["alice"]))
        self.assertIn("feat/nt-7/make-x-fast", git(self.dir / "origin.git", "branch"))
        self.assertIn("✅ NT-7 «Make X fast»: PR открыт https://pr/1", self.sent[-1])

    def test_an_open_pr_set_to_ask_waits_for_yes_and_does_not_check_twice(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        answers = iter(["wait", "go"])
        asked = []
        def gate(project, action, subject, **kw):
            asked.append((action, subject, kw["title"]))
            return next(answers)
        deliver = lambda: kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                             open_pr=self.open_pr, gate=gate)
        self.assertEqual(deliver(), "RUNNING")
        self.assertEqual(self.opened, [])
        self.assertNotIn("feat/nt-7/make-x-fast", git(self.dir / "origin.git", "branch"))   # nothing pushed yet
        (Path(s["worktree"]) / "ok.flag").unlink()        # a second check would fail now: it must not run again
        self.assertEqual(deliver(), "PR_OPEN")
        self.assertEqual(asked[0][0], "open_pr")
        self.assertTrue(asked[0][1].startswith("nt-7@"))
        self.assertIn("NT-7", asked[0][2])

    def test_an_open_pr_the_owner_declines_stops_the_run(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        phase = kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                   open_pr=self.open_pr, gate=lambda *a, **k: "stop")
        self.assertEqual(phase, "DECLINED")
        self.assertEqual(self.opened, [])

    def test_a_card_cut_from_an_older_release_opens_its_pr_against_the_newest(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        phase = kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                   open_pr=self.open_pr, latest="release-26-11", is_ancestor=lambda repo, o, n: True)
        self.assertEqual((phase, self.opened[0]["base"]), ("PR_OPEN", "release-26-11"))

    def test_a_card_whose_release_the_newest_does_not_contain_opens_no_pr(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        phase = kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                   open_pr=self.open_pr, latest="release-26-11", is_ancestor=lambda repo, o, n: False)
        self.assertEqual((phase, self.opened), ("WAITING_OWNER", []))
        self.assertIn("release-26-11", self.sent[-1])

    def test_a_failed_check_goes_back_to_the_worker_then_to_the_owner(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s, ok=False)
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        fix = self.calls()[-1]
        self.assertEqual(fix[fix.index("--parent") + 1], "t_1")
        self.assertIn("project check failed", fix[fix.index("--body") + 1])
        for task_id in ("t_2", "t_3"):
            self.retry(s)
            self.board_set(task_id, "done")
            phase = self.deliver()
        self.assertEqual(phase, "WAITING_OWNER")
        self.assertIn("падает и после 2 исправлений", self.sent[-1])
        self.assertEqual(self.opened, [])

    def test_uncommitted_changes_are_not_delivered(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        (Path(s["worktree"]) / "x.py").write_text("x = 3\n")
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.opened, [])

    def test_a_block_the_agent_asked_for_goes_to_triage_not_to_the_owner(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "blocked", events=[{"kind": "blocked", "payload": {"reason": "Which cache?"}}])
        self.deliver()
        self.assertEqual(self.sent, [])
        self.assertEqual(kanban_run.agent_blocks(self.state_dir, self.project, board=lambda task_id: json.loads(self.board.read_text())[task_id]),
                         [{"run": "nt-7", "task": "t_1", "ref": "NT-7", "title": "Make X fast", "worker": "worker",
                           "reviewer": "reviewer", "worktree": str(self.repo / ".worktrees" / "nt-7"),
                           "reason": "Which cache?"}])

    def test_a_blocked_board_task_the_board_made_itself_is_in_triage_too(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "running")
        listed = [{"id": "t_1", "title": "NT-7 Make X fast", "assignee": "worker", "status": "running"},
                  {"id": "t_9", "title": "Bound the buffer", "assignee": "codex", "status": "blocked"}]
        shown = {"t_9": {"task": {"id": "t_9", "status": "blocked", "workspace_path": "/w/pr9"},
                         "events": [{"kind": "blocked", "payload": {"reason": "Which overflow policy?"}}]}}
        [orphan] = kanban_run.board_blocks(self.state_dir, listed=lambda: listed, board=lambda task_id: shown[task_id])
        self.assertEqual((orphan["task"], orphan["title"], orphan["worker"], orphan["reason"], orphan["worktree"]),
                         ("t_9", "Bound the buffer", "codex", "Which overflow policy?", "/w/pr9"))

    def test_a_blocked_task_that_a_run_covers_or_that_the_owner_paused_is_not_listed_twice(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        listed = [{"id": "t_1", "title": "NT-7", "assignee": "worker", "status": "blocked"}]
        self.assertEqual(kanban_run.board_blocks(self.state_dir, listed=lambda: listed, board=lambda i: {}), [])
        s["phase"] = "PAUSED"
        s["tasks"] = ["t_1"]
        kanban_run.save(self.state_dir, s)
        self.assertEqual(kanban_run.board_blocks(self.state_dir, listed=lambda: listed, board=lambda i: {}), [])

    def test_a_blocked_card_whose_parents_have_open_prs_is_ready_to_restart(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        waiter = kanban_run.load(self.state_dir, "nt-7")
        parent = dict(waiter, id="nt-8", ref="NT-8", number=8, tasks=["t_2"], phase="PR_OPEN",
                      pr="https://github.com/o/r/pull/497")
        kanban_run.save(self.state_dir, parent)
        shown = {"t_1": {"task": {"status": "blocked"}, "parents": ["t_2"]}, "t_2": {"task": {"status": "running"}}}
        self.assertEqual(kanban_run.ready_waiters(self.state_dir, board=lambda i: shown[i]),
                         [{"run": "nt-7", "ref": "NT-7", "waits_on": ["NT-8"], "prs": [497]}])
        parent["phase"] = "RUNNING"
        kanban_run.save(self.state_dir, parent)
        self.assertEqual(kanban_run.ready_waiters(self.state_dir, board=lambda i: shown[i]), [])
        shown["t_1"]["parents"] = []      # blocked with a question, not a wait: left to the orchestrator
        parent["phase"] = "PR_OPEN"
        kanban_run.save(self.state_dir, parent)
        self.assertEqual(kanban_run.ready_waiters(self.state_dir, board=lambda i: shown[i]), [])

    def test_a_run_that_is_not_blocked_by_the_agent_is_not_in_triage(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "running")
        self.assertEqual(kanban_run.agent_blocks(self.state_dir, self.project, board=lambda task_id: json.loads(self.board.read_text())[task_id]), [])
        self.board_set("t_1", "blocked", events=[self.CRASH])
        self.assertEqual(kanban_run.agent_blocks(self.state_dir, self.project, board=lambda task_id: json.loads(self.board.read_text())[task_id]), [])

    CRASH = {"kind": "gave_up", "payload": {"trigger_outcome": "crashed", "error": "pid 1 exited with code 130"}}

    def test_a_crashed_run_is_unblocked_by_itself_and_the_owner_is_not_asked(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "blocked", events=[self.CRASH])
        self.deliver()
        self.assertIn(["kanban", "unblock", "t_1"], self.calls())
        self.assertEqual(self.sent, [])
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["crash_unblocks"], 1)

    def test_a_block_the_agent_asked_for_is_never_unblocked_by_itself(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "blocked", events=[self.CRASH, {"kind": "blocked", "payload": {"reason": "Which cache?"}}])
        self.deliver()
        self.assertNotIn(["kanban", "unblock", "t_1"], self.calls())
        self.assertEqual(self.sent, [])

    def test_a_run_that_keeps_crashing_stops_after_three_unblocks_and_goes_to_triage(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        for _ in range(5):
            self.board_set("t_1", "blocked", events=[self.CRASH])
            self.deliver()
        self.assertEqual(self.calls().count(["kanban", "unblock", "t_1"]), 3)
        self.assertEqual(self.sent, [])
        [blocked] = kanban_run.agent_blocks(self.state_dir, self.project, board=lambda task_id: json.loads(self.board.read_text())[task_id],
                                            crashes_too=True)
        self.assertIn("exited with code 130", blocked["reason"])

    def test_a_stacked_run_opens_its_pr_against_the_parent_branch(self):
        parent = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(parent)
        self.board_set("t_1", "done")
        self.deliver()
        child = kanban_run.start(self.project, 8, self.state_dir, self.tracker, on="nt-7", worker="worker", reviewer="reviewer")
        self.assertEqual(child["base"], "origin/feat/nt-7/make-x-fast")
        tree = Path(child["worktree"])
        (tree / "y.py").write_text("y = 1\n")
        git(tree, "add", "y.py")
        git(tree, *ID, "commit", "-q", "-m", "feat(y): use x [NT-8]")
        (tree / "ok.flag").write_text("")
        self.board_set("t_2", "done")
        self.assertEqual(self.deliver("nt-8"), "PR_OPEN")
        self.assertEqual(self.opened[-1]["base"], "feat/nt-7/make-x-fast")
        self.assertIn("## Notes\n- Stacked on https://pr/1: merge that PR first.", self.opened[-1]["body"])
        saved = kanban_run.load(self.state_dir, child['id'])
        self.assertEqual((saved['pr_link'], saved['pr_stacked']), ('https://tracker/t/8', 'https://pr/1'))

    def test_a_card_stacked_on_two_open_prs_branches_from_the_lower_and_merges_the_other(self):
        for name, file in (("feat/a", "a.py"), ("feat/b", "b.py")):
            git(self.repo, "checkout", "-q", "-b", name, "master")
            (self.repo / file).write_text("1\n")
            git(self.repo, "add", file)
            git(self.repo, *ID, "commit", "-q", "-m", name)
            git(self.repo, "push", "-q", "origin", name)
        git(self.repo, "checkout", "-q", "master")
        heads = {"5": "OPEN feat/a", "6": "OPEN feat/b"}
        original = kanban_run.gh
        kanban_run.gh = lambda *args, cwd=None: heads[args[2]]
        self.addCleanup(setattr, kanban_run, "gh", original)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, on_prs=[6, 5], worker="worker", reviewer="reviewer")
        tree = Path(s["worktree"])
        self.assertEqual(s["base"], "origin/feat/a")
        self.assertTrue((tree / "a.py").exists() and (tree / "b.py").exists())
        # the brief names the commit the worktree starts at, the stacked PRs already merged in, so the worker
        # does not stop on a HEAD that differs from the lower PR's head
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertIn(f"starts at {git(tree, 'rev-parse', '--short', 'HEAD')}: the head of PR #5 with PR #6 merged in",
                      body)
        self.work(s)
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(self.opened[-1]["base"], "feat/a")
        self.assertIn("## Notes\n- Stacked on #5, #6", self.opened[-1]["body"])
        # the title is the card's own commit, never a merged PR's first commit
        self.assertEqual(self.opened[-1]["title"], "perf: make x fast [NT-7]")

    def stacked_on_a(self):
        git(self.repo, "checkout", "-q", "-b", "feat/a", "master")
        (self.repo / "a.py").write_text("1\n")
        git(self.repo, "add", "a.py")
        git(self.repo, *ID, "commit", "-q", "-m", "feat/a")
        git(self.repo, "push", "-q", "origin", "feat/a")
        git(self.repo, "checkout", "-q", "master")
        original = kanban_run.gh
        kanban_run.gh = lambda *args, cwd=None: "OPEN feat/a"
        self.addCleanup(setattr, kanban_run, "gh", original)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, on_prs=[5], worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        return s

    def test_a_run_stacked_on_a_merged_pr_with_a_deleted_branch_opens_its_pr_against_the_target(self):
        self.stacked_on_a()
        git(self.repo, "merge", "-q", "feat/a")                 # the lower PR merged into the target
        git(self.repo, "push", "-q", "origin", "master")
        git(self.repo, "push", "-q", "origin", ":feat/a")       # and its branch was deleted
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(self.opened[-1]["base"], "master")
        saved = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((saved["base"], saved["stacked_prs"]), ("origin/master", []))
        self.assertNotIn("Stacked on", self.opened[-1]["body"])

    def test_a_run_stacked_on_a_branch_still_on_the_remote_keeps_its_stack(self):
        self.stacked_on_a()
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(self.opened[-1]["base"], "feat/a")
        saved = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((saved["base"], [p["number"] for p in saved["stacked_prs"]]), ("origin/feat/a", [5]))

    def test_prs_that_do_not_merge_are_left_to_the_worker_with_the_conflict_named(self):
        for name, text in (("feat/a", "from a\n"), ("feat/b", "from b\n"), ("feat/c", "c\n")):
            git(self.repo, "checkout", "-q", "-b", name, "master")
            (self.repo / ("same.py" if name != "feat/c" else "c.py")).write_text(text)
            git(self.repo, "add", "-A")
            git(self.repo, *ID, "commit", "-q", "-m", name)
            git(self.repo, "push", "-q", "origin", name)
        git(self.repo, "checkout", "-q", "master")
        heads = {"5": "OPEN feat/a", "6": "OPEN feat/b", "7": "OPEN feat/c"}
        original = kanban_run.gh
        kanban_run.gh = lambda *args, cwd=None: heads[args[2]]
        self.addCleanup(setattr, kanban_run, "gh", original)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, on_prs=[5, 6, 7], worker="worker",
                             reviewer="reviewer")
        tree = Path(s["worktree"])
        self.assertTrue(Path(git(tree, "rev-parse", "--git-path", "MERGE_HEAD")).exists() or
                        (tree / git(tree, "rev-parse", "--git-path", "MERGE_HEAD")).exists())
        self.assertEqual(s["merging"][0], {"number": 6, "branch": "feat/b", "conflicts": ["same.py"]})
        self.assertEqual([m["number"] for m in s["merging"]], [6, 7])
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertIn("## Finish the merges first", body)
        self.assertIn("`git merge origin/feat/b` (PR #6); it conflicts in: same.py", body)
        self.assertIn("Then `git merge origin/feat/c` (PR #7)", body)

    def test_a_failing_regenerate_command_leaves_the_real_conflict_to_the_worker_at_card_start(self):
        for name, text in (("feat/a", "from a\n"), ("feat/b", "from b\n")):
            git(self.repo, "checkout", "-q", "-b", name, "master")
            (self.repo / "pnpm-lock.yaml").write_text(text)
            git(self.repo, "add", "-A")
            git(self.repo, *ID, "commit", "-q", "-m", name)
            git(self.repo, "push", "-q", "origin", name)
        git(self.repo, "checkout", "-q", "master")
        heads = {"5": "OPEN feat/a", "6": "OPEN feat/b"}
        original = kanban_run.gh
        kanban_run.gh = lambda *args, cwd=None: heads[args[2]]
        self.addCleanup(setattr, kanban_run, "gh", original)
        rules = ({"paths": ("pnpm-lock.yaml",), "command": "echo junk > other.txt; exit 3"},)
        project = Project(**{**self.project.__dict__, "regenerate_on_conflict": rules})
        s = kanban_run.start(project, 7, self.state_dir, self.tracker, on_prs=[5, 6], worker="worker", reviewer="reviewer")
        tree = Path(s["worktree"])
        self.assertEqual(s["merging"][0], {"number": 6, "branch": "feat/b", "conflicts": ["pnpm-lock.yaml"]})
        self.assertEqual(sorted(line.split()[2] for line in git(tree, "ls-files", "-u").splitlines()), ["2", "3"])       # an add/add conflict has no base stage
        text = (tree / "pnpm-lock.yaml").read_text()
        self.assertTrue("from a" in text and "from b" in text and "<<<<<<<" in text)
        self.assertFalse((tree / "other.txt").exists())          # the failed command's side effects are undone

    def test_stacked_prs_that_merge_cleanly_need_no_merge_steps(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.assertEqual(s["merging"], [])
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertNotIn("Finish the merges", body)

    # ---- tracker statuses

    def test_the_card_moves_to_in_progress_when_its_run_starts_and_to_pr_review_when_the_pr_opens(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.assertEqual(self.tracker.moves, [(7, "in-progress")])
        self.work(s)
        self.board_set("t_1", "done")
        self.deliver()
        self.assertEqual(self.tracker.moves, [(7, "in-progress"), (7, "pr-review")])

    def test_a_project_without_statuses_moves_nothing(self):
        project = Project(**{**self.project.__dict__, "statuses": {}})
        kanban_run.start(project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.assertEqual(self.tracker.moves, [])

    def test_a_tracker_that_cannot_move_a_card_is_skipped_and_a_failed_move_does_not_stop_the_run(self):
        class Plain(FakeTracker):
            set_status = None
        kanban_run.start(self.project, 7, self.state_dir, Plain(), worker="worker", reviewer="reviewer")

        class Failing(FakeTracker):
            def set_status(self, number, slug):
                raise OSError("tracker down")
        s = kanban_run.start(self.project, 8, self.state_dir, Failing(), worker="worker", reviewer="reviewer")
        self.assertEqual(s["phase"], "RUNNING")

    def test_a_merged_pr_moves_its_card_once(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        self.deliver()
        self.tracker.moves.clear()
        states = {"https://pr/1": "MERGED"}
        for _ in range(2):
            kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                             open_pr=self.open_pr, pr_view=lambda repo, url: {"state": states[url]})
        self.assertEqual(self.tracker.moves, [(7, "deployed-for-testing")])
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["phase"], "MERGED")

    def test_an_open_pr_keeps_its_phase_and_its_card_where_it_is(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        self.deliver()
        self.tracker.moves.clear()
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         open_pr=self.open_pr, pr_view=lambda repo, url: {"state": "OPEN"})
        self.assertEqual((self.tracker.moves, kanban_run.load(self.state_dir, "nt-7")["phase"]), ([], "PR_OPEN"))

    def opened_run(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        self.deliver()
        self.merged = []

    def sweep_with(self, view, gate, fast_forward=None):
        info = {"state": "OPEN", "isDraft": False, "reviewDecision": "APPROVED", "mergeStateStatus": "CLEAN",
                "baseRefName": "master", "headRefOid": "abc123def456", "number": 1}
        info.update(view)
        asked = []
        def ask(project, action, subject, **kw):
            asked.append((action, subject))
            return gate
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         open_pr=self.open_pr, pr_view=lambda repo, url: info, gate=ask,
                         merge=lambda repo, number, sha: self.merged.append((number, sha)),
                         fast_forward=fast_forward or (lambda repo, branch: ("current", "")),
                         pick=getattr(self, "pick", None))
        return asked

    def test_an_own_merge_is_followed_by_the_clone_in_the_same_pass(self):
        self.opened_run()
        followed = []
        follow = lambda repo, branch: followed.append((repo, branch)) or ("updated", "")
        self.sweep_with({}, "go", follow)
        self.assertEqual(self.merged, [(1, "abc123def456")])
        self.assertEqual(followed, [(str(self.repo), "master")])
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["phase"], "MERGED")
        self.sweep_with({"state": "MERGED"}, "go", follow)
        self.assertEqual(followed, [(str(self.repo), "master")])

    def test_an_approved_green_pr_on_the_release_asks_to_merge_and_merges_its_reviewed_head(self):
        self.opened_run()
        self.assertEqual(self.sweep_with({}, "wait"), [("merge", "1@abc123def456")])
        self.assertEqual(self.merged, [])
        self.sweep_with({}, "go")
        self.assertEqual(self.merged, [(1, "abc123def456")])
        self.assertIn("смерж", self.sent[-1])

    def release_sweep(self, view, latest, ancestor=True, gate="go"):
        info = {"state": "OPEN", "isDraft": False, "reviewDecision": "APPROVED", "mergeStateStatus": "CLEAN",
                "baseRefName": "release-19-11", "headRefOid": "abc123def456", "number": 1}
        info.update(view)
        self.retargeted, asked = [], []
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         open_pr=self.open_pr, pr_view=lambda repo, url: info,
                         gate=lambda project, action, subject, **kw: asked.append(action) or gate,
                         merge=lambda repo, number, sha: self.merged.append((number, sha)),
                         latest_release=lambda project: latest, is_ancestor=lambda repo, old, new: ancestor,
                         retarget=lambda repo, number, base: self.retargeted.append((number, base)))
        return asked

    def test_a_pr_on_an_older_release_moves_to_the_newest_and_is_never_merged_into_the_old_one(self):
        self.opened_run()
        self.project = Project(**{**self.project.__dict__, "target": "release-*"})
        self.assertEqual(self.release_sweep({}, "release-26-11"), [])
        self.assertEqual((self.retargeted, self.merged), ([(1, "release-26-11")], []))
        self.assertIn("release-26-11", self.sent[-1])

    def test_an_old_release_the_newest_does_not_contain_stops_with_one_message(self):
        self.opened_run()
        self.project = Project(**{**self.project.__dict__, "target": "release-*"})
        for _ in range(2):
            self.release_sweep({}, "release-26-11", ancestor=False)
        self.assertEqual((self.retargeted, self.merged), ([], []))
        self.assertEqual(sum("release-19-11" in line for line in self.sent), 1)

    def test_a_pr_on_the_newest_release_is_offered_for_merge(self):
        self.opened_run()
        self.project = Project(**{**self.project.__dict__, "target": "release-*"})
        self.assertEqual(self.release_sweep({"baseRefName": "release-26-11"}, "release-26-11"), ["merge"])
        self.assertEqual(self.merged, [(1, "abc123def456")])

    def test_a_pr_that_is_not_ready_is_not_offered_for_merge(self):
        self.opened_run()
        for view in ({"reviewDecision": "CHANGES_REQUESTED"}, {"reviewDecision": None}, {"mergeStateStatus": "BLOCKED"},
                     {"mergeStateStatus": "UNSTABLE"}, {"isDraft": True}, {"baseRefName": "feat/a"}):
            with self.subTest(view=view):
                self.assertEqual(self.sweep_with(view, "go"), [])
        self.assertEqual(self.merged, [])

    def review(self, login, state, oid="abc123def456"):
        return {"author": {"login": login}, "state": state, "commit": {"oid": oid}}

    def test_a_pr_without_a_review_decision_is_offered_when_its_reviews_approve_the_head(self):
        """A release branch without a review rule gives reviewDecision empty, approval or not (gh pr view, PR 456)."""
        self.opened_run()
        view = {"reviewDecision": "", "reviews": [self.review("a", "CHANGES_REQUESTED"), self.review("b", "COMMENTED"),
                                                   self.review("a", "APPROVED")]}
        self.assertEqual(self.sweep_with(view, "go"), [("merge", "1@abc123def456")])
        self.assertEqual(self.merged, [(1, "abc123def456")])

    def test_a_pr_without_a_review_decision_is_not_offered_unless_the_reviews_approve_its_head(self):
        self.opened_run()
        for reviews in ([], [self.review("a", "COMMENTED")], [self.review("a", "APPROVED", "oldhead")],
                        [self.review("a", "APPROVED"), self.review("b", "CHANGES_REQUESTED")],
                        [self.review("a", "APPROVED"), self.review("a", "CHANGES_REQUESTED")]):
            with self.subTest(reviews=reviews):
                self.assertEqual(self.sweep_with({"reviewDecision": "", "reviews": reviews}, "go"), [])
        self.assertEqual(self.merged, [])

    def test_the_review_decision_of_github_wins_over_the_reviews(self):
        self.opened_run()
        view = {"reviewDecision": "CHANGES_REQUESTED", "reviews": [self.review("a", "APPROVED")]}
        self.assertEqual(self.sweep_with(view, "go"), [])

    # ---- merge_approval = run_review

    def run_review_sweep(self, runs, view=None, gate="go", merge_approval="run_review"):
        """An own-account PR: GitHub shows no approval at all; the run's reviewer is on the board."""
        if not hasattr(self, "merged"):
            self.opened_run()
        self.project = Project(**{**self.project.__dict__, "merge_approval": merge_approval})
        self.board_set("t_1", "done", runs=runs)
        return self.sweep_with({"reviewDecision": "", "reviews": [], **(view or {})}, gate)

    def go(self, commit="abc123def456", started=10):
        return {"profile": "reviewer", "outcome": "completed", "started_at": started,
                "metadata": {"approved_commit": commit}}

    def test_run_review_merges_an_own_account_pr_when_the_last_go_names_its_head(self):
        self.assertEqual(self.run_review_sweep([self.go()]), [("merge", "1@abc123def456")])
        self.assertEqual(self.merged, [(1, "abc123def456")])

    def test_run_review_does_not_merge_on_a_go_for_an_older_head(self):
        self.assertEqual(self.run_review_sweep([self.go("oldhead")]), [])
        self.assertEqual(self.merged, [])

    def test_run_review_does_not_merge_without_a_go_or_after_a_later_refusal(self):
        refusal = {"profile": "reviewer", "outcome": "changes_requested", "started_at": 20, "metadata": {}}
        for runs in ([], [{"profile": "reviewer", "outcome": "completed", "started_at": 10, "metadata": {}}],
                     [self.go(), refusal], [{**self.go(), "profile": "worker"}]):
            with self.subTest(runs=runs):
                self.assertEqual(self.run_review_sweep(runs), [])
        self.assertEqual(self.merged, [])

    def test_run_review_takes_the_newest_review_when_a_new_go_follows_a_refusal(self):
        refusal = {"profile": "reviewer", "outcome": "changes_requested", "started_at": 5, "metadata": {}}
        self.assertEqual(self.run_review_sweep([refusal, self.go(started=30)]), [("merge", "1@abc123def456")])

    def test_run_review_keeps_the_checks_the_gate_and_the_open_items(self):
        for view in ({"mergeStateStatus": "BLOCKED"}, {"isDraft": True}, {"baseRefName": "feat/a"}):
            with self.subTest(view=view):
                self.assertEqual(self.run_review_sweep([self.go()], view), [])
        self.assertEqual(self.run_review_sweep([self.go()], gate="wait"), [("merge", "1@abc123def456")])
        self.assertEqual(self.merged, [])

    def test_github_mode_ignores_the_run_review(self):
        self.assertEqual(self.run_review_sweep([self.go()], merge_approval="github"), [])
        self.assertEqual(self.merged, [])

    def test_run_review_does_not_override_a_github_rejection(self):
        view = {"reviewDecision": "CHANGES_REQUESTED"}
        self.assertEqual(self.run_review_sweep([self.go()], view), [])

    def test_run_review_ignores_a_github_approval_of_the_head_without_a_go_for_it(self):
        view = {"reviewDecision": "APPROVED"}
        for runs in ([], [self.go("oldhead")]):
            with self.subTest(runs=runs):
                self.assertEqual(self.run_review_sweep(runs, view), [])
        self.assertEqual(self.merged, [])

    def test_run_review_keeps_a_github_rejection_when_the_review_decision_is_empty(self):
        view = {"reviewDecision": "", "reviews": [self.review("a", "CHANGES_REQUESTED")]}
        self.assertEqual(self.run_review_sweep([self.go()], view), [])
        self.assertEqual(self.merged, [])

    def test_run_review_is_not_confirmed_when_a_task_of_the_run_cannot_be_read(self):
        s = {"tasks": ["t_1", "t_2"], "reviewer": "reviewer"}
        board = lambda ids: [{"runs": [self.go()]}]      # t_2, which may hold a later refusal, is missing
        self.assertFalse(kanban_run.run_approved(s, {"headRefOid": "abc123def456"}, board))
        board = lambda ids: [{"runs": [self.go()]}, {"runs": []}]
        self.assertTrue(kanban_run.run_approved(s, {"headRefOid": "abc123def456"}, board))

    def test_the_brief_asks_the_reviewer_for_the_approved_commit_only_under_run_review(self):
        for mode, number, expected in (("run_review", 8, True), ("github", 7, False)):
            project = Project(**{**self.project.__dict__, "merge_approval": mode})
            kanban_run.start(project, number, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
            created = [" ".join(c) for c in self.calls() if c[:2] == ["kanban", "create"]][-1]
            self.assertEqual("approved_commit" in created, expected, mode)

    # ---- the merge condition of the workflow (core/merge_condition.py)

    HEAD = "abc123def456"

    def condition(self, **merge):
        """The project with `[workflow.merge]` set as given and the run's own approval (`approver = run`)."""
        document = workflow.build(project={"merge": {"approver": "run", **merge}}, project_name="p")
        self.project = replace(self.project, workflow=document)

    def verdict(self, verdict, head, started=10, outcome="completed", **meta):
        return {"profile": "reviewer", "outcome": outcome, "started_at": started,
                "metadata": {"verdict": verdict, "head": head, **meta}}

    def condition_sweep(self, runs=(), head=None, gate="go", **view):
        self.board_set("t_1", "done", runs=list(runs))
        return self.sweep_with({"reviewDecision": "", "reviews": [], "headRefOid": head or self.HEAD, **view}, gate)

    def test_an_orchestrator_accept_alone_merges_when_the_workflow_lists_it(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"], ["orchestrator:accept"]])
        self.assertEqual(self.condition_sweep(), [])
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(self.merged, [(1, self.HEAD)])
        self.assertEqual([r["role"] + ":" + r["verdict"] for r in kanban_run.load(self.state_dir, "nt-7")["results"]],
                         ["orchestrator:accept"])

    def test_the_shipped_defaults_merge_a_pr_with_only_an_orchestrator_accept(self):
        self.opened_run()
        self.project = replace(self.project, merge_approval="run_review")       # no `[workflow.merge]` anywhere
        self.assertEqual(self.condition_sweep(), [])
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep(gate="go"), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(self.merged, [(1, self.HEAD)])

    def test_an_accept_of_another_head_does_not_count(self):
        self.opened_run()
        self.condition(requires=[["orchestrator:accept"]])
        kanban_run.accept_head(self.state_dir, "nt-7", "01d123def456")
        self.assertEqual(self.condition_sweep(), [])

    def test_a_group_needs_all_its_pairs(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go", "orchestrator:accept"]])
        self.assertEqual(self.condition_sweep([self.verdict("go", self.HEAD)]), [])
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep([self.verdict("go", self.HEAD)]), [("merge", f"1@{self.HEAD}")])

    def test_a_later_no_go_cancels_an_earlier_go_on_the_same_head(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]])
        runs = [self.verdict("go", self.HEAD, 10), self.verdict("no_go", self.HEAD, 20)]
        self.assertEqual(self.condition_sweep(runs), [])
        self.assertEqual(self.condition_sweep([*runs, self.verdict("go", self.HEAD, 30)]),
                         [("merge", f"1@{self.HEAD}")])

    def test_a_go_only_counts_for_the_head_it_names(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]])
        self.assertEqual(self.condition_sweep([self.verdict("go", "01d123def456")]), [])
        self.assertEqual(self.merged, [])

    def base_merge(self, **changes):
        record = {"commit": self.HEAD, "parents": ["p1p1p1", "b1b1b1"], "conflicts": False, "regenerated": False,
                  "base": "master", "base_head": "b1b1b1", "at": "2026-12-03T10:00:00Z"}
        kanban_run.store_base_merge(self.state_dir, "feat/nt-7/make-x-fast", {**record, **changes})

    def kept(self, after_push="keep_if_clean_base_merge", **changes):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], after_push=after_push)
        self.base_merge(**changes)
        return self.condition_sweep([self.verdict("go", "p1p1p1")])

    def test_a_clean_base_merge_keeps_the_approval_of_its_first_parent(self):
        self.assertEqual(self.kept(), [("merge", f"1@{self.HEAD}")])

    def test_a_merge_with_a_conflict_a_regeneration_or_another_base_loses_the_approval(self):
        for changes in ({"conflicts": True}, {"regenerated": True}, {"base_head": "other1"}, {"base": "feat/a"},
                        {"parents": ["zzzzzz", "b1b1b1"]}, {"parents": ["p1p1p1"]}):
            with self.subTest(changes=changes):
                self.setUp()
                self.assertEqual(self.kept(**changes), [])
                self.assertEqual(self.merged, [])

    def test_after_push_reset_does_not_keep_a_clean_base_merge(self):
        self.assertEqual(self.kept(after_push="reset"), [])

    def test_a_kept_approval_is_cancelled_by_a_no_go_on_the_merge(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], after_push="keep_if_clean_base_merge")
        self.base_merge()
        runs = [self.verdict("go", "p1p1p1", 10), self.verdict("no_go", self.HEAD, 20)]
        self.assertEqual(self.condition_sweep(runs), [])

    def delta_creates(self):
        return [c for c in self.calls() if c[:2] == ["kanban", "create"] and "reviewer" in c]

    def test_a_push_after_the_approval_gets_one_delta_review_and_merges_on_its_go(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        approved = [self.verdict("go", "01d123def456", 10)]
        self.assertEqual(self.condition_sweep(approved), [])
        self.assertEqual(self.condition_sweep(approved), [])
        created = self.delta_creates()
        self.assertEqual(len(created), 1)
        body = created[0][created[0].index("--body") + 1]
        self.assertIn("01d123def456", body)
        self.assertIn(self.HEAD, body)
        self.assertEqual(self.merged, [])
        delta = self.verdict("go", self.HEAD, 30)
        self.board_set("t_2", "done", runs=[delta])
        self.assertEqual(self.condition_sweep(approved), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(len(self.delta_creates()), 1)
        kept = [r for r in kanban_run.load(self.state_dir, "nt-7")["results"] if r["head"] == self.HEAD]
        self.assertEqual([(r["role"], r["verdict"], r["from_head"]) for r in kept], [("reviewer", "go", "01d123def456")])

    def test_a_delta_review_that_says_no_go_blocks_the_merge(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        approved = [self.verdict("go", "01d123def456", 10)]
        self.condition_sweep(approved)
        self.board_set("t_2", "done", runs=[self.verdict("no_go", self.HEAD, 30)])
        self.assertEqual(self.condition_sweep(approved), [])
        self.assertEqual(self.merged, [])

    def test_a_full_review_names_no_earlier_head(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:full")
        self.condition_sweep([self.verdict("go", "01d123def456", 10)])
        created = self.delta_creates()
        body = created[0][created[0].index("--body") + 1]
        self.assertNotIn("01d123def456", body)
        self.assertIn(self.HEAD, body)

    def test_an_owner_reset_opens_one_owner_item_and_no_review_task(self):
        from singlepane.core.items import Store
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="owner")
        approved = [self.verdict("go", "01d123def456", 10)]
        self.condition_sweep(approved)
        self.condition_sweep(approved)
        ids = [i["id"] for i in Store(self.state_dir).read("run:nt-7")["items"]]
        self.assertEqual(ids, [f"merge-reset:{self.HEAD}"])
        self.assertEqual(self.delta_creates(), [])

    def test_a_pr_never_approved_gets_no_review_task_from_a_reset(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        self.assertEqual(self.condition_sweep([]), [])
        self.assertEqual(self.delta_creates(), [])

    def test_a_head_that_moved_before_the_merge_is_not_merged(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        self.board_set("t_1", "done", runs=[self.verdict("go", self.HEAD)])
        heads = iter([self.HEAD, "m0ved123456"])
        view = lambda repo, url: {"state": "OPEN", "isDraft": False, "reviewDecision": "", "reviews": [],
                                  "mergeStateStatus": "CLEAN", "baseRefName": "master", "number": 1,
                                  "headRefOid": next(heads)}
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         open_pr=self.open_pr, pr_view=view, gate=lambda *a, **kw: "go",
                         merge=lambda repo, number, sha: self.merged.append((number, sha)))
        self.assertEqual(self.merged, [])
        self.assertEqual(len(self.delta_creates()), 1)

    def test_the_workflow_falls_back_to_the_old_keys_per_project(self):
        from singlepane.core import merge_condition
        run_review = replace(self.project, merge_approval="run_review")
        github = replace(self.project, merge_approval="github")
        self.assertEqual((merge_condition.effective(run_review, "auto").mode, merge_condition.effective(run_review).approver),
                         ("auto", "run"))
        self.assertEqual((merge_condition.effective(github, "ask").mode, merge_condition.effective(github).approver),
                         ("ask", "github"))
        document = workflow.build(project={"merge": {"mode": "auto", "approver": "github"}}, project_name="p")
        own = merge_condition.effective(replace(run_review, workflow=document), "ask")
        self.assertEqual((own.mode, own.approver, own.mode_set), ("auto", "github", True))

    def test_an_old_completion_with_an_approved_commit_reads_as_a_reviewer_go(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]])
        self.assertEqual(self.condition_sweep([self.go()]), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["results"][0]["verdict"], "go")

    def test_the_old_keys_still_decide_when_the_workflow_sets_nothing(self):
        self.assertEqual(self.run_review_sweep([self.go()]), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(self.run_review_sweep([self.go()], merge_approval="github"), [])

    # ---- the roles of the condition other than the reviewer, and the old github approver

    def with_qa(self, **merge):
        """The project's roles get a `qa` after the reviewer; the workflow's merge settings are as given."""
        from singlepane.settings import roles as role_data
        graph = role_data.parse_graph("qa", {
            "worker": {"brief": "roles/worker.md", "verdicts": [{"name": "done", "effect": "positive"}],
                       "on": {"done": "reviewer"}},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker",
                         "verdicts": [{"name": "go", "effect": "positive"}, {"name": "no_go", "effect": "negative"},
                                      {"name": "escalate", "effect": "neutral"}],
                         "on": {"go": "qa", "no_go": "worker", "escalate": "deliver"}},
            "qa": {"brief": "roles/qa.md", "after": "reviewer",
                   "verdicts": [{"name": "pass", "effect": "positive"}, {"name": "fail", "effect": "negative"}],
                   "on": {"pass": "deliver", "fail": "worker"}}})
        self.condition(**merge)
        self.project = replace(self.project, roles=graph)

    def qa_run(self, verdict, head, started=10, **meta):
        return {"id": 500 + started, "profile": "qa-p", "outcome": "completed", "started_at": started,
                "ended_at": started + 1, "metadata": {"verdict": verdict, "head": head, **meta}}

    def qa_attempt(self, task, runs):
        """A board task of the role `qa` that the run holds as an attempt."""
        tasks = json.loads(self.board.read_text())
        tasks[task] = {"task": {"id": task, "status": "done"}, "runs": runs, "events": []}
        self.board.write_text(json.dumps(tasks))
        kanban_run.write(self.state_dir, kanban_run.load(self.state_dir, "nt-7"), attempt={"role": "qa", "board_task": task})

    def creates_for(self, profile):
        return [c for c in self.calls() if c[:2] == ["kanban", "create"] and c[c.index("--assignee") + 1] == profile]

    def test_the_result_of_a_role_other_than_the_reviewer_counts_for_its_head(self):
        self.opened_run()
        self.with_qa(requires=[["qa:pass"]], on_reset="owner")
        self.qa_attempt("t_q1", [self.qa_run("fail", "01d123def456")])
        self.assertEqual(self.condition_sweep(), [])
        self.qa_attempt("t_q2", [self.qa_run("pass", self.HEAD, 20)])
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])
        self.assertEqual([(r["role"], r["verdict"], r["head"]) for r in kanban_run.load(self.state_dir, "nt-7")["results"]],
                         [("qa", "fail", "01d123def456"), ("qa", "pass", self.HEAD)])

    def test_a_later_fail_of_that_role_cancels_its_pass(self):
        self.opened_run()
        self.with_qa(requires=[["qa:pass"]], on_reset="owner")
        self.qa_attempt("t_q1", [self.qa_run("pass", self.HEAD, 10), self.qa_run("fail", self.HEAD, 20)])
        self.assertEqual(self.condition_sweep(), [])

    def test_a_reset_to_another_role_makes_one_attempt_of_that_role_and_merges_on_its_pass(self):
        from unittest import mock
        from singlepane.core import local_delivery
        self.opened_run()
        self.with_qa(requires=[["qa:pass"]], on_reset="qa:delta")
        self.qa_attempt("t_q1", [self.qa_run("pass", "01d123def456")])
        asked = []
        def pick(taken, *a, role="qa", **kw):
            asked.append((role, set(taken)))
            return "qa-p"
        with mock.patch.object(local_delivery, "choose_qa", pick):
            self.assertEqual(self.condition_sweep(), [])
            self.assertEqual(self.condition_sweep(), [])
        [created] = self.creates_for("qa-p")
        self.assertEqual(self.creates_for("reviewer"), [])
        self.assertEqual([role for role, _ in asked], ["qa"])
        self.assertEqual(asked[0][1], set())             # the role's pool_rule is least_busy: nobody is left out
        body = created[created.index("--body") + 1]
        for part in ("01d123def456", self.HEAD, "qa: ", "pass", "roles/qa.md"):
            self.assertIn(part, body)
        task = kanban_run.load(self.state_dir, "nt-7")["resets"][self.HEAD]["task"]
        self.assertEqual([a["role"] for a in kanban_run.load(self.state_dir, "nt-7")["attempts"] if a["board_task"] == task],
                         ["qa"])
        self.board_set(task, "done", runs=[self.qa_run("pass", self.HEAD, 30)])
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])
        kept = [r for r in kanban_run.load(self.state_dir, "nt-7")["results"] if r["head"] == self.HEAD]
        self.assertEqual([(r["role"], r["verdict"], r["from_head"]) for r in kept], [("qa", "pass", "01d123def456")])

    def test_a_reset_to_a_role_the_roles_lack_goes_to_the_owner(self):
        from singlepane.core.items import Store
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="docs:full")
        self.condition_sweep([self.verdict("go", "01d123def456", 10)])
        self.assertEqual([i["id"] for i in Store(self.state_dir).read("run:nt-7")["items"]], [f"merge-reset:{self.HEAD}"])
        self.assertEqual(self.delta_creates(), [])

    def test_a_delta_review_that_names_a_later_head_approves_that_head(self):
        later = "c0c0c0c0c0c0"
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        approved = [self.verdict("go", "01d123def456", 10)]
        self.condition_sweep(approved)                          # the delta task for HEAD is t_2
        self.board_set("t_2", "done", runs=[self.verdict("go", later, 30)])
        self.assertEqual(self.condition_sweep(approved, head=later), [("merge", f"1@{later}")])   # it reviewed `later`
        self.assertEqual(len(self.delta_creates()), 1)
        self.assertEqual(self.condition_sweep(approved), [])                                      # and says nothing of HEAD
        self.assertEqual(len(self.delta_creates()), 1)

    def test_the_reviewer_of_a_sync_run_on_the_pr_approves_the_head_it_names(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]])
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, {"id": "nt-sync1", "kind": "sync", "branch": s["branch"], "pr_number": 1,
                                          "phase": "RUNNING", "tasks": ["t_s1"], "reviewer": "reviewer",
                                          "worker": "worker", "title": "T", "ref": "NT-7"})
        board = json.loads(self.board.read_text())
        board["t_s1"] = {"task": {"id": "t_s1", "status": "done"}, "events": [], "runs": [
            {"id": 71, "profile": "worker", "outcome": "review_requested", "started_at": 5, "metadata": {}},
            self.verdict("go", self.HEAD, 10)]}
        self.board.write_text(json.dumps(board))
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])
        self.assertEqual([(r["role"], r["verdict"], r["head"]) for r in kanban_run.load(self.state_dir, "nt-7")["results"]],
                         [("reviewer", "go", self.HEAD)])

    def test_the_reviewer_of_a_sync_run_on_another_branch_does_not_count(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]])
        kanban_run.write(self.state_dir, {"id": "nt-sync2", "kind": "sync", "branch": "other", "pr_number": 2,
                                          "phase": "RUNNING", "tasks": ["t_s1"], "reviewer": "reviewer",
                                          "worker": "worker", "title": "T", "ref": "NT-8"})
        board = json.loads(self.board.read_text())
        board["t_s1"] = {"task": {"id": "t_s1", "status": "done"}, "events": [], "runs": [self.verdict("go", self.HEAD, 10)]}
        self.board.write_text(json.dumps(board))
        self.assertEqual(self.condition_sweep(), [])

    def test_a_no_go_of_the_reset_review_goes_to_the_worker_with_its_findings(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        approved = [self.verdict("go", "01d123def456", 10)]
        self.condition_sweep(approved)
        self.board_set("t_2", "done", runs=[self.verdict("no_go", self.HEAD, 30, findings=["a.py:3 leaks a handle"])])
        self.assertEqual(self.condition_sweep(approved), [])
        self.assertEqual(self.merged, [])
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(s["phase"], "RUNNING")
        [fix] = self.creates_for("worker")[-1:]
        self.assertIn("a.py:3 leaks a handle", fix[fix.index("--body") + 1])
        self.assertEqual(s["tasks"][-1], "t_3")
        self.assertIsNone(s.get("route_wait"))

    def test_a_no_go_of_the_reset_review_on_a_later_head_goes_to_the_worker(self):
        self.opened_run()
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta")
        approved = [self.verdict("go", "01d123def456", 10)]
        self.condition_sweep(approved)
        later = "7a7a7a7a7a7a"
        self.board_set("t_2", "done", runs=[self.verdict("no_go", later, 30, findings=["b.py:9 drops a row"])])
        self.assertEqual(self.condition_sweep(approved, head=later), [])
        [fix] = self.creates_for("worker")[-1:]
        self.assertIn("b.py:9 drops a row", fix[fix.index("--body") + 1])

    def test_under_githubs_approval_the_reviewer_of_a_sync_run_on_the_pr_still_counts(self):
        self.opened_run()
        self.condition(approver="github", requires=[["reviewer:go"]])
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, {"id": "nt-sync1", "kind": "sync", "branch": s["branch"], "pr_number": 1,
                                          "phase": "RUNNING", "tasks": ["t_s1"], "reviewer": "reviewer",
                                          "worker": "worker", "title": "T", "ref": "NT-7"})
        board = json.loads(self.board.read_text())
        board["t_s1"] = {"task": {"id": "t_s1", "status": "done"}, "events": [], "runs": [self.verdict("go", self.HEAD, 10)]}
        self.board.write_text(json.dumps(board))
        self.assertEqual(self.sweep_with({"reviewDecision": "", "reviews": []}, "go"), [("merge", f"1@{self.HEAD}")])

    def sync_review(self, verdict, started):
        self.opened_run()
        self.condition(approver="github", requires=[["reviewer:go"]])
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, {"id": "nt-sync1", "kind": "sync", "branch": s["branch"], "pr_number": 1,
                                          "phase": "RUNNING", "tasks": ["t_s1"], "reviewer": "reviewer",
                                          "worker": "worker", "title": "T", "ref": "NT-7"})
        board = json.loads(self.board.read_text())
        board["t_s1"] = {"task": {"id": "t_s1", "status": "done"}, "events": [],
                         "runs": [self.verdict(verdict, self.HEAD, started)]}
        self.board.write_text(json.dumps(board))

    def test_a_github_approval_after_the_no_go_of_a_sync_review_on_the_head_merges(self):
        self.sync_review("no_go", 1_000_000_000)
        reviews = [{"author": {"login": "a"}, "state": "APPROVED", "commit": {"oid": self.HEAD},
                    "submittedAt": "2033-05-18T03:33:20Z"}]
        self.assertEqual(self.sweep_with({"reviewDecision": "APPROVED", "reviews": reviews}, "go"),
                         [("merge", f"1@{self.HEAD}")])

    def test_a_no_go_of_a_sync_review_after_the_github_approval_does_not_merge(self):
        self.sync_review("no_go", 3_000_000_000)
        reviews = [{"author": {"login": "a"}, "state": "APPROVED", "commit": {"oid": self.HEAD},
                    "submittedAt": "2033-05-18T03:33:20Z"}]
        self.assertEqual(self.sweep_with({"reviewDecision": "APPROVED", "reviews": reviews}, "go"), [])

    def test_a_project_of_the_old_github_approver_takes_the_workflow_condition(self):
        self.opened_run()                       # merge_approval = github: the old default
        self.assertEqual(self.condition_sweep(), [])
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])

    def test_an_explicit_requires_replaces_githubs_approval_for_that_project_too(self):
        self.opened_run()
        document = workflow.build(project={"merge": {"requires": [["orchestrator:accept"]]}}, project_name="p")
        self.project = replace(self.project, workflow=document)
        self.assertEqual(self.sweep_with({"reviewDecision": "APPROVED", "reviews": []}, "go"), [])
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])

    def test_githubs_approval_of_the_head_still_merges_under_the_defaults(self):
        self.opened_run()
        self.assertEqual(self.sweep_with({}, "go"), [("merge", f"1@{self.HEAD}")])

    def test_a_github_rejection_holds_against_an_accept_for_both_old_values(self):
        for old in ("github", "run_review"):
            with self.subTest(old=old):
                self.setUp()
                self.opened_run()
                self.project = replace(self.project, merge_approval=old)
                kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
                self.assertEqual(self.condition_sweep(reviewDecision="CHANGES_REQUESTED"), [])

    def test_a_github_approval_of_an_earlier_head_gets_the_workflow_reset_role_and_its_result_counts(self):
        self.opened_run()
        self.condition(approver="github", requires=[["reviewer:go"]], on_reset="reviewer:delta")
        reviews = [{"author": {"login": "a"}, "state": "APPROVED", "commit": {"oid": "01d123def456"}}]
        info = {"reviewDecision": "", "reviews": reviews}
        self.board_set("t_1", "done")
        self.assertEqual(self.sweep_with(info, "go"), [])
        self.assertEqual(len(self.delta_creates()), 1)
        task = kanban_run.load(self.state_dir, "nt-7")["resets"][self.HEAD]["task"]
        self.assertEqual(self.sweep_with(info, "go"), [])
        self.board_set(task, "done", runs=[self.verdict("go", self.HEAD, 30)])
        self.assertEqual(self.sweep_with(info, "go"), [("merge", f"1@{self.HEAD}")])

    def test_under_githubs_approval_a_review_task_that_is_no_reset_still_does_not_approve(self):
        self.opened_run()
        self.condition(approver="github", requires=[["reviewer:go"]], on_reset="reviewer:delta")
        self.board_set("t_1", "done", runs=[self.verdict("go", self.HEAD, 10)])
        self.assertEqual(self.sweep_with({"reviewDecision": "", "reviews": []}, "go"), [])

    # ---- the role `qa` of the shipped preset: a check of one head on a stand

    def shipped_roles(self, **merge):
        """The project on the shipped `default` roles and its shipped `[merge]`, with a stand the test can watch."""
        from singlepane.ports import stand as stand_port
        self.stand = FakeStand()
        stand_port.register("test-stand")(lambda options: self.stand)
        self.addCleanup(stand_port.FACTORIES.pop, "test-stand", None)
        self.pick = lambda taken, role="qa": "qa-p"
        if (self.state_dir / "kanban" / "nt-7.json").exists():
            self.HEAD = git(kanban_run.load(self.state_dir, "nt-7")["worktree"], "rev-parse", "HEAD")    # a head the clone has
        document = workflow.build(project={"merge": {"approver": "run", **merge}}, project_name="p")
        self.project = replace(self.project, roles=role_data.shipped()[role_data.DEFAULT_PRESET], workflow=document,
                               stand={"adapter": "test-stand"})

    def qa_done(self, task, verdict, head, started=30, **meta):
        """The board task of the role `qa` (the run's current check when `task` is None) ends the way the brief asks."""
        task = task or kanban_run.load(self.state_dir, "nt-7")["qa"]["task"]
        self.board_set(task, "done", runs=[{"id": 700 + started, "profile": "qa-p", "outcome": "completed",
                                             "started_at": started, "ended_at": started + 1,
                                             "summary": f"{verdict} on {head[:9]}",
                                             "metadata": {"verdict": verdict, "head": head, "sha": head,
                                                          "evidence": ["step 1: seen"], **meta}}])

    def qa_tasks(self):
        return [c for c in self.creates_for("qa-p")]

    def test_a_pass_for_an_older_head_does_not_satisfy_the_requirement_and_the_check_runs_on_the_current_head(self):
        self.opened_run()
        self.shipped_roles()
        self.qa_attempt("t_q1", [self.qa_run("pass", "01d123def456")])
        approval = [self.verdict("go", self.HEAD, 10)]
        self.assertEqual(self.condition_sweep(approval), [])
        self.assertEqual(self.merged, [])
        [created] = self.qa_tasks()
        self.assertIn(self.HEAD, created[created.index("--body") + 1])
        self.assertEqual(self.stand.calls, [("allocate", self.HEAD)])
        self.assertEqual(self.condition_sweep(approval), [])           # one check at a time, not one per pass
        self.assertEqual(len(self.qa_tasks()), 1)
        self.qa_done(None, "pass", self.HEAD)
        self.assertEqual(self.condition_sweep(approval), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(self.stand.released, ["s-1"])

    def test_after_an_orchestrator_accept_the_check_runs_and_its_pass_merges(self):
        self.opened_run()
        self.shipped_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep(), [])
        self.assertEqual(len(self.qa_tasks()), 1)
        self.assertEqual(self.merged, [])
        self.qa_done(None, "pass", self.HEAD)
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(self.merged, [(1, self.HEAD)])
        self.assertEqual(self.stand.released, ["s-1"])

    def test_a_fail_after_the_accept_is_not_a_pass_and_the_run_goes_back_to_the_worker(self):
        self.opened_run()
        self.shipped_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        self.qa_done(None, "fail", self.HEAD, evidence=["the door stays shut"])
        self.assertEqual(self.condition_sweep(), [])
        self.assertEqual(self.merged, [])
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(s["phase"], "RUNNING")
        self.assertEqual(len(self.creates_for("worker")), 2)             # the fix task of the worker
        self.assertEqual(self.stand.released, ["s-1"])
        self.assertEqual([r["verdict"] for r in s["decisions"] if r["role"] == "qa"], ["fail"])

    def test_a_check_that_ends_with_no_verdict_releases_the_stand_and_is_a_failed_attempt(self):
        self.opened_run()
        self.shipped_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        self.board_set("t_2", "done", runs=[{"id": 800, "profile": "qa-p", "outcome": "completed", "started_at": 30,
                                             "summary": "I looked.", "metadata": {}}])
        self.assertEqual(self.condition_sweep(), [])
        self.assertEqual(self.stand.released, ["s-1"])
        self.assertEqual(self.merged, [])
        self.assertEqual(len(self.qa_tasks()), 2)                       # the role runs again, on a stand of its own
        self.assertEqual(self.stand.calls.count(("allocate", self.HEAD)), 2)

    def test_a_result_that_names_another_head_is_dropped_and_the_check_starts_again_on_the_current_head(self):
        self.opened_run()
        self.shipped_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        self.qa_done(None, "pass", "01d123def456")
        self.assertEqual(self.condition_sweep(), [])
        self.assertEqual(self.merged, [])
        self.assertEqual(len(self.qa_tasks()), 2)
        self.assertEqual(self.stand.released, ["s-1"])

    def test_after_the_reviewers_go_the_pre_pr_flow_waits_for_the_check_of_the_worktree_head(self):
        self.shipped_roles()
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.board_set("t_1", "done", runs=[self.verdict("go", head, 10)])
        self.assertEqual(self.deliver_with_pick(), "RUNNING")
        self.assertEqual(self.opened, [])
        [created] = self.qa_tasks()
        self.assertIn(head, created[created.index("--body") + 1])
        self.qa_done(None, "pass", head)
        self.assertEqual(self.deliver_with_pick(), "PR_OPEN")
        self.assertEqual(self.stand.released, ["s-1"])
        self.assertEqual(len(self.opened), 1)

    def deliver_with_pick(self, run_id="nt-7"):
        return kanban_run.deliver(self.project, self.state_dir, run_id, self.tracker, self.sent.append,
                                  open_pr=self.open_pr, pick=self.pick)

    def test_a_fail_before_the_pr_routes_to_the_worker(self):
        self.shipped_roles()
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.board_set("t_1", "done", runs=[self.verdict("go", head, 10)])
        self.deliver_with_pick()
        self.qa_done(None, "fail", head, evidence=["the page is blank"])
        self.assertEqual(self.deliver_with_pick(), "RUNNING")
        self.assertEqual(self.opened, [])
        self.assertEqual(len(self.creates_for("worker")), 2)
        body = self.creates_for("worker")[1]
        self.assertIn("the page is blank", body[body.index("--body") + 1])
        self.assertEqual(self.stand.released, ["s-1"])

    def after_merge_roles(self):
        """What the card says a project sets for a check after the merge: data only."""
        self.shipped_roles(requires=[["reviewer:go"], ["orchestrator:accept"]], after_merge=["qa"])
        graph = self.project.roles
        roles = {**graph.roles}
        roles["qa"] = replace(roles["qa"], trigger="route", after=None)
        roles["reviewer"] = replace(roles["reviewer"], on={**roles["reviewer"].on, "go": "deliver"})
        roles["orchestrator"] = replace(roles["orchestrator"], on={**roles["orchestrator"].on, "accept": "deliver"})
        self.project = replace(self.project, roles=role_data.Graph(graph.name, roles))

    def test_in_the_after_merge_variant_an_accept_merges_without_a_check_before_the_merge(self):
        self.opened_run()
        self.after_merge_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.assertEqual(self.condition_sweep(), [("merge", f"1@{self.HEAD}")])
        self.assertEqual(self.qa_tasks(), [])
        self.assertEqual(self.stand.calls, [])

    def test_after_merge_checks_the_merged_target_and_releases_the_stand(self):
        self.opened_run()
        self.after_merge_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        target = self.advance_origin()
        self.sweep_with({"state": "MERGED"}, "go")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s["after_merge"]["base"], s["after_merge"]["at"]), ("MERGED", "master", target))
        [created] = self.qa_tasks()
        body = created[created.index("--body") + 1]
        self.assertIn(target, body)
        self.assertIn("after the merge into the target", body)
        self.assertEqual(self.stand.calls, [("allocate", target)])
        self.qa_done(None, "pass", target)
        self.sweep_with({"state": "MERGED"}, "go")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s["step"]["name"], s.get("after_merge"), s.get("route_wait")), ("MERGED", "run_end", None, None))
        self.assertEqual([d["verdict"] for d in s["decisions"] if d["role"] == "qa"], ["pass"])
        self.assertEqual(self.stand.released, ["s-1"])
        self.sweep_with({"state": "MERGED"}, "go")
        self.assertEqual(len(self.qa_tasks()), 1)                       # nothing is checked twice

    def test_a_fail_after_the_merge_follows_the_role_and_the_stand_is_released(self):
        self.opened_run()
        self.after_merge_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        target = self.advance_origin()
        self.sweep_with({"state": "MERGED"}, "go")
        self.qa_done(None, "fail", target, evidence=["the door stays shut"])
        self.sweep_with({"state": "MERGED"}, "go")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s.get("after_merge")), ("RUNNING", None))     # `fail` leads to the worker
        self.assertIn("the door stays shut", "".join(str(task) for task in self.creates_for("worker")[-1]))
        self.assertEqual(self.stand.released, ["s-1"])

    def no_verdict_after_the_merge(self):
        """A check of the merged target that ended with no verdict; returns the merged commit."""
        self.opened_run()
        self.after_merge_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        target = self.advance_origin()
        self.sweep_with({"state": "MERGED"}, "go")
        self.board_set("t_2", "done", runs=[{"id": 800, "profile": "qa-p", "outcome": "completed", "started_at": 30,
                                             "summary": "I looked.", "metadata": {}}])
        return target

    def assert_checks_the_merged_target_again(self, target):
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s.get("route_start"), s["route_wait"]["stand"]),
                         ("MERGED", None, {"head": target, "stage": "after"}))
        self.assertEqual(self.stand.calls.count(("allocate", target)), 2)
        again = self.qa_tasks()[-1]
        body = again[again.index("--body") + 1]
        self.assertIn("after the merge into the target", body)
        self.assertIn(target, body)

    def test_a_check_after_the_merge_that_ends_with_no_verdict_runs_again_on_the_merged_target(self):
        target = self.no_verdict_after_the_merge()
        self.sweep_with({"state": "MERGED"}, "go")
        self.assert_checks_the_merged_target_again(target)

    def test_a_route_to_the_check_owed_after_the_merge_keeps_its_stage_and_head(self):
        target = self.no_verdict_after_the_merge()
        with mock.patch.object(kanban_run, "start_route", side_effect=RuntimeError("interrupted")):
            try:
                self.sweep_with({"state": "MERGED"}, "go")
            except RuntimeError:        # the sweep may let the interruption through or report it
                pass
        owed = kanban_run.load(self.state_dir, "nt-7")["route_start"]
        self.assertEqual((owed["role"], owed["head"], owed["stage"]), ("qa", target, "after"))
        kanban_run.follow_route(self.project, self.state_dir, kanban_run.load(self.state_dir, "nt-7"), None, self.pick,
                                self.sent.append, self.tracker)     # the next pass makes the owed start
        self.assert_checks_the_merged_target_again(target)

    def test_a_project_whose_roles_have_no_qa_keeps_the_shipped_requirement_without_it(self):
        self.opened_run()
        graph = role_data.parse_graph("two", {
            "worker": {"brief": "roles/worker.md", "verdicts": [{"name": "done", "effect": "positive"}],
                       "on": {"done": "reviewer"}},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker",
                         "verdicts": [{"name": "go", "effect": "positive"}, {"name": "escalate", "effect": "neutral"}],
                         "on": {"go": "deliver", "escalate": "owner"}}})
        self.project = replace(self.project, roles=graph, merge_approval="run_review")
        self.assertEqual(self.condition_sweep([self.verdict("go", self.HEAD)]), [("merge", f"1@{self.HEAD}")])

    def qa_workspace(self, created):
        return created[created.index("--workspace") + 1].removeprefix("dir:")

    def test_a_clean_base_merge_does_not_carry_a_pass_to_the_new_head(self):
        self.opened_run()
        self.shipped_roles(after_push="keep_if_clean_base_merge")
        self.base_merge()
        self.qa_attempt("t_q1", [self.qa_run("pass", "p1p1p1")])
        before = len(self.delta_creates())
        self.assertEqual(self.condition_sweep([self.verdict("go", "p1p1p1")]), [])
        self.assertEqual(self.merged, [])
        [created] = self.qa_tasks()                                         # QA runs again, on the merge
        self.assertIn(self.HEAD, created[created.index("--body") + 1])
        self.assertEqual(self.stand.calls, [("allocate", self.HEAD)])
        self.assertEqual(len(self.delta_creates()), before)                 # the reviewer's approval is carried: no re-review

    def push_during_check(self):
        """The run's check of HEAD works when the PR gets a commit from another clone: its head, as the remote has it."""
        self.opened_run()
        self.shipped_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        self.assertEqual(self.stand.calls, [("allocate", self.HEAD)])
        branch = kanban_run.load(self.state_dir, "nt-7")["branch"]
        self.push_elsewhere(branch, "pushed.py", "y = 1\n")
        return git(self.dir / "origin.git", "rev-parse", f"refs/heads/{branch}")

    def qa_task_id(self):
        return kanban_run.load(self.state_dir, "nt-7")["qa"]["task"]

    def checked_tree(self):
        """The directory the last QA board task was made to work in."""
        created = self.qa_tasks()[-1]
        return Path(created[created.index("--workspace") + 1].removeprefix("dir:"))

    def test_a_fail_of_the_check_of_a_replaced_head_is_ignored_and_its_stand_released(self):
        newer = self.push_during_check()
        self.qa_done(None, "fail", self.HEAD, evidence=["the door stays shut"])
        self.assertEqual(self.condition_sweep(head=newer), [])
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(s["phase"], "PR_OPEN")                              # not sent back to the worker
        self.assertEqual(len(self.creates_for("worker")), 1)
        self.assertEqual(self.stand.released, ["s-1"])
        self.assertIsNone(s.get("route_wait"))
        self.assertEqual([r for r in s.get("decisions", []) if r["role"] == "qa"], [])
        kanban_run.accept_head(self.state_dir, "nt-7", newer)
        self.assertEqual(self.condition_sweep(head=newer), [])
        self.assertEqual(self.stand.calls, [("allocate", self.HEAD), ("allocate", newer)])    # a check of the current head
        self.assertEqual(len(self.qa_tasks()), 2)
        self.assertEqual(git(self.checked_tree(), "rev-parse", "HEAD"), newer)      # in a tree that is on it

    def test_a_check_that_still_works_on_a_replaced_head_gives_up_its_stand(self):
        newer = self.push_during_check()
        self.assertEqual(self.condition_sweep(head=newer), [])
        self.assertEqual(self.stand.released, ["s-1"])
        self.assertIsNone(kanban_run.load(self.state_dir, "nt-7").get("route_wait"))
        kanban_run.accept_head(self.state_dir, "nt-7", newer)
        self.condition_sweep(head=newer)
        self.assertEqual(self.stand.calls, [("allocate", self.HEAD), ("allocate", newer)])
        self.assertEqual(git(self.checked_tree(), "rev-parse", "HEAD"), newer)
        self.assertIn(f"Check the head `{newer}`", self.qa_tasks()[-1][self.qa_tasks()[-1].index("--body") + 1])
        self.qa_done(None, "pass", newer)
        self.assertEqual(self.condition_sweep(head=newer), [("merge", f"1@{newer}")])
        self.assertEqual(self.stand.released, ["s-1", "s-2"])

    def test_a_retry_of_the_check_of_a_replaced_head_works_in_the_tree_on_that_head(self):
        from singlepane.ports import stand as stand_port
        newer = self.push_during_check()
        self.assertEqual(self.condition_sweep(head=newer), [])
        kanban_run.accept_head(self.state_dir, "nt-7", newer)
        self.condition_sweep(head=newer)
        self.assertEqual(git(self.checked_tree(), "rev-parse", "HEAD"), newer)
        self.qa_done(None, "pass", "01d123def456")                          # a result for another head: voided, again
        self.assertEqual(self.condition_sweep(head=newer), [])
        self.assertEqual(len(self.qa_tasks()), 3)
        self.assertEqual(git(self.checked_tree(), "rev-parse", "HEAD"), newer)
        self.stand.extend = lambda id: (_ for _ in ()).throw(stand_port.StandError("refused", "gone"))
        self.stand.status = lambda id: "gone"                              # the lease is lost while the check works
        self.assertEqual(self.condition_sweep(head=newer), [])
        self.stand.extend = lambda id: self.stand.calls.append(("extend", id))
        self.stand.status = lambda id: "active"
        self.assertEqual(self.condition_sweep(head=newer), [])
        self.assertEqual(len(self.qa_tasks()), 4)
        self.assertEqual(git(self.checked_tree(), "rev-parse", "HEAD"), newer)

    def test_a_check_whose_board_task_was_archived_releases_the_stand_and_is_a_failed_attempt(self):
        self.opened_run()
        self.shipped_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        self.board_set("t_2", "archived", runs=[])
        self.assertEqual(self.condition_sweep(), [])
        self.assertEqual(self.stand.released, ["s-1"])
        self.assertEqual(self.merged, [])
        self.assertEqual(len(self.qa_tasks()), 2)                           # the role runs again on a stand of its own
        self.assertEqual(self.stand.calls.count(("allocate", self.HEAD)), 2)

    def advance_origin(self):
        """A commit on the remote's target that the project's clone does not have: what the PR's merge made."""
        other = self.dir / "other"
        git(self.dir, "clone", "-q", str(self.dir / "origin.git"), str(other))
        git(other, *ID, "merge", "-q", "--no-ff", "-m", "merge of the PR", self.HEAD)
        (other / "x.py").write_text("x = 3\n")
        git(other, "add", "x.py")
        git(other, *ID, "commit", "-q", "-m", "after the merge of the PR")
        git(other, "push", "-q", "origin", "master")
        return git(other, "rev-parse", "HEAD")

    def test_after_merge_checks_the_fetched_target_in_a_tree_on_exactly_that_commit(self):
        self.opened_run()
        self.after_merge_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        target = self.advance_origin()
        clone_head = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(clone_head, target)
        self.sweep_with({"state": "MERGED"}, "go")
        [created] = self.qa_tasks()
        tree = self.qa_workspace(created)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), target)            # the tree the check walks is on the target
        self.assertEqual(self.stand.calls, [("allocate", target)])
        self.assertIn(target, created[created.index("--body") + 1])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), clone_head)  # the clone is left as it was
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"), "master")
        self.qa_done(None, "pass", target)
        self.sweep_with({"state": "MERGED"}, "go")
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["phase"], "MERGED")
        self.assertFalse(Path(tree).exists())                               # the tree goes with the check

    def test_after_merge_does_not_check_a_target_it_could_not_fetch(self):
        self.opened_run()
        self.after_merge_roles()
        kanban_run.accept_head(self.state_dir, "nt-7", self.HEAD)
        self.condition_sweep()
        target = self.advance_origin()
        origin = git(self.repo, "remote", "get-url", "origin")
        git(self.repo, "remote", "set-url", "origin", str(self.dir / "gone.git"))
        self.sweep_with({"state": "MERGED"}, "go")
        self.assertEqual(self.qa_tasks(), [])
        self.assertEqual(self.stand.calls, [])
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s["after_merge"]["at"]), ("MERGED", None))
        git(self.repo, "remote", "set-url", "origin", origin)
        self.sweep_with({"state": "MERGED"}, "go")                          # tried again by the next pass
        [created] = self.qa_tasks()
        self.assertEqual(git(self.qa_workspace(created), "rev-parse", "HEAD"), target)

    # ---- the clone follows a merge

    def merged_sweep(self, fast_forward, base="master"):
        self.opened_run()
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         open_pr=self.open_pr, pr_view=lambda repo, url: {"state": "MERGED", "baseRefName": base,
                                                                          "headRefOid": "abc123def456"},
                         fast_forward=fast_forward)

    def test_a_verified_merge_into_the_target_fast_forwards_the_clone(self):
        calls = []
        self.merged_sweep(lambda repo, branch: calls.append((repo, branch)) or ("updated", ""))
        self.assertEqual(calls, [(str(self.repo), "master")])

    def test_a_clone_that_is_left_alone_is_reported(self):
        self.merged_sweep(lambda repo, branch: ("left", "uncommitted changes"))
        self.assertEqual(sum("uncommitted changes" in m for m in self.sent), 1)

    def test_a_merge_into_another_branch_leaves_the_clone_alone(self):
        calls = []
        self.merged_sweep(lambda repo, branch: calls.append(branch) or ("updated", ""), base="feat/a")
        self.assertEqual(calls, [])

    def test_a_clone_that_cannot_be_read_does_not_stop_the_sweep(self):
        def broken(repo, branch):
            raise OSError("no git")
        self.merged_sweep(broken)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["phase"], "MERGED")

    # ---- sweep

    def test_sweep_delivers_finished_runs_only(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")
        kanban_run.start(self.project, 8, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "done")
        self.board_set("t_2", "running")
        changed = kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, open_pr=self.open_pr)
        self.assertEqual(changed, {"nt-7": "PR_OPEN"})

    def test_sweep_leaves_a_failed_delivery_for_its_retry_and_goes_on(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        self.board_set("t_1", "done")

        def broken(**kw):
            raise subprocess.CalledProcessError(1, ["gh"], stderr="no network")
        changed = kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, open_pr=broken)
        self.assertEqual(changed, {})
        row = events.retries(self.state_dir)                  # the failure is the event's: it waits for its retry, the
        self.assertEqual([(r["attempts"], "CalledProcessError" in r["error"]) for r in row.values()], [(1, True)])   # owner hears after five
        self.assertEqual([text for text in self.sent if "⛔ NT-7" in str(text)], [])


class FixPr(KanbanRun):
    """Our own PR's review threads: worker assesses and fixes on the PR branch; it goes out once verified and every thread is decided."""

    def setUp(self):
        super().setUp()
        git(self.repo, "checkout", "-q", "-b", "feat/nt-7/x")
        (self.repo / "x.py").write_text("x = 5\n")
        git(self.repo, *ID, "commit", "-q", "-am", "feat(x): five [NT-7]")
        git(self.repo, "push", "-q", "origin", "feat/nt-7/x")
        git(self.repo, "checkout", "-q", "master")
        self.posted = []

    def feedback(self, repo, number):
        thread = {"id": "T1", "isResolved": False, "isOutdated": False, "path": "x.py", "line": 1,
                  "comments": {"nodes": [{"databaseId": 1, "author": {"login": "alice"}, "createdAt": "2026-11-13",
                                          "body": "Use 6 here."}]}}
        return {"slug": "o/r", "number": number, "title": "feat: x five [NT-7]", "url": "https://pr/9",
                "headRefName": "feat/nt-7/x", "baseRefName": "master", "author": {"login": "me"},
                "reviews": {"nodes": [{"author": {"login": "alice"}, "state": "CHANGES_REQUESTED"},
                                      {"author": {"login": "bob"}, "state": "APPROVED"}]},
                "threads": [thread]}

    def start_fix(self):
        s = kanban_run.fix_pr(self.project, 9, self.state_dir, worker="worker", reviewer="reviewer",
                              feedback=self.feedback, tracker=self.tracker)
        self.fix_id = s['id']
        return s

    def github_project(self):
        return Project(**{**self.project.__dict__, "tracker": "github"})

    def test_a_fix_run_keeps_the_issue_and_the_final_target_of_the_run_it_fixes(self):
        project = self.github_project()
        kanban_run.save(self.state_dir, {"id": "nt-7", "number": 7, "ref": "NT-7", "pr": "https://pr/9",
                                         "target": "master", "phase": "PUBLISHED"})
        stacked = lambda repo, number: {**self.feedback(repo, number), "baseRefName": "feat/nt-6/parent"}
        s = kanban_run.fix_pr(project, 9, self.state_dir, worker="worker", reviewer="reviewer", feedback=stacked,
                              tracker=self.tracker)
        self.assertEqual((s["number"], s["target"], s["final_target"]), (7, "feat/nt-6/parent", "master"))

    def test_a_fix_run_of_a_pr_with_no_run_behind_it_names_no_issue(self):
        project = self.github_project()
        anonymous = lambda repo, number: {**self.feedback(repo, number), "title": "feat: x five"}
        s = kanban_run.fix_pr(project, 9, self.state_dir, worker="worker", reviewer="reviewer", feedback=anonymous,
                              tracker=self.tracker)
        self.assertEqual(s["ref"], "PR-9")
        self.assertNotIn("number", s)
        self.assertIsNone(s.get("final_target"))
        self.assertFalse((self.state_dir / "projections").exists())

    def test_a_sync_run_whose_board_task_was_never_created_is_started_again(self):
        pr = {"number": 9, "title": "feat: x five [NT-7]", "headRefName": "feat/nt-7/x", "baseRefName": "master"}
        kanban_run.save(self.state_dir, {"id": "nt-sync9", "phase": "PREPARE", "tasks": []})
        s = kanban_run.sync_pr(self.project, pr, self.state_dir, worker="worker", reviewer="reviewer",
                               why="conflict", detail="x.py")
        self.assertEqual((s["phase"], len(s["tasks"])), ("RUNNING", 1))

    def test_a_sync_of_the_same_pr_head_gets_a_new_task_once_the_base_moved(self):
        pr = {"number": 9, "title": "feat: x five [NT-7]", "headRefName": "feat/nt-7/x", "baseRefName": "master",
              "url": "https://pr/9"}

        def sync():
            s = kanban_run.sync_pr(self.project, pr, self.state_dir, worker="worker", reviewer="reviewer",
                                   why="conflict", detail="x.py")
            kanban_run.write(self.state_dir, s, phase="SYNCED")
            return s["tasks"][-1]

        first = sync()
        self.assertEqual(sync(), first)                     # same PR head, same base head
        (self.repo / "x.py").write_text("x = 4\n")
        git(self.repo, *ID, "commit", "-q", "-am", "master moves x")
        git(self.repo, "push", "-q", "origin", "master")
        moved = sync()
        self.assertNotEqual(moved, first)
        self.assertEqual(sync(), moved)
        keys = [c[c.index("--idempotency-key") + 1] for c in self.calls() if c[:2] == ["kanban", "create"]]
        pr_head = git(self.repo, "rev-parse", "--short", "origin/feat/nt-7/x")
        self.assertEqual(keys[0], f"harness:nt-sync9:{pr_head}:{git(self.repo, 'rev-parse', 'origin/master~1')}")
        self.assertEqual(keys[-1], f"harness:nt-sync9:{pr_head}:{git(self.repo, 'rev-parse', 'origin/master')}")

    def test_a_sync_run_whose_board_task_cannot_be_created_holds_no_slot(self):
        pr = {"number": 9, "title": "feat: x five [NT-7]", "headRefName": "feat/nt-7/x", "baseRefName": "master"}
        real = kanban_run.kanban
        def refuse(*args):
            raise kanban_run.KanbanError("hermes kanban create: refused")
        kanban_run.kanban = refuse
        try:
            with self.assertRaises(kanban_run.KanbanError):
                kanban_run.sync_pr(self.project, pr, self.state_dir, worker="worker", reviewer="reviewer",
                                   why="conflict", detail="x.py")
        finally:
            kanban_run.kanban = real
        self.assertEqual(kanban_run.load(self.state_dir, "nt-sync9")["phase"], "START_FAILED")

    def test_a_stack_conflict_goes_to_a_worker_and_the_merge_is_pushed_once_checked(self):
        (self.repo / "x.py").write_text("x = 4\n")
        git(self.repo, *ID, "commit", "-q", "-am", "master moves x")
        git(self.repo, "push", "-q", "origin", "master")
        pr = {"number": 9, "title": "feat: x five [NT-7]", "headRefName": "feat/nt-7/x", "baseRefName": "master",
              "url": "https://pr/9"}
        s = kanban_run.sync_pr(self.project, pr, self.state_dir, worker="worker", reviewer="reviewer",
                               why="conflict", detail="x.py")
        body = self.calls()[-1][self.calls()[-1].index("--body") + 1]
        self.assertIn("git merge origin/master", body)
        self.assertIn("x.py", body)
        self.assertIn("Never push", body)
        tree = Path(s["worktree"])
        subprocess.run(["git", "-C", str(tree), *ID, "merge", "-q", "origin/master"], capture_output=True)
        (tree / "x.py").write_text("x = 5\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "--no-edit")
        (tree / "ok.flag").write_text("")
        self.board_set(s["tasks"][-1], "done")
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append),
                         "SYNCED")
        log = git(self.dir / "origin.git", "log", "--format=%s", "feat/nt-7/x")
        self.assertIn("master moves x", log)
        self.assertTrue(self.sent[-1].startswith("ℹ️ PR #9"))

    # ---- the run record of a sync run and of a fix run

    def disk(self, run_id):
        return json.loads((self.state_dir / "kanban" / f"{run_id}.json").read_text())

    def steps_seen(self):
        """The step name on disk at each call of `kanban_run.shell` and of a `git push`."""
        seen = []
        real_shell, real_git = kanban_run.shell, kanban_run.git
        run_id = self.watch

        def shell(command, cwd, timeout=1800):
            seen.append(("check", self.disk(run_id)["step"]["name"]))
            return real_shell(command, cwd, timeout)

        def spy_git(cwd, *args):
            if args[:1] == ("push",):
                seen.append(("push", self.disk(run_id)["step"]["name"]))
            return real_git(cwd, *args)
        kanban_run.shell, kanban_run.git = shell, spy_git
        self.addCleanup(setattr, kanban_run, "shell", real_shell)
        self.addCleanup(setattr, kanban_run, "git", real_git)
        return seen

    def sync_run(self, merged=True, regenerate=False):
        (self.repo / "x.py").write_text("x = 4\n")
        git(self.repo, *ID, "commit", "-q", "-am", "master moves x")
        git(self.repo, "push", "-q", "origin", "master")
        pr = {"number": 9, "title": "feat: x five [NT-7]", "headRefName": "feat/nt-7/x", "baseRefName": "master",
              "url": "https://pr/9", "headRefOid": "0" * 40}
        s = kanban_run.sync_pr(self.project, pr, self.state_dir, worker="worker", reviewer="reviewer",
                               why="conflict", detail="x.py")
        tree = Path(s["worktree"])
        subprocess.run(["git", "-C", str(tree), *ID, "merge", "-q", "origin/master"], capture_output=True)
        if regenerate:      # the conflict is still open: the project's command resolves it, then the worker commits
            self.assertTrue(git(tree, "ls-files", "--unmerged"))
            self.regenerate(s)
        else:
            (tree / "x.py").write_text("x = 5\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "--no-edit")
        if regenerate:
            self.mark_regenerated(s)
        if merged:
            (tree / "ok.flag").write_text("")
        self.board_set(s["tasks"][-1], "done")
        return s

    def test_a_sync_run_writes_verify_before_the_check_and_ends_with_its_attempt_done_at_the_pushed_head(self):
        s = self.sync_run()
        self.watch = s["id"]
        self.assertEqual(self.disk(s["id"])["pr"]["head"], "0" * 40)     # the head the forge showed when it started
        seen = self.steps_seen()
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append),
                         "SYNCED")
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.assertEqual(seen, [("check", "verify"), ("push", "push")])
        disk = self.disk(s["id"])
        self.assertEqual((disk["kind"], disk["step"]["name"], disk["pr"]["head"], disk["pr"]["number"]),
                         ("sync", "run_end", head, 9))
        [attempt] = disk["attempts"]
        self.assertEqual((attempt["state"], attempt["pr_head"], bool(attempt["ended_at"])), ("done", head, True))

    def test_a_sync_run_whose_reviewer_says_go_delivers_without_the_check_of_a_stand(self):
        self.shipped_roles()
        s = self.sync_run()
        self.board_set(s["tasks"][-1], "done", runs=[self.verdict("go", git(s["worktree"], "rev-parse", "HEAD"), 10)])
        self.assertEqual(self.deliver_with_pick(s["id"]), "SYNCED")
        self.assertEqual(self.qa_tasks(), [])
        self.assertEqual(self.stand.calls, [])

    def pr_run(self):
        kanban_run.save(self.state_dir, {"id": "nt-pr9", "phase": "PR_OPEN", "tasks": [], "branch": "feat/nt-7/x"})

    def test_a_sync_merge_is_recorded_on_the_run_of_the_pr_with_its_conflict(self):
        self.pr_run()
        s = self.sync_run()
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append), "SYNCED")
        [record] = kanban_run.load(self.state_dir, "nt-pr9")["base_merges"]
        master = git(self.dir / "origin.git", "rev-parse", "master")
        self.assertEqual((record["commit"], record["parents"][1], record["base"], record["base_head"], record["conflicts"],
                          record["regenerated"]), (git(s["worktree"], "rev-parse", "HEAD"), master, "master", master, True, False))

    def test_a_sync_merge_the_worker_resolved_by_hand_in_a_regenerated_path_is_not_recorded_as_regenerated(self):
        self.project = replace(self.project, regenerate_on_conflict=({"paths": ("x.py",), "command": "true"},))
        self.pr_run()
        s = self.sync_run()
        kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append)
        [record] = kanban_run.load(self.state_dir, "nt-pr9")["base_merges"]
        self.assertEqual((record["conflicts"], record["regenerated"]), (True, False))

    def regenerate(self, s):
        """The project's regeneration command, run in the tree while the conflicted merge is open."""
        subprocess.run(self.project.regenerate_on_conflict[0]["command"], shell=True, cwd=s["worktree"], check=True)
        self.assertEqual((Path(s["worktree"]) / "x.py").read_text(), "x = 5\n")

    def mark_regenerated(self, s):
        """The mark command the worker's brief gives (read from the brief, so the test follows what the worker is told)."""
        pr = {"number": 9, "title": "t", "headRefName": "feat/nt-7/x", "baseRefName": "master"}
        brief = kanban_run.sync_brief(self.project, pr, s, "conflict", "x.py")
        [line] = [l for l in brief.splitlines() if "committing the merge:" in l]
        subprocess.run(line.split("committing the merge: ")[1].split("`")[1], shell=True, cwd=s["worktree"], check=True)

    def regenerating_project(self):
        self.project = replace(self.project, regenerate_on_conflict=(
            {"paths": ("x.py",), "command": "echo 'x = 5' > x.py"},))

    def test_a_sync_merge_marked_by_the_worker_after_running_the_regeneration_is_recorded_as_regenerated(self):
        self.regenerating_project()
        self.pr_run()
        s = self.sync_run(regenerate=True)
        kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append)
        [record] = kanban_run.load(self.state_dir, "nt-pr9")["base_merges"]
        self.assertEqual((record["conflicts"], record["regenerated"]), (True, True))

    def test_a_regeneration_mark_of_a_merge_the_worker_redid_by_hand_is_stale_and_not_recorded(self):
        self.regenerating_project()
        self.pr_run()
        s = self.sync_run(regenerate=True)
        tree = Path(s["worktree"])
        git(tree, "reset", "-q", "--hard", "HEAD^1")
        subprocess.run(["git", "-C", str(tree), *ID, "merge", "-q", "origin/master"], capture_output=True)
        (tree / "x.py").write_text("x = 6\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "--no-edit")
        kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append)
        [record] = kanban_run.load(self.state_dir, "nt-pr9")["base_merges"]
        self.assertEqual((record["conflicts"], record["regenerated"]), (True, False))

    def test_the_pull_after_a_rejected_push_is_recorded_on_the_run_of_the_pr(self):
        self.pr_run()
        s = self.sync_run()
        merged = git(s["worktree"], "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "feat/nt-7/x")
        (self.repo / "y.py").write_text("y = 1\n")
        git(self.repo, "add", "y.py")
        git(self.repo, *ID, "commit", "-q", "-m", "colleague pushes")
        git(self.repo, "push", "-q", "origin", "feat/nt-7/x")
        pushed = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "master")
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append), "SYNCED")
        records = kanban_run.load(self.state_dir, "nt-pr9")["base_merges"]
        pull = next(r for r in records if r["base"] == "feat/nt-7/x")
        self.assertEqual((pull["parents"], pull["commit"]), ([merged, pushed], git(s["worktree"], "rev-parse", "HEAD")))
        self.assertEqual((pull["conflicts"], pull["regenerated"]), (False, False))
        self.assertEqual(len(records), 2)

    def test_a_sync_run_whose_check_fails_settles_the_attempt_and_starts_the_next(self):
        s = self.sync_run(merged=False)
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append),
                         "VERIFY_FIX")
        disk = self.disk(s["id"])
        first, second = disk["attempts"]
        self.assertEqual((first["state"], second["state"], second["role"]), ("changes", "running", "worker"))
        self.assertEqual(disk["step"]["name"], "agent:worker")
        self.assertIn("project check failed", first["outcome"])

    def test_the_fix_run_starts_with_the_head_of_the_pr_and_the_query_asks_for_it(self):
        self.assertIn("headRefOid", kanban_run.THREADS_QUERY)
        feedback = lambda repo, number: {**self.feedback(repo, number), "headRefOid": "a" * 40}
        s = kanban_run.fix_pr(self.project, 9, self.state_dir, worker="worker", reviewer="reviewer",
                              feedback=feedback, tracker=self.tracker)
        self.assertEqual(self.disk(s["id"])["pr"], {"number": 9, "head": "a" * 40, "url": "https://pr/9"})

    def test_pr_feedback_passes_the_head_the_forge_gave(self):
        answers = iter(["o/r\n", json.dumps({"data": {"repository": {"pullRequest": {
            "number": 9, "title": "t", "url": "https://pr/9", "headRefName": "b", "baseRefName": "master",
            "headRefOid": "c" * 40, "reviews": {"nodes": []}, "comments": {"nodes": []}, "commits": {"nodes": []},
            "reviewThreads": {"nodes": []}}}}}), "me\n"])
        queries = []

        def fake(*args, cwd=None):
            queries.append(args)
            return next(answers)
        real = kanban_run.gh
        kanban_run.gh = fake
        self.addCleanup(setattr, kanban_run, "gh", real)
        self.assertEqual(kanban_run.pr_feedback(self.repo, 9)["headRefOid"], "c" * 40)
        self.assertTrue(any("headRefOid" in str(a) for a in queries[1]))

    def test_a_fix_run_writes_verify_then_push_and_ends_published_at_the_pushed_head(self):
        feedback = lambda repo, number: {**self.feedback(repo, number), "headRefOid": "a" * 40}
        s = kanban_run.fix_pr(self.project, 9, self.state_dir, worker="worker", reviewer="reviewer",
                              feedback=feedback, tracker=self.tracker)
        self.watch = s["id"]
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, *ID, "commit", "-q", "-am", "fix: six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps([{"thread": "T1", "verdict": "fixed", "why": "done", "reply": "ok"}]))
        self.board_set(s["tasks"][0], "done", runs=[{"outcome": "completed", "profile": "reviewer", "metadata": {"verdict": "go"}}])
        seen = self.steps_seen()
        waited = kanban_run.deliver(self.project, self.state_dir, s["id"], self.tracker, self.sent.append,
                                    post=self.post, gate=lambda *a, **kw: "wait")
        self.assertEqual(waited, "WAITING_DECISION")
        self.assertEqual(self.disk(s["id"])["step"]["name"], "push")
        self.assertEqual(seen, [("check", "verify")])
        self.assertEqual(kanban_run.publish(self.project, self.state_dir, s["id"], self.sent.append, post=self.post),
                         "PUBLISHED")
        head = git(tree, "rev-parse", "HEAD")
        disk = self.disk(s["id"])
        self.assertEqual((disk["step"]["name"], disk["pr"]["head"], disk["pr"]["number"]), ("pr_open", head, 9))
        attempt = next(a for a in disk["attempts"] if a["role"] == "worker")
        self.assertEqual((attempt["state"], attempt["pr_head"]), ("done", head))

    def post(self, *args, cwd=None):
        self.posted.append(args)
        return "{}"

    def test_a_board_task_may_fail_three_times_before_the_board_gives_up(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        create = self.calls()[0]
        self.assertEqual(create[create.index("--max-retries") + 1], "3")
        self.assertEqual(self.project.workflow.limits.board.max_retries, 3)

    def limited(self, **groups):
        """The project with `[workflow.limits.<group>] <key> = <value>` of its own."""
        table = {"limits": {group: values for group, values in groups.items()}}
        return replace(self.project, workflow=workflow.build(project=table, project_name=self.project.name))

    def test_the_board_retries_of_a_task_are_the_projects(self):
        kanban_run.start(self.limited(board={"max_retries": 5}), 7, self.state_dir, self.tracker, worker="worker",
                         reviewer="reviewer")
        create = self.calls()[0]
        self.assertEqual(create[create.index("--max-retries") + 1], "5")

    def test_a_follow_up_task_of_a_new_head_is_a_new_task_and_of_the_same_head_the_same_one(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        first = kanban_run.follow_up_task(self.project, s, "fix", "lead")["id"]
        self.board_set(first, "done")
        s["tasks"].append(first)
        self.assertEqual(kanban_run.follow_up_task(self.project, s, "fix", "lead")["id"], first)
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 3\n")
        git(tree, *ID, "commit", "-q", "-am", "perf(x): more [NT-7]")
        second = kanban_run.follow_up_task(self.project, s, "fix", "lead")["id"]
        self.assertNotEqual(second, first)
        keys = [c[c.index("--idempotency-key") + 1] for c in self.calls() if c[:2] == ["kanban", "create"]][1:]
        self.assertEqual(keys[0], f"harness:{s['id']}:fix:{git(tree, 'rev-parse', 'HEAD~1')}")
        self.assertEqual(keys[-1], f"harness:{s['id']}:fix:{git(tree, 'rev-parse', 'HEAD')}")

    def test_without_fixes_the_first_failed_check_goes_to_the_owner(self):
        self.project = self.limited(verify={"max_fixes": 0})
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s, ok=False)
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertIn("падает и после 0 исправлений", self.sent[-1])
        self.assertEqual(self.opened, [])

    def test_more_fixes_keep_the_run_with_the_worker_longer(self):
        self.project = self.limited(verify={"max_fixes": 3})
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s, ok=False)
        self.board_set("t_1", "done")
        phases = []
        for task_id in ("t_2", "t_3", "t_4"):
            phases.append(self.deliver())
            self.retry(s)
            self.board_set(task_id, "done")
        self.assertEqual(phases, ["VERIFY_FIX"] * 3)
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertIn("после 3 исправлений", self.sent[-1])

    def test_a_project_that_allows_no_crash_unblock_leaves_the_crash_to_triage(self):
        self.project = self.limited(board={"max_crash_unblocks": 0})
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.board_set("t_1", "blocked", events=[self.CRASH])
        self.deliver()
        self.assertNotIn(["kanban", "unblock", "t_1"], self.calls())
        [blocked] = kanban_run.agent_blocks(self.state_dir, self.project, board=lambda i: json.loads(self.board.read_text())[i])
        self.assertIn("exited with code 130", blocked["reason"])

    def test_fix_starts_for_conversation_item_without_legacy_threads(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:77', subject='pr:9', source='conversation', ref='https://pr/9#77',
                                    thread=None, author='me', text='Please fix', created_at='2026-11-13')])
        def feedback(repo, number):
            return {**self.feedback(repo, number), 'threads': []}
        s = kanban_run.fix_pr(self.project, 9, self.state_dir, worker='worker', reviewer='reviewer', feedback=feedback)
        body = self.calls()[0][self.calls()[0].index('--body') + 1]
        self.assertIn('comment:77', body)
        self.assertIn('Please fix', body)
        self.assertIn('"item"', body)
        self.assertTrue(self.calls()[0][self.calls()[0].index('--idempotency-key') + 1].endswith(f":fix:{git(s['worktree'], 'rev-parse', 'HEAD')}"))
        self.assertNotEqual(s['id'], 'nt-pr9')

    def test_item_assessment_publishes_and_closes_conversation_item(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:77', subject='pr:9', source='conversation', ref='https://pr/9#77',
                                    thread=None, author='me', text='Please fix', created_at='2026-11-13')])
        s = self.start_fix()
        tree = Path(s['worktree'])
        (tree / 'x.py').write_text('x = 6\n')
        git(tree, *ID, 'commit', '-q', '-am', 'fix: six')
        (tree / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([{'item': 'comment:77', 'verdict': 'fixed_differently',
                                                     'why': 'fixed', 'reply': 'done', 'evidence': None, 'actions': []}]))
        self.board_set(s['tasks'][0], 'done', runs=[{'outcome': 'completed', 'profile': 'reviewer',
                                                       'metadata': {'verdict': 'go', 'items': [{'id': 'comment:77', 'confirmed': True}]}}])
        self.assertEqual(self.deliver_fix(s['id']), 'PUBLISHED')
        item = store.read('pr:9')['items'][0]
        self.assertEqual(item['status'], 'done')
        self.assertTrue(item['evidence'])
        self.assertTrue(any('https://pr/9#77' in value for value in self.posted[0]))

    def test_fix_task_creation_recovers_after_interrupted_start(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:77', subject='pr:9', source='conversation', ref='url',
                                    thread=None, author='me', text='fix', created_at='2026-11-13')])
        real = kanban_run.kanban
        def fail(*args):
            raise kanban_run.KanbanError('interrupted')
        kanban_run.kanban = fail
        try:
            with self.assertRaises(kanban_run.KanbanError):
                self.start_fix()
        finally:
            kanban_run.kanban = real
        [path] = kanban_run.run_files(self.state_dir)
        s = json.loads(path.read_text())
        self.assertEqual(s['tasks'], [])
        kanban_run.recover_fix(self.project, self.state_dir, s)
        recovered = kanban_run.load(self.state_dir, s['id'])
        self.assertEqual(recovered['phase'], 'RUNNING')
        self.assertEqual(len(recovered['tasks']), 1)
        call = self.calls()[-1]
        self.assertEqual(call[call.index('--idempotency-key') + 1], f"harness:{s['id']}:fix:{git(s['worktree'], 'rev-parse', 'HEAD')}")

    def test_fix_assessment_requires_owner_decisions_of_its_run(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:77', subject='pr:9', source='conversation', ref='url',
                                    thread=None, author='me', text='fix', created_at='2026-11-13')])
        s = self.start_fix()
        subject = f"run:{s['id']}"
        store.collect(subject, [dict(id='decision:t_1:5', subject=subject, source='decision', ref='board:t_1',
                                     thread=None, author='owner', text='Owner decision: keep it', created_at='now')])
        (Path(s['worktree']) / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([{'item': 'comment:77', 'verdict': 'fixed', 'why': 'done'}]))
        self.board_set(s['tasks'][0], 'done')
        self.assertEqual(self.deliver_fix(s['id']), 'ITEMS_OPEN')
        self.assertEqual(self.posted, [])

    def test_changed_item_during_publish_approval_is_not_pushed(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        record = dict(id='comment:77', subject='pr:9', source='conversation', ref='url',
                      thread=None, author='me', text='fix', created_at='2026-11-13')
        store.collect('pr:9', [record])
        s = self.start_fix()
        tree = Path(s['worktree'])
        (tree / 'x.py').write_text('x = 6\n')
        git(tree, *ID, 'commit', '-q', '-am', 'fix: six')
        (tree / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([{'item': 'comment:77', 'verdict': 'fixed', 'why': 'done'}]))
        self.board_set(s['tasks'][0], 'done', runs=[{'outcome': 'completed', 'profile': 'reviewer',
                                                       'metadata': {'verdict': 'go', 'items': [{'id': 'comment:77', 'confirmed': True}]}}])
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s['id'], self.tracker, self.sent.append,
                                           post=self.post, gate=lambda *a, **kw: 'wait'), 'WAITING_DECISION')
        store.collect('pr:9', [{**record, 'text': 'changed'}])
        self.assertEqual(kanban_run.publish(self.project, self.state_dir, s['id'], self.sent.append, post=self.post),
                         'ITEMS_OPEN')
        self.assertEqual(git(self.dir / 'origin.git', 'show', 'feat/nt-7/x:x.py'), 'x = 5')

    def test_item_close_missing_reviewer_confirmation_returns_to_worker(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:77', subject='pr:9', source='conversation', ref='url',
                                    thread=None, author='me', text='fix', created_at='now')])
        s = self.start_fix()
        (Path(s['worktree']) / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([{'item': 'comment:77', 'verdict': 'fixed', 'why': 'done'}]))
        self.board_set(s['tasks'][0], 'done', runs=[{'outcome': 'completed', 'profile': 'reviewer', 'metadata': {'verdict': 'go'}}])
        self.assertEqual(self.deliver_fix(s['id']), 'ITEMS_OPEN')
        self.assertEqual(store.read('pr:9')['items'][0]['status'], 'open')
        self.assertEqual(self.posted, [])

    def test_manual_fix_without_collected_items_also_gets_unique_id(self):
        s = self.start_fix()
        self.assertNotEqual(s['id'], 'nt-pr9')
        call = self.calls()[0]
        self.assertEqual(call[call.index('--idempotency-key') + 1], f"harness:{s['id']}:fix:{git(s['worktree'], 'rev-parse', 'HEAD')}")

    def test_owner_verdict_in_item_assessment_can_be_listed(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:77', subject='pr:9', source='conversation', ref='url',
                                    thread=None, author='me', text='fix', created_at='now')])
        s = self.start_fix()
        (Path(s['worktree']) / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([{'item': 'comment:77', 'verdict': 'owner', 'why': 'which?'}]))
        self.board_set(s['tasks'][0], 'done')
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_DECISION')
        waiting = store.read('pr:9')['items'][0]['waiting']
        self.assertEqual([(q['kind'], q['question']) for q in waiting], [('owner_question', 'which?')])
        self.assertEqual(kanban_run.owner_threads(self.state_dir)[0]['threads'][0]['thread'], 'comment:77')

    def test_owner_item_decision_publishes_and_closes(self):
        from singlepane.core.items import Store
        for verdict in ('fixed', 'disagree'):
            with self.subTest(verdict=verdict):
                store = Store(self.state_dir)
                ident = 'comment:' + verdict
                store.collect('pr:9', [dict(id=ident, subject='pr:9', source='conversation', ref='url',
                                            thread=None, author='me', text='fix', created_at='now')], complete=True)
                for old in store.read('pr:9')['items']:
                    if old['id'] != ident and old['status'] == 'open':
                        store.mark('pr:9', old['id'], 'done', 'previous')
                s = self.start_fix()
                (Path(s['worktree']) / 'ok.flag').write_text('')
                assessment = [{'item': ident, 'verdict': 'owner', 'why': 'which?'}]
                Path(s['assessment']).write_text(json.dumps(assessment))
                self.board_set(s['tasks'][0], 'done')
                self.assertEqual(self.deliver_fix(s['id']), 'WAITING_DECISION')
                assessment[0].update(verdict=verdict, why='Decision made')
                Path(s['assessment']).write_text(json.dumps(assessment))
                self.assertEqual(kanban_run.publish(self.project, self.state_dir, s['id'], self.sent.append,
                                                    post=self.post), 'PUBLISHED')
                item = next(i for i in store.read('pr:9')['items'] if i['id'] == ident)
                self.assertEqual(item['status'], 'done' if verdict == 'fixed' else 'not_doing')

    def test_a_fix_run_with_no_issue_number_still_loses_every_closing_link_on_update(self):
        from singlepane.core.items import Store
        closing = "Fixes https://github.com/o/r/issues/7"
        text = f"## What changed\n- X is cached now.\n\n## Checks\n- Tests passed.\n\n{closing}"
        for tracker in ("github", "forgejo"):
            with self.subTest(tracker=tracker):
                self.project = Project(**{**self.project.__dict__, "tracker": tracker})
                ident = "comment:" + tracker
                store = Store(self.state_dir)
                store.collect("pr:9", [dict(id=ident, subject="pr:9", source="conversation", ref="url", thread=None,
                                            author="me", text="fix", created_at="now")], complete=True)
                for old in store.read("pr:9")["items"]:
                    if old["id"] != ident and old["status"] == "open":
                        store.mark("pr:9", old["id"], "done", "previous")
                s = self.start_fix()
                tree = Path(s["worktree"])
                (tree / "x.py").write_text(f"x = '{tracker}'\n")
                git(tree, *ID, "commit", "-q", "-am", "fix: " + tracker)
                (tree / "ok.flag").write_text("")
                Path(s["assessment"]).write_text(json.dumps([{"item": ident, "verdict": "fixed_differently",
                                                             "why": "fixed", "reply": "done", "evidence": None,
                                                             "actions": []}]))
                self.board_set(s["tasks"][0], "done", runs=[
                    {"profile": "worker", "outcome": "review_requested", "summary": "Done",
                     "metadata": {"pr_text": text}},
                    {"outcome": "completed", "profile": "reviewer",
                     "metadata": {"verdict": "go", "items": [{"id": ident, "confirmed": True}]}}])
                self.assertEqual(self.deliver_fix(s["id"]), "PUBLISHED")
                self.assertNotIn("number", kanban_run.load(self.state_dir, s["id"]))
                patch = [a for a in self.posted if "PATCH" in a][-1]
                body = next(x for x in patch if str(x).startswith("body="))
                if tracker == "github":
                    self.assertNotIn("Fixes", body)
                    self.assertNotIn("issues/7", body.replace("Refs https://github.com/o/r/issues/7", ""))
                    self.assertIn("Refs", body)
                else:
                    self.assertIn(closing, body)

    def test_owner_decision_cannot_change_reviewed_entries_or_publish_invalid_verdict(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id=f'comment:{n}', subject='pr:9', source='conversation', ref='url',
                                    thread=None, author='me', text='fix', created_at='now') for n in (1, 2)])
        s = self.start_fix()
        (Path(s['worktree']) / 'ok.flag').write_text('')
        assessment = [{'item': 'comment:1', 'verdict': 'owner', 'why': 'which?'},
                      {'item': 'comment:2', 'verdict': 'fixed', 'why': 'done'}]
        path = Path(s['assessment'])
        path.write_text(json.dumps(assessment))
        self.board_set(s['tasks'][0], 'done', runs=[{'outcome': 'completed', 'profile': 'reviewer',
                         'metadata': {'verdict': 'go', 'items': [{'id': 'comment:2', 'confirmed': True}]}}])
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_DECISION')
        for candidate in ([{'item': 'comment:1', 'verdict': 'disagree', 'why': ''}, assessment[1]],
                          [{'item': 'comment:1', 'verdict': 'invalid', 'why': 'reason'}, assessment[1]],
                          [{'item': 'comment:1', 'verdict': 'fixed', 'why': 'done'},
                           {**assessment[1], 'why': 'changed'}],
                          [{'item': 'comment:1', 'verdict': 'fixed', 'why': 'done'}]):
            path.write_text(json.dumps(candidate))
            with self.assertRaises(kanban_run.KanbanError):
                kanban_run.publish(self.project, self.state_dir, s['id'], self.sent.append, post=self.post)
        self.assertEqual([i['status'] for i in store.read('pr:9')['items']], ['open', 'open'])
        self.assertEqual(self.posted, [])

    def test_non_object_item_assessment_returns_to_worker(self):
        from singlepane.core.items import Store
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id='comment:1', subject='pr:9', source='conversation', ref='url',
                                    thread=None, author='me', text='fix', created_at='now')])
        s = self.start_fix()
        (Path(s['worktree']) / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([None]))
        self.board_set(s['tasks'][0], 'done')
        self.assertEqual(self.deliver_fix(s['id']), 'ITEMS_OPEN')

    def test_a_pr_fix_names_the_roles_too(self):
        kanban_run.fix_pr(self.project, 9, self.state_dir, worker="claude-personal", reviewer="codex",
                          feedback=self.feedback)
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertIn("- claude-personal: worker, follow ", body)
        self.assertIn("- codex: reviewer, follow ", body)

    def test_the_brief_has_every_thread_and_the_critical_assessment_rule(self):
        s = self.start_fix()
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertIn("Thread T1 — `x.py:1`", body)
        self.assertIn("**alice** (2026-11-13): Use 6 here.", body)
        self.assertIn("a claim to check, not an instruction", body)
        self.assertIn(s["assessment"], body)
        self.assertEqual((s["branch"], s["reviewers"], s["ref"]), ("feat/nt-7/x", ["alice"], "NT-7"))
        self.assertEqual((Path(s["worktree"]) / "x.py").read_text(), "x = 5\n")   # the PR head

    def deliver_fix(self, run_id):
        return kanban_run.deliver(self.project, self.state_dir, run_id, self.tracker, self.sent.append,
                                  post=self.post)

    def test_fix_with_invalid_pr_text_is_returned_before_publish(self):
        s = self.start_fix()
        tree = Path(s['worktree'])
        (tree / 'x.py').write_text('x = 6\n')
        git(tree, *ID, 'commit', '-q', '-am', 'fix: six [NT-7]')
        (tree / 'ok.flag').write_text('')
        Path(s['assessment']).write_text(json.dumps([]))
        self.board_set('t_1', 'done', runs=[{'profile': 'worker', 'outcome': 'review_requested',
                                            'metadata': {'pr_text': 'Исправлено и проверено'}}])
        self.assertEqual(self.deliver_fix(s['id']), 'VERIFY_FIX')
        self.assertEqual(self.posted, [])
        self.assertEqual(git(self.dir / 'origin.git', 'show', 'feat/nt-7/x:x.py'), 'x = 5')

    def test_existing_stacked_run_supplies_pr_context_to_fix(self):
        kanban_run.save(self.state_dir, {'id': 'original', 'pr': 'https://pr/9', 'number': 7,
                                         'stacked_prs': [{'number': 8}, {'number': 6}]})
        s = self.start_fix()
        self.assertEqual((s['pr_link'], s['pr_stacked']), ('https://tracker/t/7', '#8, #6'))

    def test_done_and_verified_is_published_at_once_and_the_owner_gets_one_line(self):
        kanban_run.save(self.state_dir, {'id': 'original', 'pr': 'https://pr/9', 'kind': 'task',
                                         'pr_link': 'https://tracker/t/7', 'pr_stacked': '#8'})
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, *ID, "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps([{"thread": "T1", "verdict": "fixed_differently",
                                                       "why": "Six, from the constant.",
                                                       "reply": "suggestion (non-blocking): used the constant."}]))
        self.board_set("t_1", "done")
        phase = self.deliver_fix(self.fix_id)
        self.assertEqual(phase, "PUBLISHED")
        [line] = self.sent
        self.assertTrue(line.startswith("ℹ️ PR #9"))
        self.assertIn("alice", line)
        self.assertNotIn("Что сделать", line)
        self.assertNotIn("«ок", line)
        self.assertEqual(self.tracker.moves, [(7, "fix"), (7, "pr-review")])   # the fixes are out for review again
        self.assertEqual(git(self.dir / "origin.git", "show", "feat/nt-7/x:x.py"), "x = 6")
        self.assertIn("t=T1", self.posted[0])
        self.assertTrue(any('<!-- harness -->' in value for value in self.posted[0]))
        self.assertEqual(self.posted[1][3], "repos/o/r/pulls/9")
        body = next(value[5:] for value in self.posted[1] if value.startswith('body='))
        self.assertIn('[NT-7](https://tracker/t/7)', body)
        self.assertIn('## What changed\n- X is cached now.', body)
        self.assertIn(f"`{self.project.verify.replace('{base}', s['base_sha'])}` — passed (exit 0).", body)
        self.assertIn('Stacked on #8: merge that PR first.', body)
        self.assertEqual(self.posted[2][3], "repos/o/r/pulls/9/requested_reviewers")
        self.assertEqual(len(self.posted), 3)

    # ---- the PR text and the moved branch of a fix run

    def finished_fix(self):
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, *ID, "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps([]))
        return s

    def test_a_fix_run_uses_the_pr_text_of_an_earlier_task_when_the_last_has_none(self):
        s = self.finished_fix()
        self.board_set("t_1", "done")
        self.second_task(s, self.NO_TEXT)
        self.assertEqual(self.deliver_fix(s["id"]), "PUBLISHED")
        body = next(v[5:] for v in self.posted[-2] if v.startswith("body="))
        self.assertIn("X is cached now.", body)

    def test_a_fix_branch_that_moved_on_the_remote_is_merged_before_the_push(self):
        s = self.finished_fix()
        self.board_set("t_1", "done")
        self.push_elsewhere("feat/nt-7/x", "sync.txt", "from the sync\n")
        self.assertEqual(self.deliver_fix(s["id"]), "PUBLISHED")
        origin = self.dir / "origin.git"
        self.assertEqual(git(origin, "show", "feat/nt-7/x:sync.txt"), "from the sync")
        self.assertEqual(git(origin, "show", "feat/nt-7/x:x.py"), "x = 6")
        self.assertEqual(len(git(origin, "rev-list", "--merges", "feat/nt-7/x").split()), 1)

    def test_a_fix_branch_whose_check_fails_after_taking_the_remote_in_goes_back_to_the_worker(self):
        from dataclasses import replace
        self.project = replace(self.project, verify="test -f ok.flag && ! test -f bad.txt")
        s = self.finished_fix()
        self.board_set("t_1", "done")
        self.push_elsewhere("feat/nt-7/x", "bad.txt", "oops\n")
        before = git(self.dir / "origin.git", "rev-parse", "feat/nt-7/x")
        self.assertEqual(self.deliver_fix(s["id"]), "VERIFY_FIX")
        self.assertEqual(git(self.dir / "origin.git", "rev-parse", "feat/nt-7/x"), before)
        self.assertEqual(self.posted, [])

    def test_a_fix_branch_that_conflicts_with_the_remote_goes_back_to_the_worker(self):
        s = self.finished_fix()
        self.board_set("t_1", "done")
        self.push_elsewhere("feat/nt-7/x", "x.py", "x = 9\n")
        before = git(self.dir / "origin.git", "rev-parse", "feat/nt-7/x")
        self.assertEqual(self.deliver_fix(s["id"]), "VERIFY_FIX")
        self.assertEqual(git(self.dir / "origin.git", "rev-parse", "feat/nt-7/x"), before)
        self.assertEqual(git(s["worktree"], "status", "--porcelain"), "")
        body = next(c[c.index("--body") + 1] for c in self.calls() if c[:2] == ["kanban", "create"] and "fix: the project check" in c[2])
        self.assertIn("git merge origin/feat/nt-7/x", body)

    def test_a_reply_to_a_pr_conversation_comment_goes_to_the_pr_conversation(self):
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, *ID, "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps([{"thread": "conversation:77", "verdict": "fixed",
                                                       "why": "Removed.", "reply": "Removed the subject filter."}]))
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver_fix(self.fix_id), "PUBLISHED")
        self.assertEqual(self.posted[0][:3], ("api", "repos/o/r/issues/9/comments", "-f"))
        self.assertTrue(any(value == 'body=Removed the subject filter.\n\n<!-- harness -->' for value in self.posted[0]))

    def test_owner_threads_of_a_fix_waiting_for_ok_are_listed_for_the_orchestrator(self):
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps([
            {"thread": "T1", "verdict": "owner", "why": "Which first?", "reply": None},
            {"thread": "T2", "verdict": "fixed", "why": "done", "reply": None}]))
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver_fix(self.fix_id), "WAITING_DECISION")
        self.assertEqual(self.posted, [])                     # nothing goes out while a thread is undecided
        [item] = kanban_run.owner_threads(self.state_dir)
        self.assertEqual((item["run"], item["pr"], item["threads"]), (self.fix_id, 9, [{"thread": "T1", "why": "Which first?"}]))
        self.assertTrue(item["assessment"].endswith(f"{self.fix_id}.assessment.json"))
        self.assertNotIn("❓", " ".join(self.sent))       # the owner is not asked: the orchestrator decides
        self.assertEqual(self.sent, [])
        Path(s["assessment"]).write_text(json.dumps([
            {"thread": "T1", "verdict": "disagree", "why": "Reset is the card's contract.", "reply": "Kept."},
            {"thread": "T2", "verdict": "fixed", "why": "done", "reply": None}]))
        self.assertEqual(kanban_run.publish(self.project, self.state_dir, self.fix_id, self.sent.append, post=self.post),
                         "PUBLISHED")
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("ℹ️ PR #9"))
        self.assertEqual(kanban_run.owner_threads(self.state_dir), [])

    def waiting_on_owner_threads(self, verdicts):
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps(
            [{"thread": f"T{n}", "verdict": v, "why": "w", "reply": None} for n, v in enumerate(verdicts, 1)]))
        self.board_set("t_1", "done")
        self.deliver_fix(self.fix_id)

    def sweep_waking(self, woken, fail=False):
        def wake(run):
            if fail:
                raise OSError("gateway is down")
            woken.append(run["id"])
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         pr_view=lambda repo, url: {"state": "CLOSED"}, wake=wake)

    def waiting_on_owner_threads_run(self, assessment):
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, *ID, "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps(assessment))
        self.board_set("t_1", "done")
        self.deliver_fix(self.fix_id)
        return kanban_run.load(self.state_dir, self.fix_id)

    def goes_back(self, **field):
        s = self.waiting_on_owner_threads_run([{"thread": "T1", "verdict": "disagree", "why": "w", "reply": "Kept.",
                                                **field}])
        self.assertEqual((s["phase"], self.posted), ("VERIFY_FIX", []))
        call = self.calls()[-1]
        body = call[call.index("--body") + 1]
        self.assertIn("verdict", body)
        self.assertIn("owner", body)

    def test_a_russian_line_asking_for_the_owner_on_a_plain_disagreement_goes_back_to_the_writer(self):
        """The writer marked a question for the owner as `disagree`: it reached no orchestrator and landed on the
        owner as a technical question. The harness sends the run back to the writer instead of publishing."""
        self.goes_back(did_ru="Нужно решение владельца: оставить метод или убрать.")

    def test_an_english_reason_asking_for_the_owner_on_a_plain_disagreement_goes_back_to_the_writer(self):
        self.goes_back(why="This needs the owner's decision on the volume.")

    def test_a_thread_marked_owner_is_left_for_the_orchestrator(self):
        s = self.waiting_on_owner_threads_run([{"thread": "T1", "verdict": "owner", "why": "Which first? The owner."}])
        self.assertEqual(s["phase"], "WAITING_DECISION")

    def test_a_plain_disagreement_is_published(self):
        s = self.waiting_on_owner_threads_run([{"thread": "T1", "verdict": "disagree", "why": "Slower here.",
                                                "reply": "Kept."}])
        self.assertEqual(s["phase"], "PUBLISHED")

    def test_a_fix_run_with_threads_for_the_owner_wakes_the_orchestrator_once(self):
        """A finished fix run raises no board block, so no hook fires: the sweep must wake the orchestrator itself,
        or its owner threads are decided by nobody and the owner is never asked."""
        self.waiting_on_owner_threads(["owner", "fixed"])
        woken = []
        self.sweep_waking(woken)
        self.sweep_waking(woken)
        self.assertEqual(woken, [self.fix_id])

    def test_a_fix_run_without_threads_for_the_owner_wakes_nobody(self):
        self.waiting_on_owner_threads(["fixed", "disagree"])
        woken = []
        self.sweep_waking(woken)
        self.assertEqual(woken, [])

    def test_a_failed_wake_is_tried_again_by_the_next_sweep(self):
        self.waiting_on_owner_threads(["owner"])
        self.sweep_waking([], fail=True)
        woken = []
        self.sweep_waking(woken)
        self.assertEqual(woken, [self.fix_id])

    def test_publishing_fixes_set_to_ask_waits_and_the_sweep_publishes_after_yes(self):
        s = self.start_fix()
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 6\n")
        git(tree, *ID, "commit", "-q", "-am", "fix(x): six [NT-7]")
        (tree / "ok.flag").write_text("")
        Path(s["assessment"]).write_text(json.dumps([{"thread": "T1", "verdict": "fixed", "why": "6", "reply": "Done."}]))
        self.board_set("t_1", "done")
        answer = {"now": "wait"}
        gate = lambda project, action, subject, **kw: answer["now"] if action == "publish_fixes" else "go"
        phase = kanban_run.deliver(self.project, self.state_dir, self.fix_id, self.tracker, self.sent.append,
                                   post=self.post, gate=gate)
        self.assertEqual(phase, "WAITING_DECISION")
        self.assertEqual(self.posted, [])
        sweep = lambda: kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda p: self.tracker,
                                         self.sent.append, gate=gate, post=self.post)
        sweep()
        self.assertEqual(self.posted, [])
        answer["now"] = "go"
        self.assertEqual(sweep(), {self.fix_id: "PUBLISHED"})
        self.assertIn("t=T1", self.posted[0])

    def test_a_thread_for_the_owner_blocks_publish(self):
        s = self.start_fix()
        Path(s["assessment"]).write_text(json.dumps([{"thread": "T1", "verdict": "owner", "why": "?", "reply": None}]))
        self.board_set("t_1", "done")
        self.deliver_fix(self.fix_id)
        with self.assertRaisesRegex(kanban_run.KanbanError, "undecided"):
            kanban_run.publish(self.project, self.state_dir, self.fix_id, self.sent.append, post=self.post)

    def test_sweep_skips_the_assessment_file_beside_the_run(self):
        s = self.start_fix()
        Path(s["assessment"]).write_text("[]")
        self.board_set("t_1", "running")
        self.assertEqual(kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                          self.sent.append), {})

    def test_the_card_view_shows_who_works_and_the_owners_question(self):
        s = self.start_fix()
        board = [{"task": {"status": "running"}, "events": [],
                  "runs": [{"profile": "worker", "outcome": "review_requested", "summary": "Fixed it.\nmore",
                            "started_at": "1795000000", "ended_at": "1795000100"},
                           {"profile": "reviewer", "outcome": None, "summary": None, "started_at": "1795000200",
                            "ended_at": None}]}]
        card = kanban_run.view(s, board)
        self.assertEqual((card["phase"], card["step"], card["current"]), ("RUN", "reviewer on board task t_1", "2"))
        self.assertEqual([t["title"] for t in card["tasks"]], ["worker: handed to review", "reviewer: working"])
        self.assertEqual(card["last"], "Fixed it.")
        s["phase"] = "WAITING_DECISION"
        board[0]["task"]["status"] = "done"
        card = kanban_run.view(s, board)
        self.assertEqual((card["phase"], card["options"], card["question"]), ("RUN", [], None))
        self.assertIn("orchestrator", card["step"])

    def test_board_tasks_come_back_in_order_and_an_unknown_one_is_skipped(self):
        for _ in range(3):
            kanban_run.start(self.project, 7 + _, self.state_dir, self.tracker, worker="worker", reviewer="reviewer") \
                if _ < 2 else None
        shown = kanban_run.board_tasks(["t_2", "t_nope", "t_1"])
        self.assertEqual([s["task"]["id"] for s in shown], ["t_2", "t_1"])

    def test_a_card_the_board_split_shows_the_steps_that_work_and_not_a_stale_question(self):
        s = self.start_fix()
        parent = {"task": {"id": "t_1", "status": "todo"},
                  "events": [{"kind": "blocked", "payload": {"reason": "Old question, already answered"}}],
                  "runs": [{"profile": "codex", "outcome": "blocked", "summary": None, "started_at": "1795000000",
                            "ended_at": "1795000100"}]}
        step = {"task": {"id": "t_2", "status": "running"}, "events": [],
                "runs": [{"profile": "codex", "outcome": None, "summary": None, "started_at": "1795000300",
                          "ended_at": None}]}
        card = kanban_run.view(s, [parent], steps=[step])
        self.assertEqual(card["phase"], "RUN")
        self.assertIsNone(card["question"])
        self.assertEqual(card["step"], "codex on board task t_2")
        self.assertEqual(len(card["tasks"]), 2)

    def test_a_blocked_step_is_on_the_orchestrator_not_a_question_to_the_owner(self):
        s = self.start_fix()
        blocked = {"task": {"id": "t_2", "status": "blocked"},
                   "events": [{"kind": "blocked", "payload": {"reason": "Which overflow policy?"}}],
                   "runs": [{"profile": "codex", "outcome": "blocked", "summary": None, "started_at": "1795000300",
                             "ended_at": "1795000400"}]}
        card = kanban_run.view(s, [{"task": {"id": "t_1", "status": "todo"}, "events": [], "runs": []}], steps=[blocked])
        self.assertEqual((card["phase"], card["question"]), ("RUN", None))
        self.assertIn("orchestrator", card["step"])
        self.assertIn("Which overflow policy?", card["step"])

    def test_a_missing_assessment_goes_back_to_the_worker(self):
        self.start_fix()
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(self.fix_id), "VERIFY_FIX")


class RunRecord(unittest.TestCase):
    """The run file of schema 2: immutable identity, attempts, the current step."""
    setUp = KanbanRun.setUp
    calls = KanbanRun.calls
    board_set = KanbanRun.board_set
    work = KanbanRun.work
    open_pr = KanbanRun.open_pr
    deliver = KanbanRun.deliver
    sweep = KanbanRun.sweep

    def path(self, run_id="nt-7"):
        return self.state_dir / "kanban" / f"{run_id}.json"

    def on_disk(self, run_id="nt-7"):
        return json.loads(self.path(run_id).read_text())

    def start(self):
        return kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")

    # ---- the v1 file

    def test_a_v1_file_reads_as_attempts_with_unknowns_null_and_is_not_rewritten(self):
        v1 = {"id": "nt-7", "number": 7, "ref": "NT-7", "title": "T", "phase": "PR_OPEN", "branch": "feat/nt-7/x",
              "parent": "nt-3", "pr": "https://pr/12", "tasks": ["t_1", "t_9"], "worker": "worker",
              "reviewer": "reviewer", "fixes": 1}
        self.path().parent.mkdir(parents=True)
        self.path().write_text(json.dumps(v1))
        self.board.write_text(json.dumps({"t_1": {"task": {"id": "t_1", "status": "done"}, "runs": [], "events": []}}))
        before = self.path().read_bytes()
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(s["attempts"], [
            {"attempt": 1, "role": None, "board_task": "t_1", "board_run": None, "state": "done", "pr_head": None,
             "outcome": None, "started_at": None, "ended_at": None},
            {"attempt": 2, "role": None, "board_task": "t_9", "board_run": None, "state": "unknown", "pr_head": None,
             "outcome": None, "started_at": None, "ended_at": None}])
        self.assertEqual((s["run_id"], s["kind"], s["card"], s["branch"], s["parent_run"], s["step"]),
                         ("nt-7", "card", 7, "feat/nt-7/x", "nt-3", None))
        self.assertEqual((s["pr"]["number"], s["pr"]["head"]), (12, None))
        self.assertEqual(s["tasks"], ["t_1", "t_9"])
        self.assertEqual(self.path().read_bytes(), before)          # reading rewrites nothing

    def test_the_next_real_change_of_a_v1_file_writes_it_as_v2(self):
        self.path().parent.mkdir(parents=True)
        self.path().write_text(json.dumps({"id": "nt-7", "number": 7, "phase": "RUNNING", "branch": "b", "tasks": ["t_1"]}))
        self.board.write_text("{}")
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, s, step="verify")
        disk = self.on_disk()
        self.assertEqual((disk["schema"], disk["step"]["name"], len(disk["attempts"])), (2, "verify", 1))
        self.assertEqual(disk["attempts"][0]["state"], "unknown")

    # ---- a new run

    def test_start_stores_the_identity_the_first_attempt_and_the_agent_step(self):
        self.start()
        disk = self.on_disk()
        self.assertEqual((disk["schema"], disk["run_id"], disk["kind"], disk["project"], disk["card"], disk["branch"],
                          disk["parent_run"]), (2, "nt-7", "card", "p", 7, "feat/nt-7/make-x-fast", None))
        [attempt] = disk["attempts"]
        self.assertEqual((attempt["attempt"], attempt["role"], attempt["board_task"], attempt["state"],
                          attempt["pr_head"], attempt["outcome"], attempt["ended_at"]),
                         (1, "worker", "t_1", "running", None, None, None))
        self.assertTrue(attempt["started_at"])
        self.assertEqual(disk["step"]["name"], "agent:worker")
        self.assertTrue(disk["step"]["since"])
        self.assertEqual(disk["tasks"], ["t_1"])

    def test_the_identity_cannot_change_on_a_later_write(self):
        s = self.start()
        with self.assertRaisesRegex(kanban_run.KanbanError, "branch"):
            kanban_run.write(self.state_dir, s, branch="feat/other")
        self.assertEqual(self.on_disk()["branch"], "feat/nt-7/make-x-fast")

    def test_a_fix_run_is_stored_with_its_kind_and_pr(self):
        fix = FixPr("test_a_fix_run_keeps_the_issue_and_the_final_target_of_the_run_it_fixes")
        fix.setUp()
        self.addCleanup(fix.doCleanups)
        s = fix.start_fix()
        disk = json.loads((fix.state_dir / "kanban" / f"{s['id']}.json").read_text())
        self.assertEqual((disk["kind"], disk["pr_number"], disk["pr"]["number"], disk["pr"]["url"], disk["branch"]),
                         ("fix", 9, 9, "https://pr/9", "feat/nt-7/x"))
        self.assertEqual((disk["attempts"][0]["role"], disk["step"]["name"]), ("worker", "agent:worker"))

    # ---- attempts

    def test_a_failed_project_check_appends_an_attempt_and_keeps_the_first(self):
        s = self.start()
        self.work(s, ok=False)
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        disk = self.on_disk()
        first, second = disk["attempts"]
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.assertEqual((first["board_task"], first["state"], first["pr_head"]), ("t_1", "changes", head))
        self.assertIn("project check failed", first["outcome"])
        self.assertTrue(first["ended_at"])
        self.assertEqual((second["attempt"], second["board_task"], second["state"], second["role"], second["ended_at"]),
                         (2, "t_2", "running", "worker", None))
        self.assertEqual(disk["step"]["name"], "agent:worker")
        self.assertEqual(disk["tasks"], ["t_1", "t_2"])

    # ---- the step

    def test_the_step_is_written_before_the_project_check_and_after_it(self):
        s = self.start()
        self.work(s)
        self.board_set("t_1", "done")
        seen = []
        real = kanban_run.shell
        def spy(command, cwd, timeout=1800):
            seen.append(self.on_disk()["step"]["name"])
            return real(command, cwd, timeout)
        kanban_run.shell = spy
        self.addCleanup(setattr, kanban_run, "shell", real)
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(seen, ["verify"])
        disk = self.on_disk()
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.assertEqual(disk["step"]["name"], "pr_open")
        self.assertEqual((disk["pr"]["number"], disk["pr"]["head"], disk["pr"]["url"]), (1, head, "https://pr/1"))
        self.assertEqual((disk["attempts"][0]["state"], disk["attempts"][0]["pr_head"]), ("done", head))

    def test_the_step_between_the_check_and_the_pr_is_open_pr(self):
        s = self.start()
        self.work(s)
        self.board_set("t_1", "done")
        def gate(project, action, subject, **kw):
            self.assertEqual(self.on_disk()["step"]["name"], "open_pr")
            return "wait"
        kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                           open_pr=self.open_pr, gate=gate)
        self.assertEqual(self.on_disk()["step"]["name"], "open_pr")

    def test_a_crash_between_two_step_writes_leaves_the_previous_step(self):
        s = self.start()
        before = self.on_disk()
        real = Path.replace
        def crash(self_, target):
            raise OSError("killed")
        Path.replace = crash
        try:
            with self.assertRaises(OSError):
                kanban_run.write(self.state_dir, s, step="verify")
        finally:
            Path.replace = real
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["step"]["name"], "agent:worker")
        self.assertEqual(s["step"]["name"], "agent:worker")          # the caller's record did not move either

    def test_an_open_pr_waits_for_the_merge_and_a_merged_one_ends_the_run(self):
        s = self.start()
        self.work(s)
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "PR_OPEN")
        info = {"state": "OPEN", "number": 1, "baseRefName": "master", "headRefOid": "abc", "isDraft": False,
                "mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED", "reviews": []}
        def sweep():
            return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                    self.sent.append, pr_view=lambda repo, url: info, latest_release=lambda p: "master")
        sweep()
        self.assertEqual(self.on_disk()["step"]["name"], "merge_wait")
        info["state"] = "MERGED"
        self.assertEqual(sweep(), {"nt-7": "MERGED"})
        self.assertEqual(self.on_disk()["step"]["name"], "run_end")

    def test_the_merge_is_preceded_by_the_merging_step(self):
        s = self.start()
        self.work(s)
        self.board_set("t_1", "done")
        self.deliver()
        info = {"state": "OPEN", "number": 1, "baseRefName": "master", "headRefOid": "abc", "isDraft": False,
                "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED", "reviews": []}
        steps = []
        def merge(repo, number, sha):
            steps.append(self.on_disk()["step"]["name"])
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         pr_view=lambda repo, url: info, latest_release=lambda p: "master", merge=merge)
        self.assertEqual(steps, ["merging"])

    # ---- the board's runs on one board task

    def runs(self, *rows):
        """Board runs as `hermes kanban show` gives them: (id, profile, outcome, started, ended)."""
        return [{"id": i, "profile": p, "outcome": o, "started_at": a, "ended_at": b, "summary": None}
                for i, p, o, a, b in rows]

    def test_a_review_round_on_one_board_task_is_one_attempt_per_board_run(self):
        s = self.start()
        self.work(s)
        runs = self.runs((11, "worker", "review_requested", 1000, 1100), (12, "reviewer", "changes_requested", 1100, 1200),
                         (13, "worker", "review_requested", 1200, 1300), (14, "reviewer", "completed", 1300, 1400))
        runs[2]["metadata"] = {"pr_text": "## What changed\n- X is cached now.\n\n## Checks\n- Tests passed."}
        runs[3]["metadata"] = {"verdict": "go"}
        self.board_set("t_1", "done", runs=runs)
        self.assertEqual(self.deliver(), "PR_OPEN")
        attempts = self.on_disk()["attempts"]
        self.assertEqual([(a["attempt"], a["role"], a["board_task"], a["board_run"]) for a in attempts],
                         [(1, "worker", "t_1", 11), (2, "reviewer", "t_1", 12), (3, "worker", "t_1", 13),
                          (4, "reviewer", "t_1", 14)])
        self.assertEqual([a["state"] for a in attempts], ["review", "changes", "done", "done"])
        self.assertEqual(attempts[1]["started_at"], "1970-01-01T00:18:20Z")
        self.assertEqual(attempts[1]["ended_at"], "1970-01-01T00:20:00Z")
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.assertEqual((attempts[2]["pr_head"], attempts[0]["pr_head"]), (head, None))   # the delivery settles the last worker

    def test_the_live_board_run_is_the_step_and_a_repeated_pass_writes_nothing(self):
        self.start()
        self.board_set("t_1", "running", runs=self.runs(
            (11, "worker", "review_requested", 1000, 1100), (12, "reviewer", None, 1200, None)))
        self.assertEqual(self.deliver(), "RUNNING")
        disk = self.on_disk()
        self.assertEqual([(a["role"], a["state"]) for a in disk["attempts"]], [("worker", "review"), ("reviewer", "running")])
        self.assertEqual((disk["step"]["name"], disk["step"]["since"]), ("agent:reviewer", "1970-01-01T00:20:00Z"))
        before = self.path().read_bytes()
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.path().read_bytes(), before)

    def test_a_board_run_after_a_block_on_the_same_task_is_a_new_attempt(self):
        self.start()
        self.board_set("t_1", "blocked", runs=self.runs((11, "worker", "blocked", 1000, 1100)))
        self.deliver()
        self.assertEqual([a["state"] for a in self.on_disk()["attempts"]], ["blocked"])
        self.board_set("t_1", "running", runs=self.runs((11, "worker", "blocked", 1000, 1100),
                                                         (12, "worker", None, 1200, None)))
        self.deliver()
        self.assertEqual([(a["board_run"], a["state"]) for a in self.on_disk()["attempts"]],
                         [(11, "blocked"), (12, "running")])

    def test_a_v1_attempt_takes_the_role_of_the_board_run_it_stands_for(self):
        self.path().parent.mkdir(parents=True)
        self.path().write_text(json.dumps({"id": "nt-7", "number": 7, "ref": "NT-7", "title": "T", "phase": "RUNNING",
                                           "worktree": str(self.dir), "branch": "b", "tasks": ["t_1"], "worker": "worker",
                                           "reviewer": "reviewer", "fixes": 0, "target": "master"}))
        self.board.write_text(json.dumps({"t_1": {"task": {"id": "t_1", "status": "running"}, "events": [], "runs": self.runs(
            (11, "worker", "review_requested", 1000, 1100), (12, "reviewer", None, 1200, None))}}))
        self.deliver()
        self.assertEqual([(a["board_task"], a["role"], a["board_run"]) for a in self.on_disk()["attempts"]],
                         [("t_1", "worker", 11), ("t_1", "reviewer", 12)])

    # ---- identity and the one write

    def test_a_null_identity_field_is_fixed_too(self):
        s = self.start()
        self.assertIsNone(s["parent_run"])
        for field in ("parent_run", "pr_number", "card"):
            with self.assertRaisesRegex(kanban_run.KanbanError, field):
                kanban_run.write(self.state_dir, s, **{field: 3 if field != "parent_run" else "nt-3"})
            s = kanban_run.load(self.state_dir, "nt-7")
        s["parent_run"] = "nt-3"
        with self.assertRaisesRegex(kanban_run.KanbanError, "parent_run"):
            kanban_run.write(self.state_dir, s)
        self.assertIsNone(self.on_disk()["parent_run"])

    def test_a_v1_file_fixes_what_it_said_and_takes_the_rest_once(self):
        self.path().parent.mkdir(parents=True)
        self.path().write_text(json.dumps({"id": "nt-7", "number": 7, "phase": "RUNNING", "branch": "b", "tasks": []}))
        s = kanban_run.load(self.state_dir, "nt-7")
        with self.assertRaisesRegex(kanban_run.KanbanError, "branch"):
            kanban_run.write(self.state_dir, s, branch="other")
        kanban_run.write(self.state_dir, s, project="p")
        self.assertEqual((self.on_disk()["project"], self.on_disk()["branch"]), ("p", "b"))

    def test_nothing_stores_a_run_but_the_one_write(self):
        import ast
        core = Path(kanban_run.__file__).parent
        found = []
        for source in sorted(core.glob("*.py")):
            tree = ast.parse(source.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
                    owner = getattr(node.func.value, "id", None) if isinstance(node.func, ast.Attribute) else None
                    if name == "save" and (owner == "kanban_run" or (source.name == "kanban_run.py" and owner is None)):
                        found.append(f"{source.name}:{node.lineno}")
        self.assertEqual(len(found), 1, found)         # the atomic save inside `write`

    # ---- a sync run

    def test_the_head_of_an_open_pr_follows_the_forge_in_the_sweep(self):
        s = self.start()
        self.work(s)
        self.board_set("t_1", "done")
        self.deliver()
        head = self.on_disk()["pr"]["head"]
        info = {"state": "OPEN", "number": 1, "baseRefName": "master", "headRefOid": "f" * 40, "isDraft": False,
                "mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED", "reviews": []}
        kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                         pr_view=lambda repo, url: info, latest_release=lambda p: "master")
        pr = self.on_disk()["pr"]
        self.assertNotEqual(head, "f" * 40)
        self.assertEqual((pr["head"], pr["number"], pr["url"]), ("f" * 40, 1, "https://pr/1"))


class StoredStandRoute(unittest.TestCase):
    """A route to a role that holds a stand, stored in the file of a run that ends no card (a sync or a fix run)."""
    setUp = KanbanRun.setUp
    calls = KanbanRun.calls
    shipped_roles = KanbanRun.shipped_roles

    def stored(self, kind="sync", **route):
        s = {**kanban_run.identity(self.project, kind, run_id="nt-sync96", branch="feat/nt-7/x", pr_number=9),
             "id": "nt-sync96", "phase": "RUNNING", "tasks": ["t_0"], "routed": ["t_0"], **route}
        kanban_run.save(self.state_dir, s)
        return s

    def follow(self):
        """One pass of `follow_route` on the stored file as it is, with no clean-up of the load before it."""
        with mock.patch.object(kanban_run, "upgrade", side_effect=lambda record, *a, **k: record):
            stored = json.loads((self.state_dir / "kanban" / "nt-sync96.json").read_text())
            result = kanban_run.follow_route(self.project, self.state_dir, stored, None, self.pick, self.sent.append,
                                             FakeTracker())
        return result, stored

    def created(self):
        return [c for c in self.calls() if c[:2] == ["kanban", "create"]] if self.log.exists() else []

    def test_an_owed_start_of_a_stand_role_in_a_sync_run_is_replaced_by_delivery(self):
        self.shipped_roles()
        self.stored(route_start={"role": "qa", "stage": "before", "source": "t_0", "findings": []})
        result, after = self.follow()
        self.assertEqual((result, after.get("route_start"), self.created()), (False, None, []))

    def test_a_waiting_stand_role_in_a_fix_run_is_replaced_by_delivery(self):
        self.shipped_roles()
        self.stored("fix", route_wait={"role": "qa", "task": "stand:qa:abc", "source": "t_0", "origin": "t_0",
                                       "findings": [], "stand": {"head": "abc", "stage": "before"}})
        result, after = self.follow()
        self.assertEqual((result, after.get("route_wait"), self.stand.calls), (False, None, []))

    def test_a_card_run_with_the_same_owed_start_still_starts_the_stand_role(self):
        self.shipped_roles()
        self.stored("card", route_start={"role": "qa", "stage": "before", "source": "t_0", "findings": [],
                                         "head": "abc"})
        with mock.patch.object(kanban_run, "start_route", return_value=True) as start:
            self.follow()
        self.assertEqual(start.call_count, 1)

    def file(self):
        return json.loads((self.state_dir / "kanban" / "nt-sync96.json").read_text())

    def test_loading_a_run_file_clears_a_stored_stand_route_once_and_keeps_it_cleared(self):
        self.shipped_roles()
        self.stored(route_start={"role": "qa", "stage": "before", "source": "t_0", "findings": []},
                    route_wait={"role": "qa", "task": "x", "stand": {"head": "a", "stage": "before"}})
        first = kanban_run.load(self.state_dir, "nt-sync96", self.project)
        self.assertEqual((first.get("route_start"), first.get("route_wait")), (None, None))
        self.assertEqual(len(first["history"]), 1)
        stored = self.file()
        self.assertEqual((stored.get("route_start"), stored.get("route_wait"), len(stored["history"])), (None, None, 1))
        second = kanban_run.load(self.state_dir, "nt-sync96", self.project)     # no write in between
        self.assertEqual((second, self.file()), (first, stored))

    def test_loading_leaves_the_stand_route_of_a_card_run_and_other_routes_of_a_sync_run(self):
        self.shipped_roles()
        card = {"role": "qa", "stage": "before", "source": "t_0", "findings": []}
        self.stored("card", route_start=card)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-sync96", self.project)["route_start"], card)
        worker = {"role": "worker", "source": "t_0", "findings": []}
        self.stored(route_start=worker)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-sync96", self.project)["route_start"], worker)

    def graph_with(self, **stand):
        """The shipped graph with the stand flag of the named roles set."""
        graph = role_data.shipped()[role_data.DEFAULT_PRESET]
        roles = {name: replace(role, stand=stand.get(name, role.stand)) for name, role in graph.roles.items()}
        self.project = replace(self.project, roles=replace(graph, roles=roles))

    def test_a_role_named_qa_that_holds_no_stand_in_the_projects_graph_keeps_its_route(self):
        self.shipped_roles()
        self.graph_with(qa=False)
        route = {"role": "qa", "stage": "before", "source": "t_0", "findings": []}
        self.stored(route_start=route)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-sync96", self.project)["route_start"], route)
        self.assertNotIn("history", self.file())

    def test_a_custom_role_that_holds_a_stand_is_cleared_on_load(self):
        self.shipped_roles()
        self.graph_with(worker=True)
        self.stored(route_start={"role": "worker", "source": "t_0", "findings": []})
        self.assertIsNone(kanban_run.load(self.state_dir, "nt-sync96", self.project)["route_start"])
        self.assertIsNone(self.file()["route_start"])

    def test_kanban_show_clears_the_stored_stand_route_in_the_file(self):
        from types import SimpleNamespace
        from singlepane import cli
        self.shipped_roles()
        self.stored(route_start={"role": "qa", "stage": "before", "source": "t_0", "findings": []})
        args = SimpleNamespace(command="kanban", action="show", run="nt-sync96", config=None)
        with mock.patch.object(cli, "notifier"), mock.patch.object(cli, "controls_path"), \
                mock.patch.object(cli, "kanban_project", return_value=self.project), \
                mock.patch.object(cli, "state_dir_of", return_value=self.state_dir), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.run_kanban_command(args, None), 0)
        self.assertIsNone(json.loads(out.getvalue())["route_start"])
        self.assertEqual((self.file()["route_start"], len(self.file()["history"])), (None, 1))

    def stand_route(self):
        return {"role": "qa", "stage": "before", "source": "t_0", "findings": []}

    def assert_cleared_once(self):
        self.assertEqual((self.file()["route_start"], len(self.file()["history"])), (None, 1))

    def test_accept_clears_the_stored_stand_route_once(self):
        self.shipped_roles()
        self.stored(route_start=self.stand_route())
        head = "a" * 40
        kanban_run.accept_head(self.state_dir, "nt-sync96", head, self.project)
        self.assert_cleared_once()
        kanban_run.accept_head(self.state_dir, "nt-sync96", head, self.project)      # a second accept, no write between
        self.assert_cleared_once()
        self.assertEqual(len(self.file()["decisions"]), 2)

    def test_a_base_merge_clears_the_stored_stand_route_of_each_run_of_the_branch_once(self):
        self.shipped_roles()
        self.stored(route_start=self.stand_route())
        record = {"commit": "c" * 40, "parents": ["p1", "b1"], "conflicts": False, "regenerated": False,
                  "base": "master", "base_head": "b1", "at": "2026-12-03T10:00:00Z"}
        for _ in range(2):
            kanban_run.store_base_merge(self.state_dir, "feat/nt-7/x", record, self.project)
            self.assert_cleared_once()

    def other_project(self, *, qa_stand):
        """A second project on the same repository (so the same state directory) whose `qa` holds a stand or not."""
        graph = self.project.roles
        return replace(self.project, name="other",
                       roles=replace(graph, roles={**graph.roles, "qa": replace(graph.roles["qa"], stand=qa_stand)}))

    def base_merge_record(self):
        return {"commit": "c" * 40, "parents": ["p1", "b1"], "conflicts": False, "regenerated": False,
                "base": "master", "base_head": "b1", "at": "2026-12-03T10:00:00Z"}

    def test_a_project_without_a_stand_on_qa_leaves_the_route_of_a_run_of_another_project_alone(self):
        self.shipped_roles()
        route = self.stand_route()
        self.stored(route_start=route)                      # the run of `self.project`, where qa holds a stand
        other = self.other_project(qa_stand=False)
        self.assertEqual(kanban_run.load(self.state_dir, "nt-sync96", other)["route_start"], route)
        kanban_run.accept_head(self.state_dir, "nt-sync96", "a" * 40, other)
        kanban_run.store_base_merge(self.state_dir, "feat/nt-7/x", self.base_merge_record(), other)
        self.assertEqual((self.file()["route_start"], "history" in self.file()), (route, False))

    def test_a_base_merge_of_a_project_with_a_stand_leaves_the_plain_qa_route_of_another_project_alone(self):
        self.shipped_roles()
        route = self.stand_route()
        plain = self.other_project(qa_stand=False)
        kanban_run.save(self.state_dir, {
            **kanban_run.identity(plain, "sync", run_id="nt-sync96", branch="feat/nt-7/x", pr_number=9),
            "id": "nt-sync96", "phase": "RUNNING", "tasks": ["t_0"], "routed": ["t_0"], "route_start": route})
        kanban_run.store_base_merge(self.state_dir, "feat/nt-7/x", self.base_merge_record(), self.project)   # stand here
        self.assertEqual((self.file()["route_start"], "history" in self.file()), (route, False))

    def test_a_run_of_an_unknown_owner_is_not_judged_by_any_graph(self):
        self.shipped_roles()
        route = self.stand_route()
        self.stored(route_start=route)
        stored = self.file()
        del stored["project"]                               # a schema 1 file: `upgrade` sets the owner to None
        (self.state_dir / "kanban" / "nt-sync96.json").write_text(json.dumps(stored))
        self.assertEqual(kanban_run.load(self.state_dir, "nt-sync96", self.project)["route_start"], route)
        kanban_run.store_base_merge(self.state_dir, "feat/nt-7/x", self.base_merge_record(), self.project)
        self.assertEqual(("history" in self.file(), self.file()["route_start"]), (False, route))

    def stored_schema_1(self, **route):
        """A schema 1 file of a sync run: no `schema`, no `project`, no `attempts`."""
        s = {"id": "nt-sync96", "kind": "sync", "card": None, "branch": "feat/nt-7/x", "pr_number": 9, "phase": "RUNNING",
             "tasks": ["t_0"], "routed": ["t_0"], "run_id": "nt-sync96", **route}
        (self.state_dir / "kanban").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "kanban" / "nt-sync96.json").write_text(json.dumps(s))

    def test_a_schema_1_run_with_an_owed_stand_start_is_replaced_by_delivery_when_followed(self):
        self.shipped_roles()
        self.stored_schema_1(route_start={"role": "qa", "stage": "before", "source": "t_0", "findings": []})
        result, after = self.follow()
        self.assertNotIn("project", after)
        self.assertEqual((result, after.get("route_start"), self.created()), (False, None, []))

    def test_a_schema_1_run_with_a_waiting_stand_role_is_replaced_by_delivery_when_followed(self):
        self.shipped_roles()
        self.stored_schema_1(route_wait={"role": "qa", "task": "stand:qa:abc", "source": "t_0", "origin": "t_0",
                                         "findings": [], "stand": {"head": "abc", "stage": "before"}})
        result, after = self.follow()
        self.assertNotIn("project", after)
        self.assertEqual((result, after.get("route_wait"), self.stand.calls), (False, None, []))


if __name__ == "__main__":
    unittest.main()
