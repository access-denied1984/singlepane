#!/usr/bin/env python3
"""Project areas decide a PR's labels and reviewers from the changed paths."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.core import pr_rules  # noqa: E402

AREAS = [
    {"name": "backend", "reviewers": ["be-lead"],
     "paths": ["apps/api", "apps/notification", "libs/backend", "libs/contract", "libs/utils"]},
    {"name": "frontend", "reviewers": ["fe-lead"],
     "paths": ["apps/web-ui", "apps/web-ui-e2e", "libs/contract", "libs/utils"]},
    {"name": "ci/cd", "reviewers": ["be-lead"], "paths": [".github", "deploy", "docker-compose*.yml", "scripts"]},
]
LABELS = [
    {"label": "backend only", "requires": ["backend"], "forbids": ["frontend"]},
    {"label": "frontend only", "requires": ["frontend"], "forbids": ["backend"]},
    {"label": "ci/cd", "requires": ["ci/cd"]},
]


class PrRules(unittest.TestCase):
    def test_a_path_matches_a_directory_prefix_or_a_glob_and_never_a_sibling_name(self):
        self.assertEqual(pr_rules.touched(["apps/api/src/main.ts"], AREAS), {"backend"})
        self.assertEqual(pr_rules.touched(["docker-compose.stand.yml"], AREAS), {"ci/cd"})
        self.assertEqual(pr_rules.touched(["apps/api-extra/x.ts", "README.md"], AREAS), set())

    def test_shared_libraries_count_as_both_areas(self):
        self.assertEqual(pr_rules.touched(["libs/contract/src/a.ts"], AREAS), {"backend", "frontend"})

    def test_labels_follow_requires_and_forbids(self):
        self.assertEqual(pr_rules.labels({"backend"}, LABELS), ["backend only"])
        self.assertEqual(pr_rules.labels({"frontend"}, LABELS), ["frontend only"])
        self.assertEqual(pr_rules.labels({"backend", "frontend"}, LABELS), [])
        self.assertEqual(pr_rules.labels({"backend", "ci/cd"}, LABELS), ["backend only", "ci/cd"])
        self.assertEqual(pr_rules.labels(set(), LABELS), [])

    def test_reviewers_come_from_touched_areas_without_duplicates_or_the_author(self):
        self.assertEqual(pr_rules.reviewers({"backend", "ci/cd"}, AREAS, author="someone"), ["be-lead"])
        self.assertEqual(pr_rules.reviewers({"backend", "frontend"}, AREAS, author="someone"), ["be-lead", "fe-lead"])
        self.assertEqual(pr_rules.reviewers({"backend", "frontend"}, AREAS, author="be-lead"), ["fe-lead"])
        self.assertEqual(pr_rules.reviewers(set(), AREAS, author="x"), [])


if __name__ == "__main__":
    unittest.main()
