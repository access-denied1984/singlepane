"""The GitHub workflows under `.github/workflows` that test pull requests and publish the pages."""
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


def step_using(job, action):
    found = [s for s in job["steps"] if s.get("uses", "").startswith(action + "@")]
    assert len(found) == 1, f"one step of {action}, found {len(found)}"
    return found[0]


def commands(job):
    return [s["run"] for s in job["steps"] if "run" in s]


class PreviewWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.flow = load("preview.yml")
        self.trigger = self.flow.get("on", self.flow.get(True))

    def test_preview_job_condition(self):
        # a fork's code must not reach the site: every job that can write is limited to the repository's own branches
        self.assertEqual(["pull_request"], list(self.trigger), "pull_request_target would give a fork a write token")
        for name, job in self.flow["jobs"].items():
            self.assertEqual("github.event.pull_request.head.repo.full_name == github.repository", job.get("if"), name)

    def test_a_preview_follows_its_pull_request(self):
        pull = self.trigger["pull_request"]
        # `closed` removes the preview
        self.assertEqual({"opened", "reopened", "synchronize", "closed"}, set(pull["types"]))
        self.assertEqual({"singlepane/web/**", "stories/**"}, set(pull["paths"]))
        self.assertEqual({"contents": "write", "pull-requests": "write"}, self.flow["permissions"])
        self.assertIn("github.event.pull_request.number", self.flow["concurrency"]["group"])
        job = self.flow["jobs"]["preview"]
        publish = step_using(job, "rossjrw/pr-preview-action")
        self.assertEqual("stories/storybook-static", publish["with"]["source-dir"])
        self.assertEqual("gh-pages", publish["with"]["preview-branch"])
        self.assertEqual("pr-preview", publish["with"]["umbrella-dir"])
        self.assertNotIn("if", publish, "it runs on `closed` too")
        build = [s for s in job["steps"] if "build-storybook" in s.get("run", "")]
        self.assertEqual(["github.event.action != 'closed'"], [s.get("if") for s in build])

    def test_the_build_cannot_read_the_write_token(self):
        checkout = step_using(self.flow["jobs"]["preview"], "actions/checkout")
        self.assertIs(False, checkout["with"]["persist-credentials"])


class PagesWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.flow = load("pages.yml")
        self.job = self.flow["jobs"]["deploy"]
        self.publish = lambda: step_using(self.job, "JamesIves/github-pages-deploy-action")["with"]

    def test_pages_keeps_pr_preview(self):
        self.assertEqual("pr-preview/", self.publish()["clean-exclude"])
        self.assertEqual("gh-pages", self.publish()["branch"])
        self.assertEqual("_site", self.publish()["folder"])
        # the action force-pushes by default, which would drop a preview published at the same time
        self.assertIs(False, self.publish()["force"])

    def test_root_build_unchanged(self):
        self.assertIn("python scripts/build_pages.py singlepane/web _site", commands(self.job))

    def test_the_stories_of_master_are_served_beside_the_page(self):
        run = "\n".join(commands(self.job))
        self.assertIn("npm --prefix stories ci", run)
        self.assertIn("npm --prefix stories run build-storybook", run)
        self.assertIn("cp -r stories/storybook-static _site/stories", run)
        # a branch source runs Jekyll, which drops files named `_*`
        self.assertIn("touch _site/.nojekyll", run)

    def test_only_master_is_published(self):
        trigger = self.flow.get("on", self.flow.get(True))
        self.assertEqual(["master"], trigger["push"]["branches"])
        # the workflow itself is listed so that its merge fills the branch
        self.assertEqual({"singlepane/web/**", "stories/**", ".github/workflows/pages.yml"},
                         set(trigger["push"]["paths"]))
        # a manual run can pick any branch
        self.assertEqual("github.ref == 'refs/heads/master'", self.job.get("if"))
        self.assertEqual({"contents": "write"}, self.flow["permissions"])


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
