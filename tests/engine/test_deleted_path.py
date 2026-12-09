"""The old decider is gone (task 47d): nothing in the engine or the tests reaches `decide`, `Workflow`, `STEPS` or `ENGINE_OWN`."""
import ast
from pathlib import Path

import pytest

from singlepane.engine import run

ROOT = Path(__file__).resolve().parents[2]
OLD_NAMES = {"Workflow", "STEPS", "ENGINE_OWN", "StepSpec"}
OWN_WORKFLOW = ("tests/test_after_merge.py", "tests/test_forgejo_card_writes.py", "tests/test_forgejo_workflow.py",
                "tests/test_public_guard_workflow.py", "tests/test_public_surface.py")      # the Forgejo adapter has a `Workflow` of its own
SKIPPED = ("tests/engine/golden/oracle/",)


def names_in(tree):
    """`(line, what)` of every import of the module `decide` and every use of an old name in `tree`."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.rpartition(".")[2] == "decide":
                found.append((node.lineno, f"import from {module}"))
            if module.rpartition(".")[2] in ("engine", "") and any(alias.name == "decide" for alias in node.names):
                found.append((node.lineno, "import of decide"))
            found += [(node.lineno, f"import {alias.name}") for alias in node.names if alias.name in OLD_NAMES]
        elif isinstance(node, ast.Import):
            found += [(node.lineno, f"import {alias.name}") for alias in node.names if alias.name.endswith(".decide")]
        elif isinstance(node, ast.Name) and node.id in OLD_NAMES:
            found.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute) and node.attr in OLD_NAMES:
            found.append((node.lineno, node.attr))
    return found


def scan(folder, skipped=()):
    skipped = tuple(skipped)
    found = []
    for path in sorted((ROOT / folder).rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if name == "tests/engine/test_deleted_path.py" or name.startswith(skipped):
            continue
        found += [f"{name}:{line}: {what}" for line, what in names_in(ast.parse(path.read_text(), filename=name))]
    return found


def test_no_module_imports_the_old_decider():
    assert not (ROOT / "singlepane/engine/decide.py").exists()
    assert scan("singlepane/engine") == []


def test_no_test_imports_the_old_decider():
    found = scan("tests", SKIPPED)
    assert [line for line in found if not ("Workflow" in line and line.startswith(OWN_WORKFLOW))] == []


def test_kinds_are_role_action_ask_command():
    assert set(run.KINDS) == {"role", "action", "ask", "command"}


LEGACY = """
[workflows.legacy]
prefix = "old-"
works_on = "task"
id_pattern = "[0-9]+"
steps = ["take task", "worker", "checks"]
"""


def test_a_leftover_journal_of_a_workflow_without_nodes_breaks_no_listing(tmp_path, monkeypatch):
    """A user-layer workflow with only `steps` runs nothing; its journal is no workflow of the settings, for every reader."""
    from singlepane.engine import daemon, inbox, refs, run
    from singlepane.engine.journal import Journal
    from tests.engine.test_daemon import REPOSITORY, Machine
    from tests.engine.test_lists_read_nothing import rows_of
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = Machine(tmp_path, LEGACY)
    journal = Journal(REPOSITORY, "old-7", machine.state)
    journal.append({"workflow": "legacy"})
    journal.append({"started": "worker", "handle": "a", "source": "engine"})
    found = machine.daemon()
    engine = found.engines()[REPOSITORY]
    assert rows_of(found, machine) == []
    assert run.journals_of(engine) == []
    assert inbox.listing(machine.state, lambda repository: found.engines().get(repository)) == []
    ref = refs.Ref(REPOSITORY, "legacy", "7", "old-")
    found.add_begun(engine, ref)                                    # starts nothing
    assert found.known == {}
    assert run.worktree_keepers(engine, "b") == []
    with pytest.raises(inbox.AnswerError):
        inbox.stop_task(engine, ref)
    journal.append({"asked": "owner yes on merge", "options": {}, "head": "h1", "source": "daemon"})
    assert inbox.listing(machine.state, lambda repository: found.engines().get(repository)) == []


SHIPPED_TAGS = [("task", "take task", "takes"), ("task", "setup", "retries"), ("task", "close task", "closes"),
                ("task local", "take task", "takes"), ("task local", "setup", "retries"), ("task local", "close task", "closes"),
                ("epic", "setup", "retries"), ("epic", "close tasks", "closes"), ("epic", "close task", "closes"),
                ("epic local", "setup", "retries"), ("epic local", "close tasks", "closes"), ("epic local", "close task", "closes"),
                ("epic close", "close task", "closes")]


@pytest.mark.parametrize("workflow, node, tag", SHIPPED_TAGS)
def test_the_shipped_schemes_carry_the_tags_that_replace_the_step_flags(workflow, node, tag):
    """`takes`, `closes` and `retries` stand where the `StepSpec` flags stood: member_settled, the report's `taken` and the daemon's failures read them."""
    from tests.engine.test_run import LOADED
    assert tag in run.flow_of_settings(LOADED, workflow).tags(node)


def test_a_round_with_no_on_end_counts_every_step_as_begun():
    """`begun` has no default `on_end`: a scheme that names none exempts no step."""
    from singlepane.engine import rounds
    assert rounds.begun([{"step": "cleanup", "result": "ok"}], None)
    assert not rounds.begun([{"step": "cleanup", "result": "ok"}], "cleanup")
