"""The repository's `tools/test-affected.json`: no tracked path and no test file falls between the suites."""
import ast
import json
import subprocess
import sys
from fnmatch import fnmatch
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYTHON_SUITES = {"engine", "client", "core", "plugins", "product"}
EVERY_FILE = "*"   # the rule of the deny-terms gate: it says nothing about which tests a path needs


def load_tool():
    loader = SourceFileLoader("test_affected_tool", str(ROOT / "tools" / "test-affected"))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


TOOL = load_tool()
CONFIG = json.loads((ROOT / "tools" / "test-affected.json").read_text())
SUITES = CONFIG["suites"]
TRACKED = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT, text=True).strip("\0").split("\0")
TESTS = [path for path in TRACKED if fnmatch(Path(path).name, "test_*.py")
         and not path.startswith(("vataga/", "tools/coverage/"))]   # modules whose names only look like tests


def owners(path):
    """The suites that hold the test file: the rules select it for them and it is under their partial.files."""
    selected = {name for rule in CONFIG["rules"] if TOOL.rule_hits(rule, path, None) for name in rule["suites"]}
    return sorted(name for name in selected if TOOL.ignored(path, SUITES[name]["partial"]["files"]))


def plan(*paths):
    order, _, restrict = TOOL.plan(TOOL.CommitTree(str(ROOT), "HEAD"), CONFIG, list(paths), False)
    return {name: restrict[name] for name in order}


def test_the_tool_accepts_the_config():
    TOOL.queue_settings(CONFIG)
    TOOL.coverage_collectors(CONFIG)
    for name, suite in SUITES.items():
        TOOL.suite_coverage(CONFIG, name)
        TOOL.comment_readers(name, suite)
        TOOL.partial_patterns(name, suite["partial"])
    for rule in CONFIG["rules"]:
        TOOL.rule_file_paths(rule, CONFIG)
        assert set(rule["suites"]) <= set(SUITES), rule
    assert sorted(CONFIG["order"]) == sorted(SUITES)
    assert TOOL.gate_names(CONFIG) == {"deny-terms"}


def test_every_tracked_path_is_matched_by_a_rule_or_ignored():
    rules = [rule for rule in CONFIG["rules"] if rule["glob"] != EVERY_FILE]
    silent = [path for path in TRACKED if not TOOL.ignored(path, CONFIG["ignore"])
              and not any(TOOL.rule_hits(rule, path, None) for rule in rules)]
    assert silent == []


def test_every_test_file_belongs_to_exactly_one_suite():
    assert {path: owners(path) for path in TESTS if len(owners(path)) != 1} == {}


def test_a_changed_test_file_selects_its_suite():
    missed = [path for path in TESTS if not set(owners(path)) <= set(plan(path))]
    assert missed == []


def test_the_trees_are_the_suites():
    assert owners("tests/engine/test_deleted_path.py") == ["engine"]
    assert owners("tests/client/test_wait_gate.py") == ["client"]
    assert owners("tests/test_config.py") == ["core"]
    assert owners("plugins/vataga/tests/test_views.py") == ["plugins"]
    assert owners("tests/product/test_features.py") == ["product"]
    assert owners("tests/test_deny_terms.py") == ["deny-terms"]
    assert ("stories" in SUITES) == (ROOT / "stories").is_dir()


def test_python_suites_collect_a_map_and_keep_a_file_on_one_worker():
    for name in PYTHON_SUITES:
        suite = SUITES[name]
        assert suite["coverage"]["collector"] == "python", name
        for cmd in (suite["cmd"], suite["partial"]["cmd"]):
            assert cmd[cmd.index("--dist") + 1] == "loadfile", name   # a crashed worker cannot leave half a file green


def test_a_python_source_selects_every_suite_that_imports_the_package():
    assert set(plan("vataga/cli.py")) == PYTHON_SUITES | {"deny-terms"}
    assert set(plan("vataga/engine/run.py")) == PYTHON_SUITES | {"deny-terms"}


@pytest.mark.parametrize("path", ["vataga/shipped/defaults.toml", "vataga/engine/settings.schema.json",
                                  "vataga/shipped/roles/worker.md"])
def test_data_read_at_run_time_runs_engine_and_client_whole(path):
    found = plan(path)
    assert found["engine"] is None and found["client"] is None


def test_a_web_file_runs_the_page_tests_only():
    found = plan("vataga/web/app.js")
    assert "tests/engine/test_web_page.py" in found["engine"]
    assert sorted(found["core"]) == ["tests/test_package.py", "tests/test_page_budget.py"]
    assert set(found) == {"engine", "core", "deny-terms"}


@pytest.mark.parametrize("path", ["docs/engine.md", "README.md", "tools/README.md"])
def test_prose_runs_the_gate_alone(path):
    assert set(plan(path)) == {"deny-terms"}


@pytest.mark.parametrize("path, suite", [("docs/machine.example.toml", "core"), ("skills/retro/SKILL.md", "core"),
                                         ("defaults/retro/procedure.md", "core"),
                                         ("tests/engine/fixtures/facts_v1.json", "engine"),
                                         ("tests/engine/test_telegram_auth.py", "core")])
def test_an_ignored_or_foreign_file_a_test_reads_still_selects_it(path, suite):
    assert suite in plan(path)


