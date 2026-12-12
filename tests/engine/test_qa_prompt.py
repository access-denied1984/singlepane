"""The `{qa}` part of a role's prompt, the settings `walk.*` and the result `no scenario` (run.py, C4, C5)."""
from vataga import shipped
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.engine import run, settings
from vataga.engine.ports import Epic, Task
from tests.engine import test_run as base

BODY = "## QA\nScenario: body walk\n  Given a calculator\n  When 2 is raised to 3\n  Then it shows 8\n"
FEATURE = """Feature: power
  @{tag} @live
  Scenario: {name}
    Given a calculator
    Then it shows {name}
"""


def load(tmp_path, text=""):
    (tmp_path / "engine.toml").write_text('[skills]\nadapter = "none"\n' + text)
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def feature(folder, path, tag, name):
    file = Path(folder) / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(FEATURE.format(tag=tag, name=name))


def context(tmp_path, text="", subject=None, workflow="task", entries=(), tags=("pr_checks",), pr=12, head="abc123"):
    """What the `{qa}` part reads of a step's context."""
    flow = SimpleNamespace(name=workflow, tags=lambda step: frozenset(tags) if step == "checks" else frozenset())
    return SimpleNamespace(loaded=load(tmp_path, text), engine=SimpleNamespace(repository="demo"), flow=flow, entries=list(entries),
                           subject=subject or Task(7, "t", "open", None, "u", BODY), branch="feat/x",
                           facts=SimpleNamespace(head=head, pr=pr))


def part(ctx, role="reviewer", folder=None):
    return run.check_text(ctx, role, run.check_selection(ctx, role, folder or ctx.loaded.files[settings.MACHINE].parent))


ROLE = '[roles.reviewer]\ncheck = "walk"\ntail_lines = 40\n'
LISTED = ROLE + '[walk]\n'


def test_shipped_settings(tmp_path):
    loaded = load(tmp_path)
    assert loaded.value("roles.qa.check") == "walk" and loaded.value("roles.qa.tail_lines") == 40
    assert loaded.value("roles.reviewer.check") is None
    assert loaded.value("walk.subject_tags.task") == "@task-{number}"
    assert loaded.value("walk.subject_tags.epic") == "@epic-{number}"
    assert loaded.value("walk.live_tag") == "@live"
    assert loaded.value("walk.feature_paths") == ["product/**/*.feature"]
    assert loaded.value("walk.preview_url") == ""


@pytest.mark.parametrize("text", ['[walk]\npreview_url = "https://{number}.test"\n',
                                  '[walk.subject_tags]\ntask = "@task-{id}"\n',
                                  '[repositories.demo.walk]\npreview_url = "https://{pr"\n'])
def test_a_template_with_an_unknown_field_is_refused(tmp_path, text):
    with pytest.raises(settings.SettingsError, match="walk"):
        load(tmp_path, text)


def test_role_without_a_check_gets_empty_qa_part(tmp_path):
    ctx = context(tmp_path, LISTED)
    assert run.check_selection(ctx, "worker", tmp_path) is None
    assert run.check_text(ctx, "worker", None) == ""


def test_listed_role_gets_scenarios_checks_preview(tmp_path):
    tail = "\n".join(f"line {i}" for i in range(1, 101))
    command = {"step": "checks", "result": "failed", "head": "abc123", "data": {"command": "make test", "tail": tail}}
    other = {"step": "checks", "result": "passed", "head": "old"}
    text = LISTED + 'preview_url = "https://pr-{pr}.test/{branch}/{head}"\n'
    found = part(context(tmp_path, text, entries=[command, other]))
    assert "Scenario: body walk" in found and "Then it shows 8" in found and "When 2 is raised to 3" in found
    assert "failed" in found and "make test" in found
    assert "line 61\n" in found and "line 100" in found and "line 60\n" not in found
    assert "https://pr-12.test/feat/x/abc123" in found

    host = {"step": "checks", "result": "passed", "head": "abc123"}
    found = part(context(tmp_path, text, entries=[command, host]))
    assert "Checks of this head: passed" in found and "make test" not in found and "line 100" not in found


def test_listed_role_gets_no_format_text_from_the_engine(tmp_path):
    found = part(context(tmp_path, LISTED))
    assert '"scenarios": [' not in found and "It is valid when" not in found       # the walk format is in roles/qa.md
    assert run.check_text(context(tmp_path, LISTED), "worker", None) == ""


def test_checks_of_another_head_are_not_shown(tmp_path):
    other = {"step": "checks", "result": "passed", "head": "old"}
    assert "Checks of this head: none recorded" in part(context(tmp_path, LISTED, entries=[other]))


def test_no_preview_text_when_template_empty(tmp_path):
    assert "Preview: no preview" in part(context(tmp_path, LISTED))


