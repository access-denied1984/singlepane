"""A workflow works on a registry entry (`WORKS_ON`) and finds work through a source (`SOURCES`); who uses a branch (C9, C13).

The fakes are those of test_run.py; a second workflow `x` works on the registry entry `probe`, which shares the task's branch.
"""
from vataga import shipped
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from vataga.engine import api_json, daemon, epics, inbox, ports, refs, run, settings
from vataga.engine.decisions import Wait
from vataga.engine.journal import Journal
from vataga.engine.works_on import SOURCES, WORKS_ON, QueueRead, Source, WorksOn
from tests.engine import schemes, test_run as base
from tests.engine.numbered import read_queue
from tests.engine.test_run import NUMBER, REPOSITORY, SCRIPT, TASK, label

PROBE = '[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = ["task", "x"]\n' + schemes.minimal(
    "x", prefix="x-", id_pattern="[0-9]+", works_on="probe", starts_from="probe list", start="worker", on_end="cleanup") + """
[workflows.x.nodes.worker]
kind = "role"
role = "worker"
passes = ["done"]
next = "owner yes on merge"

[workflows.x.nodes."owner yes on merge"]
kind = "ask"
options = ["yes"]
passes = ["yes"]
next = "done"
"""


class SharedGit(base.Git):
    """The task's Git plus what a workflow with no task needs: a worktree by branch, and its removal."""

    def worktree(self, branch, folder, start, **_):
        Path(self.w.tmp / "probe").mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.w.tmp / "probe")], check=True)
        return str(self.w.tmp / "probe")

    def remove(self, branch, folder):
        self.w.removed.append((branch, folder))


@pytest.fixture
def probe(monkeypatch):
    """The registry entry `probe`: a reference on the task's own branch (no task, no PR), its title and url from its id."""
    def facts(engine, ref, entries):
        branch = engine.tracker.w.branch
        return ports.Facts(task=None, head=engine.host.branch_head(branch), base="main", pr=None, checks="none", closed=False,
                           commit=engine.git.commit(branch), title=f"probe {ref.id}", url=f"https://p/{ref.id}")
    monkeypatch.setitem(WORKS_ON, "probe", WorksOn(facts, lambda engine, found: f"Probe {found.title}\n{found.url}",
                                                  lambda engine, found: engine.tracker.w.branch, lambda found: (found.head,)))
    monkeypatch.setitem(SOURCES, "probe list", Source("probe", lambda engine, workflow, since: []))


THREE_WORKERS = {"worker": [("done", {})] * 3, "reviewer": SCRIPT["reviewer"]}       # the task's two and one for the other reference


def world_of(tmp_path, script=None, running=0):
    folder = tmp_path / "machine"
    folder.mkdir()
    (folder / "engine.toml").write_text(PROBE)
    loaded = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    world = base.World(tmp_path)
    world.removed = []
    agent = base.Agent(world, script or SCRIPT, running)
    engine = run.Engine(loaded, REPOSITORY, base.Tracker(world), base.Host(world), SharedGit(world), agent,
                        state=tmp_path / "state", choose=base.PICK)
    return world, agent, engine, refs.parse(loaded, f"{REPOSITORY}#x-3")


def journal_of(engine, ref):
    return Journal(REPOSITORY, ref.name(), engine.state)


def drive(engine, ref, count):
    return [run.step(engine, ref) for _ in range(count)]


def test_the_task_entry_reads_todays_facts_plus_title_and_url(tmp_path):
    world, agent, engine = base.build(tmp_path, SCRIPT)
    found = WORKS_ON["task"].facts(engine, TASK, [])
    today = ports.read_facts(engine.tracker, engine.host, NUMBER, world.branch, None, engine.git, True, True, True)
    assert found == replace(today, title="calc: add power", url="https://t/7")
    assert WORKS_ON["task"].branch(engine, found) == world.branch


