import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shell_command import UNDER_XARGS, walk_text  # noqa: E402


def commands(text):
    seen = []
    walk_text(text, {}, lambda name, args, env: seen.append((name, bool(env.get(UNDER_XARGS)))))
    return seen


class UnderXargs(unittest.TestCase):

    def test_commands_run_by_xargs_are_marked(self):
        for text in ("ls | xargs -I X rm -r X", "sudo -u root xargs rm -r < l", "timeout 10 xargs -n1 rm -r < l",
                     "if true; then xargs rm -r < l; fi", "bash -c 'ls | xargs rm -r'"):
            with self.subTest(text=text):
                self.assertIn(("rm", True), commands(text))
        self.assertIn(("rm", True), commands("ls | xargs -I X sh -c 'echo; rm -r X'"))

    def test_other_commands_are_not_marked(self):
        self.assertEqual(commands("ls | grep x; rm -r y"), [("ls", False), ("grep", False), ("rm", False)])
        self.assertEqual(commands("A=1 rm -r y"), [("rm", False)])


if __name__ == "__main__":
    unittest.main()