def test_no_preview_when_a_field_of_the_template_has_no_value(tmp_path):
    assert "Preview: no preview" in part(context(tmp_path, LISTED + 'preview_url = "https://pr-{pr}.test"\n', pr=None))


def test_a_repository_overrides_the_table(tmp_path):
    ctx = context(tmp_path, ROLE + '[repositories.demo.walk]\npreview_url = "https://own.test"\n')
    assert "https://own.test" in part(ctx)


def test_feature_paths_glob_read_from_worktree(tmp_path):
    work = tmp_path / "work"
    feature(work, "product/a/b/power.feature", "task-7", "deep")
    feature(work, "product/top.feature", "task-7", "top")
    feature(work, "product/other.feature", "task-8", "foreign")
    feature(work, "elsewhere/x.feature", "task-7", "unlisted")
    found = part(context(tmp_path, LISTED), folder=work)
    assert "Scenario: deep" in found and "Scenario: top" in found
    assert "foreign" not in found and "unlisted" not in found


def test_a_feature_file_outside_the_worktree_is_not_read(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    feature(tmp_path, "outside/x.feature", "task-7", "outside")
    ctx = context(tmp_path, LISTED + 'feature_paths = ["../outside/*.feature"]\n')
    selection = run.check_selection(ctx, "reviewer", work)
    assert [s.name for s in selection.scenarios] == ["body walk"]
    assert any("../outside/*.feature" in error for error in selection.errors)


def test_a_feature_file_that_cannot_be_read_is_an_error(tmp_path):
    file = tmp_path / "work" / "product" / "bad.feature"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"\xff\xfe\x00")
    selection = run.check_selection(context(tmp_path, LISTED), "reviewer", tmp_path / "work")
    assert any("product/bad.feature" in error for error in selection.errors)


def test_subject_tag_uses_epic_template_for_epic(tmp_path):
    work = tmp_path / "work"
    feature(work, "product/e.feature", "epic-5", "of-epic")
    feature(work, "product/t.feature", "task-5", "of-task")
    ctx = context(tmp_path, LISTED, subject=Epic("5", "e", "open", None, "u", ""), workflow="epic")
    assert [s.name for s in run.check_selection(ctx, "reviewer", work).scenarios] == ["of-epic"]


def reviewer_run(tmp_path, body):
    """The task workflow up to the reviewer, which has `check = "walk"`; the task's body is `body`."""
    world = base.World(tmp_path)
    agent = base.Agent(world, base.SCRIPT)

    class Tracker(base.Tracker):
        def task(self, number):
            return Task(number, "calc: add power", "open", self.w.status, "https://t/7", body)

    found = run.Engine(load(tmp_path, LISTED), base.REPOSITORY, Tracker(world), base.Host(world), base.Git(world), agent,
                       state=tmp_path / "state", choose=base.PICK)
    for _ in range(12):
        outcome = base.engine_step(found)
        if outcome.decision.name == "reviewer":
            return outcome, agent
    raise AssertionError("the reviewer never ran")


@pytest.mark.parametrize("body, expected", [("the body", "no scenario found"),
                                            ("## QA\nScenario: x\n  Given y\n", "has no Then step")])
def test_no_scenario_result_without_agent_start(tmp_path, body, expected):
    outcome, agent = reviewer_run(tmp_path, body)
    assert outcome.result == "no scenario"
    assert [entry["role"] for entry in agent.started] == ["worker"]
    entry = [e for e in base.journal(tmp_path).read() if e.get("step") == "reviewer"][-1]
    assert entry["result"] == "no scenario" and expected in entry["data"]["errors"][0]


def test_the_listed_role_is_started_with_the_part(tmp_path):
    outcome, agent = reviewer_run(tmp_path, BODY)
    assert outcome.result == "started"
    worker, reviewer = agent.started
    assert "Scenarios to walk:" in reviewer["prompt"] and "# from body\nScenario: body walk" in reviewer["prompt"]
    assert "Scenarios to walk:" not in worker["prompt"] and "Preview:" not in worker["prompt"]


def test_a_feature_path_that_glob_refuses_is_an_error(tmp_path):
    (tmp_path / "work").mkdir()
    selection = run.check_selection(context(tmp_path, LISTED + 'feature_paths = ["."]\n'), "reviewer", tmp_path / "work")
    assert any(error.startswith(".: ") for error in selection.errors)
    assert [s.name for s in selection.scenarios] == ["body walk"]


def test_role_prompt_contains_repository_languages(tmp_path):
    outcome, agent = reviewer_run(tmp_path, BODY)
    assert outcome.result == "started"
    for started in agent.started:
        assert (
            "Write code, code comments and repository documentation in English; commit messages in English; "
            "tracker text (tasks, their comments, tasks you create) in English; "
            "pull request titles, bodies and review replies in English; questions and answers to the owner in English.\n"
        ) in started["prompt"]
