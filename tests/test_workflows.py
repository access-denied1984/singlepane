"""The GitHub workflows under `.github/workflows` that every pull request runs."""
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


class PrWorkflowTest(unittest.TestCase):
    def test_pr_workflow_runs_tests_and_stories(self):
        flow = load("pr.yml")
        # YAML 1.1 reads the key `on` as True
        trigger = flow.get("on", flow.get(True))
        self.assertIn("pull_request", trigger)
        self.assertFalse((trigger["pull_request"] or {}).get("branches"), "no branch filter: every PR runs")
        self.assertEqual({"contents": "read"}, flow["permissions"])
        self.assertEqual({"tests", "stories"}, set(flow["jobs"]))
        tests = str(flow["jobs"]["tests"])
        self.assertIn("3.11", tests)
        self.assertIn("pip install -e .[test]", tests)
        self.assertIn("pytest", tests)
        stories = str(flow["jobs"]["stories"])
        self.assertIn("24", stories)
        self.assertIn("stories/check.sh", stories)