@pytest.mark.parametrize("path, test", [
    ("plugins/vataga/desktop/plugin.js", "tests/test_capacity_ui.py"),
    ("plugins/vataga/desktop/plugin.js", "tests/test_controls_scope_ui.py"),
    (".gitignore", "tests/test_package.py"),
    ("vataga/web/app.js", "tests/test_page_budget.py"),
    ("tests/engine/page_waves.js", "tests/test_page_budget.py"),
    ("tests/engine/numbered.py", "tests/test_page_budget.py"),
    ("tests/engine/test_daemon.py", "tests/test_page_budget.py"),
    ("tests/engine/test_settings_sections.py", "tests/test_page_budget.py")])
def test_a_file_a_core_test_reads_in_another_tree_runs_that_test(path, test):
    found = plan(path)
    assert "core" in found and (found["core"] is None or test in found["core"])
    assert "core" in TOOL.Inputs(str(ROOT), "HEAD", CONFIG).suites_of(path)   # else an old green result stays valid


def test_the_shared_fake_world_runs_the_engine_tests_that_import_it():
    found = plan("tests/product/world.py")
    assert found["engine"] is None and "product" in found


def imported_tests(path):
    """The test files `path` imports, by an import statement or by file name next to it, as tracked paths."""
    names = []
    nodes = list(ast.walk(ast.parse((ROOT / path).read_text())))
    by_path = set()
    if any(isinstance(node, ast.Attribute) and node.attr == "spec_from_file_location" for node in nodes):
        for node in nodes:
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("test_"):
                by_path.add(str(Path(path).parent / (node.value.removesuffix(".py") + ".py")))
    for node in nodes:
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names += [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
    found = by_path & set(TESTS)
    for name in names:
        if name.split(".")[-1].startswith("test_"):
            file = name.replace(".", "/") + ".py"
            found |= {tracked for tracked in (file, str(Path(path).parent / file)) if tracked in TESTS}
    return found


@pytest.mark.parametrize("path, imported", [
    ("tests/engine/test_notify_hermes.py", "tests/engine/test_answers.py"),      # load(name, "test_x.py")
    ("tests/engine/test_engine_handover.py", "tests/engine/test_run.py")])      # sibling("test_x")
def test_a_load_by_file_name_counts_as_an_import(path, imported):
    assert imported in imported_tests(path)


def test_an_imported_test_file_is_a_common_input_of_the_suites_that_import_it():
    """Else a file result is reused after the module it imports changed."""
    helpers = [path for path in TRACKED if path.startswith("tests/") and path.endswith(".py")]
    for path in helpers:
        for imported in imported_tests(path):
            users = owners(path) if path in TESTS else sorted(PYTHON_SUITES & set(plan(path)))
            for name in users:
                assert name in plan(imported), (name, imported)
                if owners(imported) == [name]:
                    assert imported in SUITES[name]["partial"]["except"], (path, imported)


def test_a_common_test_file_runs_with_every_partial_run():
    """The tool keeps no result of a file under partial.except and does not name it in a partial run: the command does."""
    for name, suite in SUITES.items():
        common = suite["partial"].get("except", [])
        assert [path for path in common if path not in suite["partial"]["cmd"]] == [], name
        if common:
            # and one file reads every source, so a source change never leaves the suite with nothing to start
            readers = suite["comment_only"]["readers"].values()
            assert any("vataga/*" in globs or "*" in globs for globs in readers), name


def test_the_files_the_config_names_exist():
    for name, suite in SUITES.items():
        named = suite["partial"].get("except", []) + list(suite.get("comment_only", {}).get("readers", {}))
        assert [path for path in named if path not in TESTS] == [], name


EVERY_PACKAGE_SUITE = PYTHON_SUITES | {"deny-terms"}
RECORDED_MERGES = {
    "f09537c": EVERY_PACKAGE_SUITE,                  # engine sources and their tests
    "9684c7f": {"engine", "core", "deny-terms"},     # web pages
    "b74bc19": EVERY_PACKAGE_SUITE,                  # pyproject.toml, tests/conftest.py, a core test
    "bc30abf": EVERY_PACKAGE_SUITE,                  # pyproject.toml, the product tests
    "6f0cfb6": EVERY_PACKAGE_SUITE,                  # engine sources, defaults.toml, web pages
}


@pytest.mark.parametrize("merge", RECORDED_MERGES)
def test_a_dry_run_of_a_recorded_merge_names_its_suites(merge, tmp_path):
    if subprocess.run(["git", "cat-file", "-e", merge + "^2"], cwd=ROOT, capture_output=True).returncode:
        pytest.skip(f"merge {merge} is not in this clone")
    # the merges predate the rename of the project: their changed paths are under the old name, so the config is read as it was then
    then, tree = json.loads(json.dumps(CONFIG).replace("vataga", "singlepane")), TOOL.CommitTree(str(ROOT), merge)
    for rule in then["rules"]:              # the tool refuses a rule naming a test file that was written after the merge
        if "files" in rule:
            rule["files"] = [path for path in rule["files"] if not path.startswith("tests/") or tree.has(path)]
    then["rules"] = [rule for rule in then["rules"] if rule.get("files") != []]
    config = tmp_path / "test-affected.json"
    config.write_text(json.dumps(then))
    done = subprocess.run([sys.executable, "tools/test-affected", "--dry-run", "--range", f"{merge}^1..{merge}",
                           "--config", str(config)], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    named = done.stdout.splitlines()[0].removeprefix("suites: ").split(", ")
    assert set(named) == RECORDED_MERGES[merge]
