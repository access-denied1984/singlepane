"""C2: the loader of the `.feature` files. Each test runs pytest on a temporary copy of the loader with its own features."""
import tomllib
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

BOUND = '''
from pytest_bdd import given

@given("a bound step")
def _bound():
    pass
'''

GOOD = """Feature: sample
  Scenario: usual
    Given a bound step
"""


@pytest.fixture
def loader(pytester):
    """A temporary project: the real loader and conftest in tests/product, the features in product/."""
    pytester.makeini("[pytest]\naddopts = -p no:cacheprovider\n")
    tests = pytester.path / "tests" / "product"
    tests.mkdir(parents=True)
    (tests / "conftest.py").write_text((HERE / "conftest.py").read_text() + BOUND)
    (tests / "test_features.py").write_text((HERE / "test_features.py").read_text())
    (pytester.path / "product").mkdir()

    def feature(name, text):
        path = pytester.path / "product" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run(*args):
        return pytester.runpytest_subprocess("tests/product", "-p", "no:xdist", "-rA", *args)

    pytester.feature, pytester.run_loader = feature, run
    return pytester


def test_unbound_step_fails(loader):
    loader.feature("a.feature", GOOD.replace("a bound step", "a step nobody defined"))
    result = loader.run_loader()
    result.assert_outcomes(failed=1)
    assert "a step nobody defined" in result.stdout.str()


def test_target_live_doc_skipped(loader):
    body = "Feature: tagged\n"
    for tag in ("@target @task-1", "@live", "@doc"):
        body += f"  {tag}\n  Scenario: {tag.split()[0][1:]} one\n    Given a step nobody defined\n"
    body += "  Scenario: kept\n    Given a bound step\n"
    loader.feature("t.feature", body)
    result = loader.run_loader()
    result.assert_outcomes(passed=1, deselected=3)


def test_rule_without_examples_accepted(loader):
    loader.feature("r.feature", "Feature: rules\n  Rule: nothing yet\n\n  Rule: something\n    Scenario: one\n      Given a bound step\n")
    result = loader.run_loader()
    result.assert_outcomes(passed=1)


def test_new_feature_file_found_without_registration(loader):
    loader.feature("one.feature", GOOD)
    loader.feature("deep/er/two.feature", GOOD)
    result = loader.run_loader()
    result.assert_outcomes(passed=2)


def test_target_without_task_tag_fails(loader):
    loader.feature("n.feature", "Feature: x\n  @target\n  Scenario: orphan\n    Given a bound step\n")
    result = loader.run_loader()
    assert result.ret != 0
    assert "task-" in result.stdout.str()
    result.assert_outcomes(errors=1)


def test_loader_runs_in_normal_command():
    paths = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["testpaths"]
    assert any(p == "tests" or p == "tests/product" for p in paths)
    assert (ROOT / "product").is_dir()
    assert (HERE / "test_features.py").is_file()
