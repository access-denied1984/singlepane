"""The helpers and exceptions that group delivery shares live in `core/group_delivery.py`, not in the old batch module."""
import ast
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


# names that batch_delivery only re-exports from other modules count as moved too
REEXPORTED = ("LOCK_WAIT", "LockBusy", "exclusive", "merged_in", "message_problems", "worktrees", "git")


def old_paths(source, names):
    """Lines that take one of `names` from `batch_delivery`: imports (also multi-line), attribute use through any alias."""
    tree = ast.parse(source)
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for item in node.names:
                if item.name == "batch_delivery":
                    aliases.add(item.asname or item.name)
        elif isinstance(node, ast.Import):
            for item in node.names:
                if item.name.split(".")[-1] == "batch_delivery":
                    aliases.add(item.asname or item.name)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "batch_delivery":
            found += [node.lineno for item in node.names if item.name in names]
        elif isinstance(node, ast.Attribute) and node.attr in names and isinstance(node.value, ast.Name) \
                and node.value.id in aliases:
            found.append(node.lineno)
    return found


class NoOldImports(unittest.TestCase):
    NAMES = frozenset(MOVED + REEXPORTED)

    def test_the_search_sees_aliases_and_multi_line_imports(self):
        names = self.NAMES
        self.assertEqual(old_paths("from . import batch_delivery as g\ng.ref_of(1)\n", names), [2])
        self.assertEqual(old_paths("from .batch_delivery import (\n    QaFailed,\n    in_order)\n", names), [1])
        self.assertEqual(old_paths("from . import batch_delivery\nbatch_delivery.merged_in(1)\n", names), [2])
        self.assertEqual(old_paths("from . import batch_delivery\nbatch_delivery.QaFailed\n", names), [])

    def test_no_module_outside_batch_delivery_takes_a_moved_name_from_it(self):
        found = []
        for path in [*ROOT.joinpath("singlepane").rglob("*.py"), *ROOT.joinpath("tests").rglob("*.py")]:
            if path.name in ("batch_delivery.py", Path(__file__).name):
                continue
            found += [f"{path.relative_to(ROOT)}:{n}" for n in old_paths(path.read_text(), self.NAMES)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