def test_the_prompt_of_a_task_is_todays_text_without_format_notes(tmp_path):
    world, agent, engine = base.build(tmp_path, SCRIPT)
    ctx = run.Ctx(engine, TASK, base.journal(tmp_path), [], WORKS_ON["task"].facts(engine, TASK, []))
    prompt = run.role_prompt(ctx, "worker", "/f")
    assert prompt.endswith(
        "\n\nYou are run by the vataga engine, not by a board: where the instructions above speak of boards, cards or\n"
        "metadata, the task and the answer below are what count.\n\nTask #7: calc: add power\nhttps://t/7\nthe body\n\n"
        "Your folder is /f, on the branch feat/sp-7/calc-add-power; the base is origin/main. Commit your work in the folder; "
        "do not push it and do not touch the tracker.\n"
        "Write code, code comments and repository documentation in English; commit messages in English; "
        "tracker text (tasks, their comments, tasks you create) in English; "
        "pull request titles, bodies and review replies in English; questions and answers to the owner in English.\n\n"
        "When you have finished, write the file .vataga/result.json in the "
        'folder (create .vataga/) with exactly\n{"verdict": "<one of: done, split, ask_owner>", "data": {...}} and nothing '
        'else in it. Never commit that file.')


def test_the_fingerprint_of_a_task_is_todays_tuple(tmp_path):
    world, agent, engine = base.build(tmp_path, SCRIPT)
    found = WORKS_ON["task"].facts(engine, TASK, [])
    assert WORKS_ON["task"].fingerprint(found) == (
        "open", "ready", found.head, found.pr, found.checks, found.base_ahead, found.conflict, found.base, found.wanted, found.blocked)


def test_the_tracker_queue_finds_the_tasks_in_the_order_of_the_queue(tmp_path):
    world, agent, engine = base.build(tmp_path, SCRIPT)

    class Queue(base.Tracker):
        def queue_candidates(self): return [self.task(5), self.task(9), self.task(3)]
        def epic_tasks(self, number): return [4, 2] if number == 9 else []
        def blockers(self, number): return [4] if number == 2 else []

    engine.tracker = Queue(world)
    found = SOURCES["tracker queue"].find(engine, "task", None, read_queue(engine.tracker))
    assert [ref.id for ref, version in found] == ["3", "4", "2", "5"]
    assert all(ref.workflow == "task" and ref.repository == REPOSITORY and ref.name() == ref.id for ref, version in found)
    assert SOURCES["tracker queue"].yields == "task"


def test_found_unchanged(tmp_path):
    """The references, groups, marks and tasks of `Found` as they were before the queue came from the tree."""
    world, agent, engine = base.build(tmp_path, SCRIPT)

    class Queue(base.Tracker):
        def queue_candidates(self): return [self.task(5), self.task(9), self.task(3)]
        def epic_tasks(self, number): return [4, 2] if number == 9 else []
        def blockers(self, number): return [4] if number == 2 else []

    engine.tracker = Queue(world)
    found = SOURCES["tracker queue"].find(engine, "task", None, read_queue(engine.tracker))
    assert [(ref.text(), version) for ref, version in found] == [("demo#3", "|open|ready"), ("demo#4", ""), ("demo#2", ""), ("demo#5", "|open|ready")]
    assert found.groups == {"demo#9": ["demo#4", "demo#2"]} and found.marks == {"demo#9": ("9", "")}
    assert found.tasks == {"demo#5": engine.tracker.task(5), "demo#3": engine.tracker.task(3)}
    assert [(ref.text(), v) for ref, v in SOURCES["epics"].find(engine, "task", None, read_queue(engine.tracker))] == []   # no epic workflow: `epic_branch` is off


def test_a_source_that_yields_what_the_workflow_does_not_work_on_is_a_settings_error(tmp_path, probe):
    folder = tmp_path / "machine"
    folder.mkdir()
    (folder / "engine.toml").write_text(PROBE.replace('starts_from = "probe list"', 'starts_from = "tracker queue"'))
    with pytest.raises(settings.SettingsError, match="starts_from.*tracker queue.*yields.*task.*probe"):
        settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)


def test_a_registry_name_that_does_not_exist_is_a_settings_error(tmp_path, probe):
    folder = tmp_path / "machine"
    folder.mkdir()
    (folder / "engine.toml").write_text(PROBE.replace('works_on = "probe"', 'works_on = "nothing"'))
    with pytest.raises(settings.SettingsError, match="works_on.*nothing"):
        settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)


def test_a_reference_waits_while_another_on_its_branch_has_a_role_started_and_unfinished(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path, running=5)
    drive(engine, TASK, 4)                                          # take task, branch, merge base, worker started
    assert [e["run"] for e in journal_of(engine, TASK).read() if "run" in e] == ["taken"]
    assert run.branch_users(engine, world.branch) == [TASK]
    outcome = run.step(engine, other)
    assert outcome.decision == Wait("branch busy: demo#7") and agent.started[0]["role"] == "worker" and len(agent.started) == 1
    assert journal_of(engine, other).read() == []


