"""Coverage map collector of tools/test-affected for Python: functions through sys.monitoring, in every process.

Loaded from the sitecustomize of this directory when TEST_AFFECTED_COVERAGE is set. The contract with tools/test-affected
(environment variables):
  TEST_AFFECTED_COVERAGE       output directory: py-<pid>-<n>.jsonl per process;
  TEST_AFFECTED_COVERAGE_ROOT  tree root: code outside it and the collector itself do not go into the map;
  TEST_AFFECTED_COVERAGE_FILE  test file the process belongs to; empty — the process runs the tests itself.
Lines: {"t": test file or null, "x": {source: [[first line of the function, 0]] or [] for a module}} — the first call
of code after the start of a file; {"t", "ran": true} — the process started the file's tests; {"t", "failed": true} — a
test, class hook or module hook of the file failed; {"t", "blind": [why the map is incomplete]}; {"exit": true} — the
process reached atexit: the tests of the files started in it ended. t null — common to all files: loading of test
modules, code at module import (later files see its state), processes outside tests. A process running unittest tests
assigns code to the file of the current test's module; a nested test run inside a test — to the outer file.
Child processes get the variables and this directory in PYTHONPATH even when a test gives them env (its own
TEST_AFFECTED_COVERAGE_FILE in it stays); a child
python with -I, -E or -S will not load the collector — the file's map is incomplete. Writing is immediate, unbuffered: a
process killed by a signal does not lose its lines.
"""
import atexit
import itertools
import json
import os
import re
import sys
from typing import Any

OUT = os.environ.get("TEST_AFFECTED_COVERAGE", "")
ROOT = os.path.realpath(os.environ.get("TEST_AFFECTED_COVERAGE_ROOT") or os.getcwd())
FILE_VAR = "TEST_AFFECTED_COVERAGE_FILE"
HERE = os.path.dirname(os.path.realpath(__file__))
PREFIX = ROOT.rstrip(os.sep) + os.sep
OWN = HERE + os.sep
SKIP = (os.sep + "node_modules" + os.sep, os.sep + "site-packages" + os.sep, os.sep + "dist-packages" + os.sep)
PYTHON = re.compile(r"python[\d.]*$")
BLIND_FLAG = re.compile(r"-[A-Za-z]*[IES]")
SEQUENCE = itertools.count()
STATE = {"fd": None, "pid": None, "current": None, "fixed": False, "depth": 0, "ran": set()}


