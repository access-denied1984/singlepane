"""The GitHub workflows under `.github/workflows` that every pull request runs."""
import json
import tomllib
import unittest
from fnmatch import fnmatch
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def load(name):
    # an environment installed before the `test` extra had pyyaml still imports this module and runs the rest
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((WORKFLOWS / name).read_text())


class PrWorkflowTest(unittest.TestCase):
    def test_pr_workflow_runs_tests_and_stories(self):
        flow = load("pr.yml")
        # YAML 1.1 reads the key `on` as True
        trigger = flow.get("on", flow.get(True))
        self.assertIn("pull_request", trigger)
        self.assertFalse(trigger["pull_request"], "no filter of any kind: every PR runs")
        self.assertEqual({"contents": "read"}, flow["permissions"])
        self.assertEqual({"tests", "stories"}, set(flow["jobs"]))
        tests = str(flow["jobs"]["tests"])
        self.assertIn("3.11", tests)
        self.assertIn("pip install -e .[test]", tests)
        self.assertIn("pytest", tests)
        # a clean runner has no git identity, and tests that merge in a scratch repository need one
        env = flow["jobs"]["tests"].get("env", {})
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            self.assertTrue(env.get(key), key)
        for name, job in flow["jobs"].items():
            self.assertNotIn("permissions", job, f"{name}: a job's own block would replace the read-only one")
        steps = flow["jobs"]["stories"]["steps"]
        node = [s["with"]["node-version"] for s in steps if s.get("uses", "").startswith("actions/setup-node@")]
        self.assertEqual([24], node)
        self.assertIn("stories/check.sh", [s.get("run") for s in steps])


class ExtraTest(unittest.TestCase):
    def test_the_test_extra_installs_the_yaml_parser(self):
        # without it the workflow test above would be skipped on a clean runner
        project = tomllib.loads((WORKFLOWS.parents[1] / "pyproject.toml").read_text())["project"]
        self.assertIn("pyyaml", project["optional-dependencies"]["test"])


class SelectionTest(unittest.TestCase):
    def test_a_change_selects_its_test(self):
        config = json.loads((WORKFLOWS.parents[1] / "tools" / "test-affected.json").read_text())
        for changed, test in ((".github/workflows/pr.yml", "tests/test_workflows.py"),
                              ("stories/check.sh", "tests/test_story_check.py"),
                              ("tools/test-affected.json", "tests/test_story_check.py"),
                              ("tools/test-affected.json", "tests/test_workflows.py")):
            with self.subTest(changed=changed):
                selected = [f for rule in config["rules"] if fnmatch(changed, rule["glob"])
                            and (rule.get("despite_ignore") or not any(fnmatch(changed, i) for i in config["ignore"]))
                            for f in rule.get("files", [])]
                self.assertIn(test, selected)
