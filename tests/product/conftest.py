"""The spec's features run under pytest-bdd; the tags `@target`, `@live` and `@doc` keep an example out of the normal run."""
import re
from pathlib import Path

from types import SimpleNamespace

import pytest

SKIPPED_TAGS = ("target", "live", "doc")
PRODUCT = Path(__file__).resolve().parents[2] / "product"


def pytest_configure(config):
    for path in sorted((Path(__file__).parent / "steps").glob("*_steps.py")):     # the steps of the features, one module per area
        config.pluginmanager.import_plugin(f"{__package__ or 'tests.product'}.steps.{path.stem}")
    if not config.pluginmanager.hasplugin("pytest-bdd"):      # the loader would bind nothing
        raise pytest.UsageError("the pytest-bdd plugin is not loaded: the features of product/ cannot run")
    for tag in SKIPPED_TAGS:
        config.addinivalue_line("markers", f"{tag}: a feature example the normal run deselects (product/README.md)")
    config.addinivalue_line("markers", "feature_example: a test made from a .feature file")
    tasks = {tag for path in PRODUCT.rglob("*.feature") for tag in re.findall(r"@(task-\d+)", path.read_text("utf-8"))}
    for tag in sorted(tasks):
        config.addinivalue_line("markers", f"{tag}: the task that builds a @target example")
    # `feature_example` keeps the tags' meaning to the features: other tests may use the same mark names
    skipped = f"not (feature_example and ({' or '.join(SKIPPED_TAGS)}))"
    given = config.option.markexpr
    config.option.markexpr = f"({given}) and {skipped}" if given else skipped


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    """A `@target` example names the task that builds it (`@task-<n>`); without it the collection fails.

    Read from each collected item, before the deselection: the tags of an `Examples:` block are on its rows only.
    """
    report = yield
    for item in report.result or []:
        marks = {mark.name for mark in item.iter_markers()}
        if {"feature_example", "target"} <= marks and not any(m.startswith("task-") and m[5:].isdigit() for m in marks):
            report.outcome, report.longrepr = "failed", f"{item.nodeid}: a @target example needs a @task-<n> tag"
            report.result = []
            break
    return report


@pytest.fixture
def scene(tmp_path):
    """What the steps of every area share: the folder, the context and what a step noted for a later one."""
    return SimpleNamespace(tmp=tmp_path / "scene", ctx=None, items=None, before=None, added=None, starts=None)