def emit(record):
    if STATE["pid"] != os.getpid():
        STATE["pid"] = os.getpid()
        os.makedirs(OUT, exist_ok=True)
        name = "py-%d-%d.jsonl" % (os.getpid(), next(SEQUENCE))
        STATE["fd"] = os.open(os.path.join(OUT, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o644)
    os.write(STATE["fd"], (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "surrogateescape"))


def importing(frame):
    while frame is not None:
        # __channelexec__: the module a pytest-xdist worker runs all its tests from
        if frame.f_code.co_name == "<module>" and frame.f_globals.get("__name__") not in ("__main__", "__channelexec__"):
            return True
        frame = frame.f_back
    return False


def on_start(code, _offset):
    name = code.co_filename
    if name and name[0] != "<":
        path = name if os.path.isabs(name) else os.path.abspath(name)
        if path.startswith(PREFIX) and not path.startswith(OWN) and not any(part in path for part in SKIP):
            target = STATE["current"]
            if target is not None and not STATE["fixed"] and importing(sys._getframe(1)):
                target = None
            emit({"t": target, "x": {path: [] if code.co_name == "<module>" else [[code.co_firstlineno, 0]]}})
    return sys.monitoring.DISABLE


def switch(path):
    if path == STATE["current"]:
        return
    if path not in STATE["ran"]:
        STATE["ran"].add(path)
        emit({"t": path, "ran": True})
    STATE["current"] = path
    os.environ[FILE_VAR] = path or ""
    sys.monitoring.restart_events()


def file_of(cls):
    module = sys.modules.get(getattr(cls, "__module__", None) or "")
    found = getattr(module, "__file__", None)
    return os.path.abspath(found) if found else "<%s>" % getattr(cls, "__module__", "?")


def problems(result):
    return sum(len(getattr(result, field, ())) for field in ("failures", "errors", "unexpectedSuccesses"))


def owned(owner_of, method):
    def wrapper(self, *args):
        top = STATE["depth"] == 0
        result = args[-1] if args else None
        if top:
            owner = owner_of(*args)
            if owner is not None:
                switch(file_of(owner))
        before = problems(result)
        try:
            return method(self, *args)
        finally:
            if top and problems(result) > before:
                emit({"t": STATE["current"], "failed": True})
    return wrapper


def watch_unittest():
    import unittest.case
    import unittest.suite
    case_run = unittest.case.TestCase.run

    def run(self, result=None):
        before = problems(result)
        STATE["depth"] += 1
        try:
            if STATE["depth"] == 1:
                switch(file_of(type(self)))
            return case_run(self, result)
        finally:
            STATE["depth"] -= 1
            if STATE["depth"] == 0 and result is not None and problems(result) > before:
                emit({"t": STATE["current"], "failed": True})
    unittest.case.TestCase.run = run
    suite = unittest.suite.TestSuite
    hooks = {
        "_handleClassSetUp": lambda test, result: type(test),
        "_handleModuleFixture": lambda test, result: type(test),
        "_tearDownPreviousClass": lambda test, result: getattr(result, "_previousTestClass", None),
        "_handleModuleTearDown": lambda result: getattr(result, "_previousTestClass", None),
    }
    for name, owner_of in hooks.items():
        method = getattr(suite, name, None)
        if method is not None:
            setattr(suite, name, owned(owner_of, method))


def pytest_runtest_protocol(item):
    """A wrapper hook (marked below): the item's setup, call and teardown belong to its file; TestCase.run under it is
    a nested run."""
    if not STATE["fixed"] and STATE["depth"] == 0:
        switch(str(item.path))
    STATE["depth"] += 1
    try:
        yield
    finally:
        STATE["depth"] -= 1


def pytest_runtest_makereport():
    report = (yield).get_result()
    if report.failed and not STATE["fixed"]:
        emit({"t": STATE["current"], "failed": True})


# what pytest.hookimpl(hookwrapper=True) sets, without importing pytest in processes that have none
for hook in (pytest_runtest_protocol, pytest_runtest_makereport):
    setattr(hook, "pytest_impl", {"hookwrapper": True})


def injected(env):
    env = dict(env)
    env["TEST_AFFECTED_COVERAGE"] = OUT
    env["TEST_AFFECTED_COVERAGE_ROOT"] = ROOT
    if not env.get(FILE_VAR):
        env[FILE_VAR] = STATE["current"] or ""
    paths = [part for part in env.get("PYTHONPATH", "").split(os.pathsep) if part]
    env["PYTHONPATH"] = os.pathsep.join([HERE] + [part for part in paths if os.path.realpath(part) != HERE])
    return env


def check_flags(args):
    if isinstance(args, (str, bytes)) or not args:
        return
    words = [os.fsdecode(word) if isinstance(word, bytes) else str(word) for word in args]
    if not PYTHON.match(os.path.basename(words[0])):
        return
    for word in words[1:]:
        if not word.startswith("-") or word == "-":
            return
        if BLIND_FLAG.match(word) and not word.startswith("--"):
            emit({"t": STATE["current"], "blind": ["python %s without the collector: %s" % (word, " ".join(words)[:200])]})
            return


def watch_children():
    import subprocess
    popen_init = subprocess.Popen.__init__

    def init(self, args: Any, *rest: Any, **kwargs: Any):
        if len(rest) >= 10 and rest[9] is not None:
            rest = rest[:9] + (injected(rest[9]),) + rest[10:]
        elif kwargs.get("env") is not None:
            kwargs["env"] = injected(kwargs["env"])
        program = kwargs.get("executable")
        check_flags([program] + list(args)[1:] if program and not isinstance(args, (str, bytes)) else args)
        popen_init(self, args, *rest, **kwargs)
    subprocess.Popen.__init__ = init
    for name, env_at, args_at in (("execve", 2, 1), ("execvpe", 2, 1), ("posix_spawn", 2, 1), ("posix_spawnp", 2, 1),
                                  ("spawnve", 3, 2), ("spawnvpe", 3, 2)):
        original = getattr(os, name, None)
        if original is not None:
            setattr(os, name, exec_wrapper(original, env_at, args_at))


def exec_wrapper(original, env_at, args_at):
    def wrapper(*args, **kwargs):
        args = list(args)
        if len(args) > env_at and args[env_at] is not None:
            args[env_at] = injected(args[env_at])
        elif kwargs.get("env") is not None:
            kwargs["env"] = injected(kwargs["env"])
        if len(args) > args_at:
            check_flags(args[args_at])
        return original(*args, **kwargs)
    return wrapper


def after_fork():
    STATE["fixed"] = True
    STATE["ran"] = set()


def at_exit():
    if STATE["ran"] and STATE["pid"] == os.getpid():
        emit({"exit": True})


def start():
    inherited = os.environ.get(FILE_VAR, "")
    STATE["current"] = inherited or None
    STATE["fixed"] = bool(inherited)
    try:
        monitoring = sys.monitoring
    except AttributeError:
        emit({"t": STATE["current"], "blind": ["python %s without sys.monitoring" % sys.version.split()[0]]})
        return
    for tool in (4, 3, monitoring.COVERAGE_ID):
        if monitoring.get_tool(tool) is None:
            monitoring.use_tool_id(tool, "test-affected")
            break
    else:
        emit({"t": STATE["current"], "blind": ["no free sys.monitoring tool id"]})
        return
    monitoring.register_callback(tool, monitoring.events.PY_START, on_start)
    monitoring.set_events(tool, monitoring.events.PY_START)
    os.environ["PYTHONPATH"] = injected(os.environ)["PYTHONPATH"]
    watch_children()
    if not STATE["fixed"]:
        watch_unittest()
        plugins = [name for name in os.environ.get("PYTEST_PLUGINS", "").split(",") if name]
        os.environ["PYTEST_PLUGINS"] = ",".join(dict.fromkeys(plugins + [__name__]))
    os.register_at_fork(after_in_child=after_fork)
    atexit.register(at_exit)
