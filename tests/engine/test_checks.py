"""The registry of result checks (checks.py): a role names its check in its settings, the engine calls the registry only."""
import types

import pytest

from singlepane.engine import checks, run, settings
from singlepane.engine.ports import Task
from tests.engine import test_live_check as live_check
from tests.engine import test_qa_prompt as prompt
from tests.engine import test_run as base

ROLE = '[roles.reviewer]\ncheck = "even"\ntail_lines = 7\n'


def even_check():
    """A check of its own: the report's `data.n` must be even; it does not start when the task has no body."""
    return types.SimpleNamespace(
        NAME="even", NONE="nothing to do", INVALID="odd answer", TEMPLATES={"url": {"n"}},
        select=lambda ctx, role, folder: [line for line in (ctx.subject.body or "").splitlines() if line],
        refusal=lambda ctx, selection: [] if selection else ["the body is empty"],
        prompt=lambda ctx, selection, last, tail: f"\nCHECK-PART {len(selection)} tail={tail}\n",
        record=lambda selection, mask: {"lines": len(selection)},
        problems=lambda verdict, data, record: [] if data.get("n", 1) % 2 == 0 else [f"{data['n']} is odd"])


@pytest.fixture
def even(monkeypatch):
    monkeypatch.setitem(checks.CHECKS, "even", even_check())


def started(tmp_path, body, answer):
    world = base.World(tmp_path)
    agent = live_check.EnvAgent(world, {"worker": [("done", {})], "reviewer": [("go", answer)]})

    class Tracker(base.Tracker):
        def task(self, number):
            return Task(number, "t", "open", self.w.status, "https://t/7", body)

    engine = run.Engine(prompt.load(tmp_path, ROLE), base.REPOSITORY, Tracker(world), base.Host(world),
                        base.Git(world), agent, state=tmp_path / "state", choose=base.PICK)
    for _ in range(14):
        outcome = base.engine_step(engine)
        if outcome.decision.name == "reviewer" and outcome.result != "started":
            return outcome, agent, [e for e in base.journal(tmp_path).read() if e.get("step") == "reviewer"][-1]
    raise AssertionError("the reviewer never ended")


def test_the_shipped_registry_names_the_walk_check_for_qa_only(tmp_path):
    loaded = prompt.load(tmp_path)
    assert set(checks.CHECKS) == {"walk", "cards"}
    assert [r for r in loaded.names("roles") if loaded.value(f"roles.{r}.check")] == ["qa", "architect"]


def test_a_role_with_a_check_that_is_not_in_the_registry_is_refused(tmp_path):
    with pytest.raises(settings.SettingsError, match="no result check"):
        prompt.load(tmp_path, '[roles.reviewer]\ncheck = "nope"\n')


def test_a_role_with_its_own_check_gets_its_prompt_part_and_a_valid_report(even, tmp_path):
    outcome, agent, entry = started(tmp_path, "a\nb", {"n": 2})
    assert "CHECK-PART 2 tail=7" in agent.started[1]["prompt"] and "CHECK-PART" not in agent.started[0]["prompt"]
    assert entry["result"] == "go"


def test_a_report_the_check_refuses_ends_with_the_words_of_the_check(even, tmp_path):
    outcome, agent, entry = started(tmp_path, "a", {"n": 3})
    assert outcome.result == "odd answer" and entry["data"] == {"problems": ["3 is odd"]}


def test_a_check_that_refuses_the_start_gives_its_own_word(even, tmp_path):
    outcome, agent, entry = started(tmp_path, "", {"n": 2})
    assert outcome.result == "nothing to do" and entry["data"] == {"errors": ["the body is empty"]}
    assert [e["role"] for e in agent.started] == ["worker"]
