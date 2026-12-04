#!/usr/bin/env python3
"""The end of a run (merged, declined, removed): the project's `on_run_end` commands, then the worktree's processes;
and the cleanup of a card the tracker confirmed deleted (core/run_end.py, core/orphans.py)."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kanban_run as base  # noqa: E402
import test_run_events as events_base  # noqa: E402
from singlepane.core import events, kanban_run, run_end  # noqa: E402
from singlepane.core.items import Store  # noqa: E402
from singlepane.settings import config, workflow  # noqa: E402

git = base.git


def alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


class RunEndCase(events_base.RunEventCase):
    def setUp(self):
        super().setUp()
        self.log_file = self.dir / "run-end.log"

    def configure(self, *, on_run_end=(), timeout=120, retries=3, orphans="remove", on_unsafe="owner"):
        document = workflow.build(project={"limits": {"run_end": {"timeout": timeout, "retries": retries}},
                                           "reconcile": {"orphans": orphans}, "orphans": {"on_unsafe": on_unsafe}},
                                  project_name="p")
        self.project = replace(self.project, on_run_end=tuple(on_run_end), workflow=document)
        return self.project

    def command_log(self):
        return self.log_file.read_text().splitlines() if self.log_file.exists() else []

    def logging_command(self):
        return f"echo ran >> {self.log_file}"

    def child_in(self, s):
        """An Nx-like daemon: a process whose cwd is inside the worktree."""
        proc = subprocess.Popen(["sleep", "300"], cwd=s["worktree"])
        self.addCleanup(lambda: (proc.poll() is None) and proc.kill())
        return proc

    def end(self, s, phase="MERGED"):
        kanban_run.write(self.state_dir, s, phase=phase, step="run_end")

    def reconcile(self, run="nt-7"):
        record = events.event("reconcile", "reconcile.subject", "p", f"run:{run}", {"generation": time.time_ns()}, run=run)
        self.handlers().table()["reconcile.subject"](record)
        return kanban_run.load(self.state_dir, run)

    def deleted(self, number=7, **kw):
        record = events.event("poll", "card.deleted", "p", f"card:{number}", {"number": number, "updated": "u"})
        self.handlers(pick=lambda taken, role=None: "orch", **kw).table()["card.deleted"](record)
        return kanban_run.load(self.state_dir, "nt-7")

    def items(self):
        try:
            return Store(self.state_dir).read("run:nt-7")["items"]
        except KeyError:
            return []

    def archived(self):
        return [c for c in self.calls() if c[:2] == ["kanban", "archive"]]


class RunEnd(RunEndCase):
    def test_a_merged_run_runs_its_end_commands_once_and_its_child_process_is_gone(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        child = self.child_in(s)
        self.end(s)
        done = self.reconcile()
        self.assertEqual(self.command_log(), ["ran"])
        self.assertIsNotNone(child.wait(timeout=10))
        self.assertEqual(done["run_end"]["state"], "done")
        self.reconcile()
        self.assertEqual(self.command_log(), ["ran"])          # a repeat of the event does not run them again

    def test_a_declined_run_ends_the_same_way(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        child = self.child_in(s)
        self.end(s, "DECLINED")
        self.reconcile()
        self.assertEqual(self.command_log(), ["ran"])
        self.assertIsNotNone(child.wait(timeout=10))

    def test_a_declined_run_is_reconciled_until_its_end_is_done(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        self.end(s, "DECLINED")
        again = lambda: [e for e in events.read(self.state_dir)[0] if e["kind"] == "reconcile.subject"]
        from singlepane.core import run_events
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, generation="g1")
        self.assertEqual(len(again()), 1)
        self.reconcile()
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, generation="g2")
        self.assertEqual(len(again()), 1)                       # done: a declined run is over again

    def test_a_run_that_is_not_over_runs_nothing(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        child = self.child_in(s)
        self.reconcile()
        self.assertEqual(self.command_log(), [])
        self.assertIsNone(child.poll())

    def test_a_run_waiting_for_the_roles_after_the_merge_ends_when_they_are_done(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        kanban_run.write(self.state_dir, s, phase="MERGED", step="run_end", after_merge={"index": 0, "base": "master"})
        self.assertNotIn("run_end", self.reconcile())
        self.assertEqual(self.command_log(), [])

    def test_without_commands_the_processes_are_stopped_all_the_same(self):
        self.configure()
        s = self.start()
        child = self.child_in(s)
        self.end(s)
        self.assertEqual(self.reconcile()["run_end"]["state"], "done")
        self.assertIsNotNone(child.wait(timeout=10))

    def test_a_failed_command_is_recorded_the_processes_are_stopped_and_the_stage_is_retried(self):
        self.configure(on_run_end=[f"{self.logging_command()}; echo boom >&2; exit 3"], retries=3)
        s = self.start()
        child = self.child_in(s)
        self.end(s)
        first = self.reconcile()
        self.assertIsNotNone(child.wait(timeout=10))
        self.assertEqual((first["run_end"]["state"], first["run_end"]["failures"]), ("started", 1))
        self.assertIn("exit 3", first["run_end"]["error"])
        self.assertIn("boom", first["run_end"]["error"])
        self.reconcile()
        self.assertEqual(self.command_log(), ["ran", "ran"])         # the next reconcile tries again

    def test_after_the_retries_the_failed_end_goes_to_the_owner_and_is_not_tried_again(self):
        self.configure(on_run_end=["exit 3", self.logging_command()], retries=2)
        s = self.start()
        self.end(s)
        self.reconcile()
        self.assertEqual(self.items(), [])
        last = self.reconcile()
        self.assertEqual((last["run_end"]["state"], last["run_end"]["failures"], last["run_end"]["failed"]),
                         ("done", 2, True))
        self.assertEqual([i["id"] for i in self.items() if i["status"] == "open"], ["orphan:nt-7"])
        self.reconcile()
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(self.command_log(), [])                  # the command after the failing one never ran

    def test_a_command_over_the_timeout_is_stopped_with_the_process_it_left(self):
        pidfile = self.dir / "left.pid"
        self.configure(on_run_end=[f"sleep 300 & echo $! > {pidfile}; wait"], timeout=1, retries=2)
        s = self.start()
        self.end(s)
        first = self.reconcile()
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 10
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(pid))
        self.assertEqual((first["run_end"]["state"], first["run_end"]["failures"]), ("started", 1))
        self.assertIn("timed out", first["run_end"]["error"])
        last = self.reconcile()
        self.assertEqual((last["run_end"]["state"], last["run_end"]["failed"]), ("done", True))
        self.assertEqual(len(self.items()), 1)

    def test_a_restart_after_the_commands_goes_on_with_the_processes(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        child = self.child_in(s)
        kanban_run.write(self.state_dir, s, phase="MERGED", step="run_end", run_end={"state": "commands_done", "failures": 0})
        self.assertEqual(self.reconcile()["run_end"]["state"], "done")
        self.assertEqual(self.command_log(), [])                  # the commands were done before the restart
        self.assertIsNotNone(child.wait(timeout=10))

    def test_a_restart_in_the_commands_runs_them_again(self):
        self.configure(on_run_end=[self.logging_command()])
        s = self.start()
        kanban_run.write(self.state_dir, s, phase="MERGED", step="run_end", run_end={"state": "started", "failures": 0})
        self.assertEqual(self.reconcile()["run_end"]["state"], "done")
        self.assertEqual(self.command_log(), ["ran"])           # at least once

    def test_a_run_that_goes_back_to_work_loses_its_end_record(self):
        self.configure()
        s = self.start()
        self.end(s)
        self.assertIn("run_end", self.reconcile())
        kanban_run.write(self.state_dir, s, phase="RUNNING")
        self.assertNotIn("run_end", kanban_run.load(self.state_dir, "nt-7"))


class OrphanCleanup(RunEndCase):
    def clean_run(self, **settings):
        self.configure(**settings)
        s = self.start_clean()
        self.board_set("t_1", "done")
        return s

    def start_clean(self):
        return kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")

    def branch_exists(self, s):
        return bool(git(self.repo, "branch", "--list", s["branch"]))

    def test_a_clean_orphan_is_removed_stage_by_stage(self):
        s = self.clean_run(on_run_end=[self.logging_command()])
        child = self.child_in(s)
        done = self.deleted()
        self.assertFalse(Path(s["worktree"]).exists())
        self.assertFalse(self.branch_exists(s))
        self.assertEqual(self.archived(), [["kanban", "archive", "t_1"]])
        self.assertEqual(self.command_log(), ["ran"])
        self.assertIsNotNone(child.wait(timeout=10))
        self.assertEqual(done["cleanup"]["done"], ["archive_board", "run_end", "remove_worktree", "delete_branch"])
        self.assertEqual(done["phase"], "REMOVED")
        self.assertEqual(self.items(), [])

    def test_a_removed_run_is_not_reconciled_again(self):
        self.clean_run()
        self.deleted()
        from singlepane.core import run_events
        run_events.enqueue_reconcile([self.project], lambda repo: self.state_dir, generation="g")
        self.assertEqual([e for e in events.read(self.state_dir)[0] if e["kind"] == "reconcile.subject"], [])

    def test_a_repeat_of_the_event_does_nothing_more(self):
        self.clean_run(on_run_end=[self.logging_command()])
        self.deleted()
        self.deleted()
        self.assertEqual(self.command_log(), ["ran"])
        self.assertEqual(len(self.archived()), 1)

    def test_a_pushed_branch_whose_remote_ref_is_kept_is_removed(self):
        s = self.clean_run()
        self.work(s)
        git(s["worktree"], "push", "-q", "origin", s["branch"])
        self.deleted()
        self.assertFalse(self.branch_exists(s))

    def test_a_branch_merged_into_the_target_is_removed(self):
        s = self.clean_run()
        self.work(s)
        git(self.repo, *base.ID, "merge", "-q", "--ff-only", s["branch"])
        self.deleted()
        self.assertFalse(self.branch_exists(s))

    def test_a_branch_with_commits_on_no_remote_is_kept_and_routed(self):
        s = self.clean_run()
        self.work(s)
        done = self.deleted()
        self.assertTrue(self.branch_exists(s))
        self.assertTrue(Path(s["worktree"]).exists())
        self.assertEqual(self.archived(), [])
        self.assertIn("unpushed", json.dumps(done["orphan"]))
        self.assertEqual([i["id"] for i in self.items()], ["orphan:nt-7"])

    def test_pushed_commits_that_no_kept_ref_reaches_keep_the_branch(self):
        s = self.clean_run()
        self.work(s)
        git(s["worktree"], "push", "-q", "origin", s["branch"])
        git(s["worktree"], "push", "-q", "origin", "--delete", s["branch"])      # the remote ref is gone
        done = self.deleted()
        self.assertTrue(self.branch_exists(s))
        self.assertIn("not reachable", json.dumps(done["orphan"]))
        self.assertEqual(len(self.items()), 1)

    def test_a_dirty_worktree_is_kept_and_routed(self):
        s = self.clean_run()
        (Path(s["worktree"]) / "scratch.txt").write_text("mine\\n")
        done = self.deleted()
        self.assertTrue((Path(s["worktree"]) / "scratch.txt").exists())
        self.assertTrue(self.branch_exists(s))
        self.assertEqual(self.archived(), [])
        self.assertEqual((done["orphan"]["state"], done["orphan"]["target"]), ("routed", "owner"))
        self.assertIn("dirty", json.dumps(done["orphan"]))
        self.assertEqual(len(self.items()), 1)
        self.deleted()
        self.assertEqual(len(self.items()), 1)                    # one item, not one per repeat

    def test_an_active_board_task_keeps_everything(self):
        s = self.clean_run()
        self.board_set("t_1", "running")
        done = self.deleted()
        self.assertTrue(Path(s["worktree"]).exists())
        self.assertIn("board task", json.dumps(done["orphan"]))

    def test_a_dependent_run_keeps_everything(self):
        s = self.clean_run()
        other = dict(base.json.loads((self.state_dir / "kanban" / "nt-7.json").read_text()))
        other.update(id="nt-8", parent_run="nt-7", parent="nt-7", card=8, phase="RUNNING", ref="NT-8")
        (self.state_dir / "kanban" / "nt-8.json").write_text(json.dumps(other))
        done = self.deleted()
        self.assertTrue(Path(s["worktree"]).exists())
        self.assertIn("depends on this run", json.dumps(done["orphan"]))

    def test_the_setting_ask_routes_without_deleting(self):
        s = self.clean_run(orphans="ask")
        done = self.deleted()
        self.assertTrue(Path(s["worktree"]).exists())
        self.assertTrue(self.branch_exists(s))
        self.assertEqual(done["orphan"]["state"], "routed")
        self.assertEqual(len(self.items()), 1)

    def test_on_unsafe_orchestrator_routes_to_the_orchestrator(self):
        s = self.clean_run(on_unsafe="orchestrator")
        (Path(s["worktree"]) / "scratch.txt").write_text("mine\\n")
        done = self.deleted()
        creates = [c for c in self.calls() if c[:2] == ["kanban", "create"] and "orch" in c]
        self.assertEqual(len(creates), 1)
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("dirty", body)
        self.assertEqual(done["orphan"]["target"], "orchestrator")
        self.assertEqual(self.items(), [])
        self.deleted()
        self.assertEqual(len([c for c in self.calls() if c[:2] == ["kanban", "create"] and "orch" in c]), 1)

    def test_the_orchestrator_task_of_an_orphan_carries_the_head_of_the_run(self):
        s = self.clean_run(on_unsafe="orchestrator")
        (Path(s["worktree"]) / "scratch.txt").write_text("mine\\n")
        self.deleted()
        [create] = [c for c in self.calls() if c[:2] == ["kanban", "create"] and "orch" in c]
        head = base.subprocess.run(["git", "-C", s["worktree"], "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(create[create.index("--idempotency-key") + 1], f"harness:{s['id']}:orphan:{head}")

    def test_an_unreadable_head_of_an_orphan_worktree_falls_back_to_the_base_sha(self):
        s = self.clean_run(on_unsafe="orchestrator")
        with mock.patch.object(kanban_run, "git", side_effect=subprocess.CalledProcessError(128, "git")):
            self.assertEqual(kanban_run.run_head(s), s["base_sha"])

    def test_a_partial_cleanup_goes_on_from_the_first_missing_stage(self):
        s = self.clean_run(on_run_end=[self.logging_command()])
        kanban_run.write(self.state_dir, s, cleanup={"done": ["archive_board", "run_end"]},
                         run_end={"state": "done", "failures": 0})
        done = self.deleted()
        self.assertEqual(self.archived(), [])
        self.assertEqual(self.command_log(), [])
        self.assertFalse(Path(s["worktree"]).exists())
        self.assertFalse(self.branch_exists(s))
        self.assertEqual(done["cleanup"]["done"], ["archive_board", "run_end", "remove_worktree", "delete_branch"])

    def test_a_failing_end_command_holds_the_cleanup_until_it_is_given_up(self):
        s = self.clean_run(on_run_end=["exit 1"], retries=2)
        self.deleted()
        self.assertTrue(Path(s["worktree"]).exists())            # the end did not succeed: nothing after it ran
        self.assertEqual(self.items(), [])
        self.reconcile()                                           # the reconcile pass goes on with the cleanup
        self.assertTrue(Path(s["worktree"]).exists())
        self.assertTrue(self.branch_exists(s))
        self.assertEqual([i["id"] for i in self.items()], ["orphan:nt-7"])

    def test_the_reconcile_pass_finishes_a_cleanup_that_waited_for_the_end(self):
        s = self.clean_run(on_run_end=[self.logging_command()])
        kanban_run.write(self.state_dir, s, cleanup={"done": ["archive_board"]},
                         run_end={"state": "started", "failures": 1, "error": "exit 1"})
        done = self.reconcile()
        self.assertEqual(done["phase"], "REMOVED")
        self.assertFalse(Path(s["worktree"]).exists())
        self.assertFalse(self.branch_exists(s))

    def test_a_card_with_no_run_changes_nothing(self):
        self.configure()
        self.handlers().table()["card.deleted"](events.event("poll", "card.deleted", "p", "card:9", {"number": 9}))


class Settings(unittest.TestCase):
    def test_the_defaults(self):
        document = workflow.build()
        self.assertEqual((document.limits.run_end.timeout, document.limits.run_end.retries), (120, 3))
        self.assertEqual((document.reconcile.orphans, document.orphans.on_unsafe), ("ask", "owner"))

    def test_wrong_values_stop_the_load(self):
        for table in ({"reconcile": {"orphans": "delete"}}, {"orphans": {"on_unsafe": "nobody"}},
                      {"limits": {"run_end": {"timeout": 0}}}, {"limits": {"run_end": {"retries": 0}}}):
            with self.assertRaises(workflow.WorkflowError):
                workflow.build(project=table, project_name="p")

    def test_on_run_end_is_a_list_of_commands(self):
        self.assertEqual(config.Project(name="p", repo="r", key="k").on_run_end, ())
        self.assertEqual(config.command_list("p", "on_run_end", ["a", "b"]), ("a", "b"))
        for bad in ("a", [1], [""], {"a": 1}):
            with self.assertRaises(config.ConfigError):
                config.command_list("p", "on_run_end", bad)


if __name__ == "__main__":
    unittest.main()


def test_a_run_with_no_worktree_on_disk_owes_no_end(tmp_path):
    assert not run_end.pending({"phase": "DECLINED"})                          # no worktree recorded: "" is not the cwd
    assert not run_end.pending({"phase": "DECLINED", "worktree": str(tmp_path / "gone")})
    assert run_end.pending({"phase": "DECLINED", "worktree": str(tmp_path)})
    assert run_end.run_commands(None, "") is None
