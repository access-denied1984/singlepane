"""The harness code keeps no default card reference key. (The private-name check is `test_deny_terms.py`.)"""
import unittest


class NeutralNamesTest(unittest.TestCase):
    def test_card_reference_has_no_default_key(self):
        from singlepane.core import next_cards
        import inspect
        for fn in (next_cards.report_cycles, next_cards.run):
            self.assertIs(inspect.signature(fn).parameters["ref"].default, inspect.Parameter.empty)


if __name__ == "__main__":
    unittest.main()
