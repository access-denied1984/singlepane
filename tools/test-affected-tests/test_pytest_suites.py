"""A suite run by pytest: the map collector names each file's code and its failures, the suite line counts the tests."""
import glob
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader

TOOLS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COLLECTOR = os.path.join(TOOLS, "coverage", "python")

FILES = {
    "pytest.ini": "[pytest]\n",   # the folder of temporary files may lie inside a project with its own
    "src.py": "def first():\n    return 1\n\n\ndef second():\n    return 2\n\n\ndef third():\n    return 3\n",
    "t/test_functions.py": "import src\n\n\ndef test_second():\n    assert src.second() == 2\n",
    "t/test_cases.py": "import unittest\n\nimport src\n\n\nclass Case(unittest.TestCase):\n"
                       "    def test_first(self):\n        self.assertEqual(src.first(), 0)\n",
    "t/test_fixture.py": "import pytest\n\nimport src\n\n\n@pytest.fixture\ndef value():\n    return src.third()\n\n\n"
                         "def test_third(value):\n    assert value == 3\n",
}


def load_tool():
    loader = SourceFileLoader("test_affected_tool", os.path.join(TOOLS, "test-affected"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


@unittest.skipUnless(importlib.util.find_spec("pytest") and importlib.util.find_spec("xdist"), "no pytest with xdist")
class Collector(unittest.TestCase):
    def collect(self, *options):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = os.path.realpath(folder.name)
        for name, text in FILES.items():
            os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
            with open(os.path.join(root, name), "w") as out:
                out.write(text)
        output = os.path.join(root, "out")
        env = {key: value for key, value in os.environ.items() if not key.startswith(("TEST_AFFECTED", "PYTEST"))}
        env.update(TEST_AFFECTED_COVERAGE=output, TEST_AFFECTED_COVERAGE_ROOT=root, TEST_AFFECTED_COVERAGE_FILE="",
                   PYTHONPATH=os.pathsep.join([COLLECTOR, root]))
        done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *options, "t"],
                              cwd=root, env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        collected = load_tool().Collected(output, root)
        for path in glob.glob(os.path.join(output, "*.jsonl")):
            collected.read(path)
        return collected.files

    def check(self, files):
        def lines(name):
            return {line for line, _ in files["t/%s" % name]["points"].get("src.py", [])}
        self.assertEqual(lines("test_functions.py"), {5})
        self.assertEqual(lines("test_cases.py"), {1})
        self.assertEqual(lines("test_fixture.py"), {9})
        for name in ("test_functions.py", "test_cases.py", "test_fixture.py"):
            self.assertTrue(files["t/%s" % name]["finished"], name)
        self.assertTrue(files["t/test_cases.py"]["failed"])
        self.assertFalse(files["t/test_functions.py"]["failed"])
        self.assertFalse(files["t/test_fixture.py"]["failed"])

    def test_in_one_process(self):
        self.check(self.collect("-p", "no:xdist"))

    def test_in_workers(self):
        self.check(self.collect("-n", "2", "--dist", "loadfile"))


class Output(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_the_summary_of_pytest_counts_the_tests(self):
        self.assertEqual(self.tool.count_tests("....\n41 passed, 2 skipped in 3.20s\n"), 41)
        self.assertEqual(self.tool.count_tests("== 2 failed, 5 passed, 1 warning in 75.10s (0:01:15) ==\n"), 7)
        self.assertEqual(self.tool.count_tests("1 failed in 0.10s\n"), 1)
        self.assertEqual(self.tool.count_tests("1 error in 0.10s\n"), 0)

    def test_the_failures_of_pytest_are_named(self):
        text = "FAILED t/test_a.py::A::test_a - AssertionError: 1 != 0\nERROR t/test_b.py - ImportError\n"
        self.assertEqual(self.tool.failing_names(text), ["t/test_a.py::A::test_a", "t/test_b.py"])

    def test_a_log_line_that_only_starts_with_error_is_no_name(self):
        self.assertEqual(self.tool.failing_names("ERROR    root:run.py:10 boom\n"), [])


if __name__ == "__main__":
    unittest.main()