def test_the_branch_is_free_again_when_the_round_ends_or_waits_on_an_ask(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path, THREE_WORKERS)
    drive(engine, TASK, 15)
    assert run.step(engine, TASK).decision == Wait("owner yes on merge")           # A waits on the owner
    assert run.branch_users(engine, world.branch) == [] and run.worktree_keepers(engine, world.branch) == [TASK]
    assert label(run.step(engine, other)) == ("worker", "started")                  # B takes the branch
    assert run.branch_users(engine, world.branch) == [other]


def test_two_references_starting_at_once_on_a_free_branch_start_one_role(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path)
    drive(engine, TASK, 3)
    results, barrier = [], threading.Barrier(2)

    def go(ref):
        barrier.wait()
        results.append(run.step(engine, ref))

    threads = [threading.Thread(target=go, args=(ref,)) for ref in (TASK, other)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    busy = [r for r in results if isinstance(r.decision, Wait) and r.decision.step.startswith("branch busy: ")]
    assert len(busy) == 1 and len(agent.started) == 1


def test_a_reference_waits_while_the_round_of_another_runs_its_reviewer(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path)
    drive(engine, TASK, 7)                                           # ... worker done, push, reviewer started
    assert label(run.step(engine, TASK))[0] == "reviewer"
    assert run.step(engine, other).decision == Wait("branch busy: demo#7")


def test_an_answered_reference_waits_for_the_branch_then_runs_what_the_other_changed_again(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path, {"worker": [("done", {})] * 3, "reviewer": [("go", {})]})
    drive(engine, TASK, 10)                                          # worker, push, reviewer, checks, open PR
    assert run.step(engine, TASK).decision == Wait("owner yes on merge")
    assert label(run.step(engine, other)) == ("worker", "started")   # B runs on the branch while A waits
    head = world.remote[world.branch]
    journal_of(engine, TASK).append({"step": "owner yes on merge", "result": "yes", "head": head, "source": "owner"})
    assert run.step(engine, TASK).decision == Wait("branch busy: demo#x-3")        # A is answered: B still holds the branch
    assert label(run.step(engine, other)) == ("worker", "done")
    assert run.step(engine, other).decision == Wait("owner yes on merge")           # B waits on its ask: released
    assert label(run.step(engine, TASK)) == ("push", "ok")                          # A takes it and redoes `push`: B's commit is new
    assert [e["run"] for e in journal_of(engine, TASK).read() if "run" in e][-3:] == ["taken", "released", "taken"]


def test_the_cleanup_of_a_reference_keeps_the_worktree_another_still_uses(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path, THREE_WORKERS)
    drive(engine, TASK, 15)
    assert run.step(engine, TASK).decision == Wait("owner yes on merge")           # A waits on the owner: the branch is free
    assert label(run.step(engine, other)) == ("worker", "started")
    assert label(run.step(engine, other)) == ("worker", "done")
    assert run.step(engine, other).decision == Wait("owner yes on merge")           # B: a commit, unpushed, waiting on its ask
    world.closed = True
    assert run.step(engine, TASK).decision.reason == "task closed"
    cleanup = [e for e in journal_of(engine, TASK).read() if e.get("step") == "cleanup"]
    assert [(e["result"], e["data"]) for e in cleanup] == [("kept", {"kept_for": ["demo#x-3"]})]
    assert world.cleanups == 0 and world.removed == []
    run.step(engine, TASK)
    assert len([e for e in journal_of(engine, TASK).read() if e.get("step") == "cleanup"]) == 1      # once per round
    journal_of(engine, other).append({"step": "owner yes on merge", "result": "yes", "head": None, "source": "owner"})
    assert run.step(engine, other).decision.reason == "done"
    assert world.removed == [(world.branch, "x-3")]                                 # the last keeper removes it


def test_a_reference_without_before_writes_no_pr_body(tmp_path, probe, monkeypatch):
    world, agent, engine, other = world_of(tmp_path)
    assert WORKS_ON["task"].before is not None and WORKS_ON["probe"].before is None
    plain = WORKS_ON["probe"]
    monkeypatch.setitem(WORKS_ON, "probe", replace(plain, facts=lambda e, r, entries: replace(plain.facts(e, r, entries), pr=12)))
    world.pr_number = 12
    run.step(engine, other)
    assert world.edits == []


def test_the_inbox_and_the_api_list_a_reference_by_the_title_of_its_facts(tmp_path, probe):
    world, agent, engine, other = world_of(tmp_path)
    journal_of(engine, other).append({"asked": "owner yes on merge", "options": {}, "head": None, "commit": "c0", "source": "engine"})
    [item] = inbox.listing(engine.state, lambda repository: engine)
    assert (item.reference, item.title, item.workflow, item.id, item.number) == ("demo#x-3", "probe 3", "x", "3", None)
    [shown] = api_json.items(engine.state, lambda repository: engine)
    assert shown["ref"] == "demo#x-3" and shown["title"] == "probe 3" and shown["qid"] == "demo#x-3@0"
    inbox.answer_qid(engine, "demo#x-3@0", "yes")
    assert journal_of(engine, other).read()[-1]["result"] == "yes"
    assert inbox.listing(engine.state, lambda repository: engine) == []


class CountingGit(base.Git):
    """The task's Git that answers `changed_paths` with what the real one printed for a branch changing a/x.js, and counts the calls."""

    def changed_paths(self, base, head):
        self.w.diffs.append((base, head))
        return ["a/x.js"]


def read_with(tmp_path, monkeypatch, reads):
    from vataga.engine import run
    world, agent, engine = base.build(tmp_path, SCRIPT)
    world.diffs = []
    engine.git = CountingGit(world)
    real = run.workflow_of
    monkeypatch.setattr(run, "workflow_of", lambda e, r: type("F", (), {"__getattr__": lambda s, n: getattr(real(e, r), n),
                                                                          "reads": lambda s, fact: fact in reads})())
    return world, WORKS_ON["task"].facts(engine, TASK, [])


def test_not_read_when_no_expression_names_touched(tmp_path, monkeypatch):
    world, found = read_with(tmp_path, monkeypatch, ())
    assert world.diffs == [] and found.changed_paths == ()


def test_read_when_flow_reads_touched(tmp_path, monkeypatch):
    world, found = read_with(tmp_path, monkeypatch, ("touched",))
    assert len(world.diffs) == 1 and found.changed_paths == ("a/x.js",)


# ---- the source `epics` and the workflow key `needs_epic_branch` (C12)

NO_BRANCH = schemes.minimal("closing", prefix="epic-", id_pattern="[1-9][0-9]*", works_on="epic", starts_from="epics", needs_epic_branch=False)


def epics_found(tmp_path, monkeypatch, workflow, epic_branch, delivered=()):
    """What the source `epics` yields for `workflow` from a queue of a task, the open epics 9 and 7 and the closed epic 8."""
    folder = tmp_path / "machine"
    folder.mkdir()
    (folder / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repository_defaults]\nepic_branch = {str(epic_branch).lower()}\n' + NO_BRANCH)
    world, agent, engine = base.build(tmp_path, SCRIPT)
    engine.loaded = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    monkeypatch.setattr(epics, "epic_delivered", lambda engine, epic, chosen, local: epic in delivered)
    entries = [ports.QueueEntry("task", task=engine.tracker.task(NUMBER))]
    entries += [ports.QueueEntry("epic", epic=ports.Epic(number, f"epic {number}", state, None)) for number, state in (("9", "open"), ("8", "closed"), ("7", "open"))]
    return [ref.text() for ref, _ in SOURCES["epics"].find(engine, workflow, None, QueueRead(None, entries))]


@pytest.mark.parametrize("workflow", ["epic", "epic local"])
def test_branch_epic_workflow_unchanged_when_epic_branch_on(tmp_path, monkeypatch, workflow):
    assert epics_found(tmp_path, monkeypatch, workflow, True, delivered=("7",)) == [f"{REPOSITORY}#epic-9", f"{REPOSITORY}#epic-8"]


@pytest.mark.parametrize("epic_branch", [False, True])
def test_no_branch_workflow_yields_open_epics(tmp_path, monkeypatch, epic_branch):
    assert epics_found(tmp_path, monkeypatch, "closing", epic_branch, delivered=("7",)) == [f"{REPOSITORY}#epic-9", f"{REPOSITORY}#epic-7"]


@pytest.mark.parametrize("workflow", ["epic", "epic local"])
def test_epic_branch_off_yields_nothing_for_branch_workflow(tmp_path, monkeypatch, workflow):
    assert epics_found(tmp_path, monkeypatch, workflow, False) == []
