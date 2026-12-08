# Loader of the coverage map collector of tools/test-affected (test_affected_coverage.py next to it) in all Python
# processes under a suite; does nothing without TEST_AFFECTED_COVERAGE. Then runs the next sitecustomize of the
# module search path, which this file shadows.
import importlib.machinery
import importlib.util
import os
import sys


def _start():
    if not os.environ.get("TEST_AFFECTED_COVERAGE"):
        return
    try:
        import test_affected_coverage
        test_affected_coverage.start()
    except Exception as error:
        line = {"t": os.environ.get("TEST_AFFECTED_COVERAGE_FILE") or None,
                "blind": ["collector not started in pid %d: %s: %s" % (os.getpid(), type(error).__name__, error)]}
        try:
            import json
            os.makedirs(os.environ["TEST_AFFECTED_COVERAGE"], exist_ok=True)
            with open(os.path.join(os.environ["TEST_AFFECTED_COVERAGE"], "py-%d-failed.jsonl" % os.getpid()), "a") as out:
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            print("test-affected coverage: %s" % line["blind"][0], file=sys.stderr)


def _chain():
    here = os.path.dirname(os.path.realpath(__file__))
    rest = [entry for entry in sys.path if os.path.realpath(entry or os.curdir) != here]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    if spec is None or spec.origin is None or os.path.realpath(spec.origin) == os.path.realpath(__file__):
        return
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)


_start()
_chain()
