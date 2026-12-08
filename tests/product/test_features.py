"""Every `product/**/*.feature` is a test; a new file is found without a registration. An unbound step fails."""
from pathlib import Path

from pytest_bdd import scenarios
from pytest_bdd.exceptions import NoScenariosFound

try:
    scenarios(str(Path(__file__).resolve().parents[2] / "product"), features_base_dir=str(Path(__file__).parent))
except NoScenariosFound:     # no feature written yet: nothing to run
    pass


def _marks(test):
    return {mark.name for mark in getattr(test, "pytestmark", [])}


def _check_target_tags():
    """A `@target` example names the task that builds it (`@task-<n>`); without it the collection fails."""
    for name, test in list(globals().items()):
        marks = _marks(test) if name.startswith("test_") else set()
        if "target" in marks and not any(m.startswith("task-") and m[5:].isdigit() for m in marks):
            raise ValueError(f"{name}: a @target example needs a @task-<n> tag")


_check_target_tags()
