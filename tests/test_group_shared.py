"""The helpers and exceptions of group delivery live in `core/group_delivery.py`; the old batch path is gone."""
import importlib
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from singlepane.core import group_delivery  # noqa: E402

SHARED = ("BatchError", "Refused", "Foreign", "RefMoved", "Stale", "CheckerOpen", "NotReady", "Waiting",
          "common_dir", "ref_of", "env_of", "branch_worktrees", "clean", "in_batch", "is_ancestor", "in_order",
          "require_order", "QaFailed", "QaLeaseLost", "CheckPending", "QaBroken", "StatusPending", "MERGED",
          "delivery_of", "changed", "untested_paths", "locked_integration", "checker_of", "waiting_members",
          "add_checker", "commit_problems", "qa_of", "open_of", "settle_members")


class Shared(unittest.TestCase):
    def test_group_delivery_exposes_every_shared_name(self):
        for name in SHARED:
            self.assertTrue(hasattr(group_delivery, name), name)

    def test_the_exceptions_keep_their_family(self):
        gd = group_delivery
        for name in ("Refused", "Waiting", "QaBroken", "StatusPending"):
            self.assertTrue(issubclass(getattr(gd, name), gd.BatchError), name)
        for name in ("Foreign", "RefMoved", "Stale", "CheckerOpen", "NotReady", "QaFailed", "QaLeaseLost",
                     "CheckPending"):
            self.assertTrue(issubclass(getattr(gd, name), gd.Refused), name)

    def test_the_public_api_exports_the_group_module_only(self):
        from singlepane import api
        self.assertIs(api.group_delivery, group_delivery)
        self.assertIn("group_delivery", api.__all__)
        self.assertFalse(any("batch" in name for name in api.__all__))


class OldBatchPathIsGone(unittest.TestCase):
    NAMES = tuple(rf"\b{name}\b" for name in ("batch" + "_delivery", "deliver_" + "batch", "old_" + "batch_path",
                                              "old_" + "batch_runs", "mark_" + "old_path"))

    def test_the_old_batch_module_cannot_be_imported(self):
        with self.assertRaises(ImportError):
            importlib.import_module("singlepane.core.batch" + "_delivery")

    def test_no_module_refers_to_the_old_batch_path(self):
        found = []
        for path in [*ROOT.joinpath("singlepane").rglob("*.py"), *ROOT.joinpath("tests").rglob("*.py")]:
            if path == Path(__file__):
                continue
            text = path.read_text()
            found += [f"{path.relative_to(ROOT)}: {pattern}" for pattern in self.NAMES if re.search(pattern, text)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
