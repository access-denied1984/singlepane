"""Until `test_no_names.py` (task 48d) takes it over: `decide.py` and `settings.py` name no step, event or action."""
import ast
import inspect

import pytest

from singlepane.engine import decide as decide_module
from singlepane.engine import settings

NAMES = ("owner yes on merge", "open PR", "checks", "merge base", "merge", "retarget", "split task", "base conflict",
         "round limit", "retry", "stop")


@pytest.mark.parametrize("module", [decide_module, settings])
def test_decide_and_settings_hold_no_step_event_or_action_name(module):
    tree = ast.parse(inspect.getsource(module))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    found = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
             and id(node) not in docstrings}
    assert found.isdisjoint(NAMES), sorted(found & set(NAMES))


def test_no_engine_module_but_settings_names_the_role_qa():
    """`qa` is a role name: only the settings table `qa` (settings.py) may hold it as a literal."""
    import pathlib
    for path in sorted(pathlib.Path(settings.__file__).parent.glob("*.py")):
        if path.name == "settings.py":
            continue
        found = {node.value for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        assert found.isdisjoint({"qa", "qa again", "qa gate"}), path.name
