"""Retro events from the board hook and the outbox retry triggers (design §4 and §8, acceptance 19 and 21).

`board-done` records `review_round` for a finished review task. A stuck outbox is delivered by each trigger on its
own: the gateway start (the gateway hook `gateway_hooks/harness-outbox`), `harness hook network-up` and
`harness kanban start`. The hooks run as real `harness hook` processes with their own HOME; `hermes kanban show`
is a stand-in executable (`HARNESS_HERMES`) that prints the JSON the real `hermes kanban show <id> --json` printed
(keys task, latest_summary, parents, children, comments, events, runs; event kinds `review_requested`,
`changes_requested`, `completed`; run fields profile and outcome).
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from conftest import SHARED_REPO

ROOT = Path(__file__).resolve().parent.parent.parent
HARNESS = [sys.executable, "-m", "agent_harness"]
GATEWAY_HANDLER = ROOT / "gateway_hooks" / "harness-outbox" / "handler.py"

REVIEWED = {"task": {"id": "t_1", "title": "HAR-1 A card", "assignee": "claude-personal"},
            "events": [{"kind": "created"}, {"kind": "review_requested", "run_id": 1},
                       {"kind": "changes_requested", "run_id": 2}, {"kind": "review_requested", "run_id": 3},
                       {"kind": "completed", "run_id": 4}],
            "runs": [{"id": 1, "profile": "claude-personal", "outcome": "review_requested"},
                     {"id": 2, "profile": "codex", "outcome": "changes_requested"},
                     {"id": 3, "profile": "claude-personal", "outcome": "review_requested"},
                     {"id": 4, "profile": "codex", "outcome": "completed"}]}
UNREVIEWED = {"task": {"id": "t_2", "title": "A plain task"},
              "events": [{"kind": "created"}, {"kind": "completed", "run_id": 1}],
              "runs": [{"id": 1, "profile": "claude-personal", "outcome": "completed"}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="retro-triggers-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.home = self.base / "home"
        (self.home / ".config" / "agent-harness").mkdir(parents=True)
        self.data = self.base / "data"
        self.machine_file = self.home / ".config" / "agent-harness" / "machine.toml"
        self.env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.home),
                    "HARNESS_CONFIG": str(SHARED_REPO), "HERMES_HOME": str(self.base / "hermes"),
                    "HARNESS_SWEEP": "true", "HARNESS_SWEEP_LOCK": str(self.base / "sweep.lock"),
                    "HARNESS_SWEEP_LOG": str(self.base / "sweep.log")}
        self.bind_store()

    def bind_store(self):
        self.machine_file.write_text(f'[retro]\ntype = "dir"\npath = "{self.data}"\n')

    def unbind_store(self):
        self.machine_file.write_text("")

    def hook(self, *args, payload=None, env=None):
        return subprocess.run([*HARNESS, "hook", *args], input=json.dumps(payload or {}), capture_output=True,
                              text=True, timeout=60, cwd=ROOT, env={**self.env, **(env or {})})

    def stored(self, kind, wait=False):
        """The rows of `kind`; with `wait`, after the detached recorder of `board-done` finished."""
        if wait:
            deadline = time.time() + 15
            while time.time() < deadline and not (self.data / f"{kind}.jsonl").exists():
                time.sleep(0.1)
        path = self.data / f"{kind}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def outbox(self):
        path = self.home / ".local" / "state" / "harness" / "outbox.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def stuck_event(self):
        """An event left in the outbox while the store is away."""
        self.unbind_store()
        done = self.hook("notify-done", "Claude", payload={"transcript_path": str(self.claude_journal())})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["url"] for r in self.outbox()], ["session:claude:u1"])
        self.bind_store()

    def claude_journal(self):
        path = self.base / "claude.jsonl"
        path.write_text(json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-11-25T10:00:00Z", "cwd": "/w",
                                    "message": {"role": "user", "content": "No, keep the old name."}}) + "\n")
        return path


class BoardDone(Base):
    def fake_hermes(self, shown):
        script = self.base / "hermes"
        script.write_text("#!/bin/sh\n[ \"$1 $2 $4\" = 'kanban show --json' ] || exit 3\n"
                          f"echo '{json.dumps(shown)}'\n")
        script.chmod(0o755)
        return {"HARNESS_HERMES": str(script)}

    def completed(self, task="t_1"):
        return {"hook_event_name": "kanban_task_completed", "profile": "codex",
                "extra": {"task_id": task, "assignee": "codex", "run_id": 4}}

    def test_board_done_hands_the_completion_to_a_detached_recorder_and_answers_at_once(self):
        done = self.hook("board-done", payload=self.completed(), env=self.fake_hermes(REVIEWED))
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "{}"), done.stderr)
        deadline = time.time() + 15
        while time.time() < deadline and not self.stored("review_round"):
            time.sleep(0.1)
        self.assertEqual([r["url"] for r in self.stored("review_round")], ["board:t_1"])

    def test_a_finished_review_task_records_one_review_round_row(self):
        done = self.hook("review-round", payload=self.completed(), env=self.fake_hermes(REVIEWED))
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = self.stored("review_round")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["source"], rows[0]["url"]), ("review_round", "board", "board:t_1"))
        self.assertEqual({k: rows[0]["payload"][k] for k in ("task", "title", "writer", "reviewer", "rounds",
                                                              "changes_requested")},
                         {"task": "t_1", "title": "HAR-1 A card", "writer": "claude-personal", "reviewer": "codex",
                          "rounds": 2, "changes_requested": 1})

    def test_the_same_completion_twice_leaves_one_row(self):
        for _ in range(2):
            self.hook("review-round", payload=self.completed(), env=self.fake_hermes(REVIEWED))
        self.assertEqual(len(self.stored("review_round")), 1)
        self.assertEqual(self.outbox(), [])

    def test_a_task_that_never_went_to_review_records_nothing(self):
        done = self.hook("review-round", payload=self.completed("t_2"), env=self.fake_hermes(UNREVIEWED))
        self.assertEqual((done.returncode, self.stored("review_round")), (0, []))

    def test_other_events_and_empty_payloads_record_nothing(self):
        env = self.fake_hermes(REVIEWED)
        for payload in ({}, {"hook_event_name": "kanban_task_blocked", "extra": {"task_id": "t_1"}},
                        {"hook_event_name": "kanban_task_completed", "extra": {}}):
            with self.subTest(payload=payload):
                done = self.hook("review-round", payload=payload, env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.stored("review_round"), [])

    def test_an_unreadable_board_does_not_fail_the_hook(self):
        done = self.hook("review-round", payload=self.completed(), env={"HARNESS_HERMES": "/nonexistent/hermes"})
        self.assertEqual((done.returncode, self.stored("review_round")), (0, []))

    def test_a_row_waits_in_the_outbox_while_the_store_is_away(self):
        self.unbind_store()
        done = self.hook("review-round", payload=self.completed(), env=self.fake_hermes(REVIEWED))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["url"] for r in self.outbox()], ["board:t_1"])
        self.bind_store()
        self.assertEqual(self.hook("network-up").returncode, 0)
        self.assertEqual([r["kind"] for r in self.stored("review_round")], ["review_round"])
        self.assertEqual(self.outbox(), [])


class UnavailableStore(Base):
    """A configured store that cannot be opened or read must not lose the event: it waits in the outbox."""

    def break_store(self):
        blocker = self.base / "blocker"
        blocker.write_text("a file where the store directory should be")
        self.machine_file.write_text(f'[retro]\ntype = "dir"\npath = "{blocker}/data"\n')

    def test_a_session_event_waits_in_the_outbox_when_the_store_cannot_be_opened(self):
        self.break_store()
        done = self.hook("notify-done", "Claude", payload={"transcript_path": str(self.claude_journal())})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["url"] for r in self.outbox()], ["session:claude:u1"])

    def test_a_review_round_waits_in_the_outbox_when_the_store_cannot_be_opened(self):
        self.break_store()
        done = BoardDone.fake_hermes(self, REVIEWED)
        out = self.hook("review-round", payload=BoardDone.completed(self), env=done)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([r["url"] for r in self.outbox()], ["board:t_1"])

    def test_a_store_that_cannot_be_read_still_takes_the_event_into_the_outbox(self):
        from agent_harness.client import owner_corrections
        store = mock.Mock()
        store.read.side_effect = OSError("mount gone")
        with mock.patch.object(owner_corrections, "resolve_store", return_value=store):
            self.assertEqual(owner_corrections.known_urls(), set())


class StalledBoard(Base):
    def test_the_sweep_starts_while_the_board_is_stalled(self):
        marker = self.base / "swept"
        script = self.base / "hermes"
        script.write_text("#!/bin/sh\nsleep 4\necho '{}'\n")
        script.chmod(0o755)
        env = {**self.env, "HARNESS_HERMES": str(script), "HARNESS_SWEEP": f"touch {marker}"}
        payload = {"hook_event_name": "kanban_task_completed", "extra": {"task_id": "t_1"}}
        proc = subprocess.Popen([*HARNESS, "hook", "board-done"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, cwd=ROOT, env=env)
        self.addCleanup(proc.kill)
        proc.stdin.write(json.dumps(payload))
        proc.stdin.close()
        deadline = time.time() + 3
        while time.time() < deadline and not marker.exists():
            time.sleep(0.1)
        self.assertTrue(marker.exists(), "the sweep waited for the board")
        self.addCleanup(lambda: [p.unlink() for p in [marker] if p.exists()])
        self.assertIsNotNone(proc.wait(timeout=2), "the hook waited for the board")


class OutboxTriggers(Base):
    """Acceptance 21: each trigger delivers a stuck event on its own."""

    def test_network_up_delivers_it(self):
        self.stuck_event()
        self.assertEqual(self.hook("network-up").returncode, 0)
        self.assertEqual([r["url"] for r in self.stored("owner_correction")], ["session:claude:u1"])
        self.assertEqual(self.outbox(), [])

    def test_the_gateway_start_delivers_it(self):
        self.stuck_event()
        spec = importlib.util.spec_from_file_location("harness_outbox_handler", GATEWAY_HANDLER)
        handler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handler)
        with mock.patch.dict(os.environ, {**self.env, "PYTHONPATH": str(ROOT)}, clear=True):
            handler.handle("gateway:startup", {"platforms": ["telegram"]})
            deadline = time.time() + 30
            while self.outbox() and time.time() < deadline:
                time.sleep(0.1)
        self.assertEqual([r["url"] for r in self.stored("owner_correction")], ["session:claude:u1"])
        self.assertEqual(self.outbox(), [])

    def test_the_gateway_hook_listens_to_the_startup_event_only(self):
        manifest = (GATEWAY_HANDLER.parent / "HOOK.yaml").read_text()
        self.assertIn("gateway:startup", manifest)
        self.assertEqual([line for line in manifest.splitlines() if line.strip().startswith("- ")],
                         ["  - gateway:startup"])

    def test_a_gateway_event_other_than_startup_does_nothing(self):
        spec = importlib.util.spec_from_file_location("harness_outbox_handler", GATEWAY_HANDLER)
        handler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handler)
        with mock.patch("subprocess.Popen") as popen:
            handler.handle("agent:end", {})
        popen.assert_not_called()


class CardStart(Base):
    """`harness kanban start` retries the outbox before it starts the card; a failing store never stops the start."""

    def run_start(self, machine, start):
        from agent_harness import cli
        args = SimpleNamespace(config=str(self.machine_file), action="start", project="acts", number=1, on=None,
                               on_pr="", worker="w", reviewer="r")
        run = {"id": "ACT-1", "phase": "RUNNING", "tasks": ["t"], "worktree": "w", "branch": "b"}
        out, err = StringIO(), StringIO()
        with mock.patch.object(cli.kanban_run, "start", start or mock.Mock(return_value=run)), \
                mock.patch.object(cli, "state_dir_of", return_value=Path("/state")), \
                mock.patch.object(cli, "tracker_for"), mock.patch.object(cli, "notifier", return_value=lambda t: None), \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(cli.events, "DEFAULT_OUTBOX", self.home / ".local" / "state" / "harness" / "outbox.jsonl"), \
                redirect_stdout(out), redirect_stderr(err):
            return cli.run_kanban_command(args, machine), out.getvalue(), err.getvalue()

    def machine(self, **retro):
        from agent_harness.settings import config
        acting = config.Project(name="acts", repo="/acts", key="ACT", delivery="pr")
        return config.Machine({}, {}, None, {"acts": acting}, retro=retro) if retro else \
            config.Machine({}, {}, None, {"acts": acting})

    def test_the_start_of_a_card_delivers_the_stuck_event(self):
        self.stuck_event()
        from agent_harness.retro import registry
        self.addCleanup(registry._store_registry.clear)
        code, out, err = self.run_start(self.machine(type="dir", path=str(self.data)), None)
        self.assertEqual(code, 0, err)
        self.assertEqual([r["url"] for r in self.stored("owner_correction")], ["session:claude:u1"])
        self.assertEqual(self.outbox(), [])

    def test_the_outbox_is_retried_before_the_card_starts(self):
        self.stuck_event()
        from agent_harness.retro import registry
        self.addCleanup(registry._store_registry.clear)
        seen = []
        start = mock.Mock(side_effect=lambda *a, **k: seen.append(len(self.outbox())) or
                          {"id": "ACT-1", "phase": "RUNNING", "tasks": ["t"], "worktree": "w", "branch": "b"})
        self.run_start(self.machine(type="dir", path=str(self.data)), start)
        self.assertEqual(seen, [0])

    def test_a_machine_without_a_store_still_starts_the_card(self):
        self.stuck_event()
        from agent_harness.retro import registry
        self.addCleanup(registry._store_registry.clear)
        code, out, err = self.run_start(self.machine(), None)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.outbox()), 1)

    def test_a_store_that_fails_does_not_stop_the_card(self):
        self.stuck_event()
        from agent_harness.retro import registry
        self.addCleanup(registry._store_registry.clear)
        with mock.patch("agent_harness.retro.events.flush", side_effect=OSError("store away")):
            code, out, err = self.run_start(self.machine(type="dir", path=str(self.data)), None)
        self.assertEqual(code, 0, err)
        self.assertIn("store away", err)


class GatewayHookInstall(unittest.TestCase):
    def test_install_links_the_gateway_hook_into_the_default_and_every_profile_hooks_dir(self):
        from agent_harness import cli
        base = Path(tempfile.mkdtemp(prefix="hook-link-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        (base / "profiles" / "p1").mkdir(parents=True)
        with mock.patch.multiple(cli, HERMES_HOOKS=base / "hooks", HERMES_PROFILES=base / "profiles"):
            self.assertEqual(cli.link_gateway_hooks(str(ROOT / "gateway_hooks")), 0)
        for link in (base / "hooks" / "harness-outbox", base / "profiles" / "p1" / "hooks" / "harness-outbox"):
            self.assertTrue(link.is_symlink(), link)
            self.assertTrue((link / "HOOK.yaml").is_file() and (link / "handler.py").is_file())


if __name__ == "__main__":
    unittest.main()
