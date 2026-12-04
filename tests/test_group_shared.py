"""The helpers and exceptions that group delivery shares live in `core/group_delivery.py`, not in the old batch module."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from singlepane.core import group_delivery  # noqa: E402

MOVED = ("BatchError", "Refused", "Foreign", "RefMoved", "Stale", "CheckerOpen", "NotReady", "Waiting",
         "common_dir", "ref_of", "env_of", "branch_worktrees", "clean", "in_batch", "is_ancestor", "in_order",
         "require_order")


class Moved(unittest.TestCase):
    def test_group_delivery_exposes_every_moved_name(self):
        for name in MOVED:
            self.assertTrue(hasattr(group_delivery, name), name)

    def test_the_exceptions_keep_their_family(self):
        gd = group_delivery
        for name in ("Refused", "Waiting"):
            self.assertTrue(issubclass(getattr(gd, name), gd.BatchError), name)
        for name in ("Foreign", "RefMoved", "Stale", "CheckerOpen", "NotReady"):
            self.assertTrue(issubclass(getattr(gd, name), gd.Refused), name)

    def test_the_batch_only_exceptions_still_derive_from_them(self):
        from singlepane.core import batch_delivery
        self.assertTrue(issubclass(batch_delivery.TargetMoved, group_delivery.Stale))
        self.assertTrue(issubclass(batch_delivery.QaFailed, group_delivery.Refused))
        self.assertTrue(issubclass(batch_delivery.QaBroken, group_delivery.BatchError))

    def test_the_public_api_exports_them(self):
        from singlepane import api
        self.assertIs(api.group_delivery, group_delivery)
        self.assertNotIn("batch_delivery", api.__all__)
        self.assertIn("group_delivery", api.__all__)


class NoOldImports(unittest.TestCase):
    def test_no_module_outside_batch_delivery_takes_a_moved_name_from_it(self):
        names = "|".join(MOVED)
        use = re.compile(rf"batch_delivery\.(?:{names})\b")
        imported = re.compile(rf"from\s+\.*(?:\w+\.)*batch_delivery\s+import\s+[^\n]*\b(?:{names})\b")
        found = []
        for path in [*ROOT.joinpath("singlepane").rglob("*.py"), *ROOT.joinpath("tests").rglob("*.py")]:
            if path.name in ("batch_delivery.py", Path(__file__).name):
                continue
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if use.search(line) or imported.search(line):
                    found.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
