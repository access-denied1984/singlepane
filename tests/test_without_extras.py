"""The general tests need no package of `extras/`: every module under tests/ imports with those packages
unimportable. On the public tree `extras/` does not exist and nothing is blocked."""
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent

SCRIPT = """
import importlib.abc, importlib.util, sys
from pathlib import Path

blocked = sys.argv[2].split(",") if sys.argv[2] else []

class Blocked(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in blocked:
            raise ImportError(f"{name} is blocked")

sys.meta_path.insert(0, Blocked())
tests = Path(sys.argv[1])
sys.path[:0] = [str(tests), str(tests.parent)]
failed = []
for path in sorted(tests.rglob("*.py")):
    parts = path.relative_to(tests).parts
    if "__pycache__" in parts:
        continue
    spec = importlib.util.spec_from_file_location("blocked_" + "_".join(parts)[:-3], path)
    try:
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
    except BaseException as error:
        failed.append(f"{'/'.join(parts)}: {type(error).__name__}: {error}")
print("\\n".join(failed))
sys.exit(1 if failed else 0)
"""


def extras_packages():
    return sorted({p.parent.name for p in (ROOT / "extras").glob("*/*/__init__.py")})


def run(tests, blocked):
    return subprocess.run([sys.executable, "-c", SCRIPT, str(tests), ",".join(blocked)], cwd=ROOT,
                          capture_output=True, text=True)


def test_every_module_under_tests_imports_without_the_extras_packages():
    done = run(TESTS, extras_packages())
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_check_notices_a_module_that_needs_a_blocked_package(tmp_path):
    (tmp_path / "test_bad.py").write_text("import acme_plugin\n")
    done = run(tmp_path, ["acme_plugin"])
    assert done.returncode == 1 and "test_bad.py" in done.stdout


def test_the_general_package_tests_run_and_pass_with_the_extras_packages_blocked():
    script = SCRIPT.split("tests = Path(sys.argv[1])")[0] + (
        "import pytest\nsys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', sys.argv[1]]))\n")
    done = subprocess.run([sys.executable, "-c", script, str(TESTS / "test_package.py"), ",".join(extras_packages())],
                          cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "passed" in done.stdout
