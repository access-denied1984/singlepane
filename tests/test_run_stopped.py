from types import SimpleNamespace
from singlepane.settings import workflow

import pytest

from singlepane import cli
from singlepane.core import blocked_hook, kanban_run, language, local_delivery


def run(tasks=None):
    return {"id": "R-1", "ref": "R.1", "title": "Title", "worker": "worker", "tasks": ["t_1"] if tasks is None else tasks}


def project(**messages):
    return SimpleNamespace(name="p", messages=messages, language={"owner": "en"}, tracker="forgejo", workflow=workflow.build())


def test_wake_payload(monkeypatch):
    posts = []
    monkeypatch.setattr(blocked_hook, "post_wake", posts.append)
    blocked_hook.wake_stopped(run(["old", "new"]), "reason")
    assert posts == [{"event_type": blocked_hook.EVENT, "profile": "worker", "extra": {
        "task_id": "new", "kind": "run_stopped", "reason": "reason", "assignee": "worker", "run_id": "R-1"}}]


@pytest.mark.parametrize("failure", ["missing", "post"])
def test_stop_falls_back_to_owner(tmp_path, monkeypatch, failure):
    commands = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: commands.append(argv) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(blocked_hook, "post_wake", lambda body: (_ for _ in ()).throw(OSError("post failed")))
    p = project()
    notify = cli.owner_in(cli.notifier(SimpleNamespace(language={"owner": "en"}, owner_channel="desktop", projects={})), p)
    s = run([] if failure == "missing" else None)
    local_delivery.stop(tmp_path, s, notify, "refused", "reason", project=p, wake_stopped=blocked_hook.wake_stopped)
    assert len(commands) == 1 and "sort out R-1" in commands[0][3]
    assert ("board task" if failure == "missing" else "post failed") in commands[0][3]


def test_stop_posts_without_notifying_owner(tmp_path, monkeypatch):
    commands, posts = [], []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: commands.append(argv) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(blocked_hook, "post_wake", posts.append)
    p = project()
    notify = cli.owner_in(cli.notifier(SimpleNamespace(language={"owner": "en"}, owner_channel="desktop", projects={})), p)
    local_delivery.stop(tmp_path, run(), notify, "refused", "reason", project=p, wake_stopped=blocked_hook.wake_stopped)
    assert not commands and posts[0]["extra"]["kind"] == "run_stopped"
    assert "reason" in posts[0]["extra"]["reason"]


def test_owner_override_does_not_post(tmp_path):
    seen, posts = [], []
    p = project(ld_stop="owner")
    local_delivery.stop(tmp_path, run(), seen.append, "refused", "reason", project=p, wake_stopped=lambda *args: posts.append(args))
    assert not posts and seen[0].key == "ask_hermes"


def test_info_override_does_not_post(tmp_path):
    seen, posts = [], []
    p = project(ld_stop="info")
    local_delivery.stop(tmp_path, run(), seen.append, "refused", "reason", project=p, wake_stopped=lambda *args: posts.append(args))
    assert not posts and seen[0].key == "ld_stop"


def test_sweep_passes_wake_to_delivery(tmp_path, monkeypatch):
    p = project()
    p.repo, p.delivery = tmp_path, "local"
    s = run()
    s["phase"] = "RUNNING"
    kanban_run.save(tmp_path, s)
    seen = []
    monkeypatch.setattr(kanban_run, "board_task", lambda task: {"task": {"status": "done"}})
    monkeypatch.setattr(kanban_run, "deliver", lambda *args, **kwargs: seen.append(kwargs) or "RUNNING")
    wake = lambda *args: None
    kanban_run.sweep([p], lambda repo: tmp_path, lambda p: None, lambda x: None, wake_stopped=wake)
    assert seen[0]["wake_stopped"] is wake


def test_direct_deliver_passes_wake(tmp_path, monkeypatch):
    p = project()
    p.repo = tmp_path
    monkeypatch.setattr(cli, "kanban_project", lambda *args: p)
    monkeypatch.setattr(cli, "acting_project", lambda *args, **kw: None)
    monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path)
    monkeypatch.setattr(cli, "tracker_for", lambda p: None)
    seen = []
    kanban_run.save(tmp_path, {**run(), "phase": "RUNNING"})
    monkeypatch.setattr(kanban_run, "deliver", lambda *args, **kwargs: seen.append(kwargs) or "RUNNING")
    args = SimpleNamespace(action="deliver", run="R-1", config=tmp_path / "machine.toml")
    machine = SimpleNamespace(language={"owner": "en"}, owner_channel="desktop", projects={}, event_workers=1)
    assert cli.run_kanban_command(args, machine) == 0
    assert seen[0]["wake_stopped"] is blocked_hook.wake_stopped


def test_delivery_routes_a_real_stop(tmp_path, monkeypatch):
    p = project()
    p.delivery = "local"
    s = run()
    s.update(phase="RUNNING", worktree=str(tmp_path), base="base", target="main")
    kanban_run.save(tmp_path, s)
    monkeypatch.setattr(kanban_run, "board_task", lambda task: {"task": {"status": "done"}})
    monkeypatch.setattr(kanban_run, "move_out_of_git", lambda *args: None)
    monkeypatch.setattr(kanban_run.item_gate, "enforce", lambda *args, **kwargs: None)
    monkeypatch.setattr(kanban_run, "git", lambda path, *args: "" if args[0] == "status" else "1")
    monkeypatch.setattr(local_delivery, "merged_in", lambda *args: None)
    monkeypatch.setattr(local_delivery, "precheck", lambda project, state, run, tracker, notify, head:
                        local_delivery.stop(state, run, notify, "refused", "reason"))
    p.repo = tmp_path
    posts, owner = [], []
    assert kanban_run.deliver(p, tmp_path, "R-1", None, owner.append,
                              wake_stopped=lambda run, reason: posts.append((run["id"], reason))) == "WAITING_OWNER"
    assert posts and posts[0][0] == "R-1" and "reason" in posts[0][1]
    assert not owner
