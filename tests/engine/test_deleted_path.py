"""The old decider is gone (task 47d): nothing in the engine or the tests reaches `decide`, `Workflow`, `STEPS` or `ENGINE_OWN`."""
import ast
from pathlib import Path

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
