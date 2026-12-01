"""No tracked file outside `extras/` names a private project, machine or host.

The list of names lives on the machine (`singlepane.core.deny_terms`), never in the repository. Without the file the
checks are skipped, unless `SINGLEPANE_DENY_TERMS_REQUIRED=1` makes a missing file a failure. The same test runs on
the public tree, where `extras/` no longer exists."""
import os
import re
import unittest
from pathlib import Path

from singlepane.core import deny_terms

ROOT = Path(__file__).resolve().parents[1]
LIST = deny_terms.path()
LINE_HIT = re.compile(r":\d+$")   # `find` reports a content hit as `path:line`, a path hit as the bare path
REQUIRED = os.environ.get("SINGLEPANE_DENY_TERMS_REQUIRED") == "1"


class DenyTermsTest(unittest.TestCase):
    def setUp(self):
        if not LIST.is_file():
            message = f"no private-name list at {LIST}; set SINGLEPANE_DENY_TERMS"
            if REQUIRED:
                self.fail(message)
            self.skipTest(message)

    def test_list_has_terms(self):
        self.assertTrue(deny_terms.load(LIST))

    def hits(self):
        return deny_terms.find(ROOT, deny_terms.load(LIST))

    def test_no_tracked_path_names_a_term(self):
        self.assertEqual([h for h in self.hits() if not LINE_HIT.search(h)], [])

    def test_no_tracked_file_names_a_term(self):
        self.assertEqual([h for h in self.hits() if LINE_HIT.search(h)], [])


if __name__ == "__main__":
    unittest.main()
