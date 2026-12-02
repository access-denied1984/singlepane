"""Shell hook `pre_tool_call` for `terminal`: who runs which tests, held by code.

The harness runs the project check (`verify`) once, before the merge. A worker runs only the tests of the files it
changed: a test run with no named test file (a whole folder, no target, `unittest discover`) and the project check
itself are refused. A reviewer runs no tests at all: it reads the diff and the tests. A project check that calls
no known test runner (`make check`) is not recognised: a known limit.

The role is read from the board task: the reviewer's run was claimed from the review column (`source_status`
`review` on its `claimed` event). Only tasks the harness created are gated (idempotency key `harness:`). A session
without a board task, another tool, or a board that cannot be read lets the call through: this hook must not stop
work by its own failure.

Hook entry in each worker profile's config.yaml (and the same pair in its shell-hooks-allowlist.json):
  hooks:
    pre_tool_call:
      - matcher: "^terminal$"
        command: <abs>/singlepane hook test-gate
"""
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from ..client.shell_command import Refused, walk_text

TOOL = "terminal"
KEY_PREFIX = "harness:"
PYTEST = {"pytest", "py.test"}
PYTEST_VALUE_OPTIONS = {"-k", "-m", "-p", "-o", "-c", "-W", "--deselect", "--ignore", "--ignore-glob", "--rootdir",
                        "--durations", "--maxfail", "--basetemp", "--confcutdir", "--tb", "-r", "--junitxml",
                        "--log-level", "--timeout", "-n"}
OTHER_RUNNERS = {"jest", "vitest", "mocha", "ava", "tap"}
PACKAGE_TEST = {"test", "t"}             # npm|pnpm|yarn test, nx test
WORKER = ("Blocked: a run of the whole test suite. Run only the tests of the files you changed (for example "
          "`pytest -q tests/test_x.py`); the harness runs the full project check before the merge and sends a "
          "failure back to you.")
REVIEWER = ("Blocked: the reviewer runs no tests. Read the diff and the tests; the harness runs the full project "
            "check before the merge and sends a failure back to the worker.")


def _python_module(name, args):
    """`python -m <module> ...` -> (module, rest), else None."""
    if not os.path.basename(name).startswith("python") or args[:1] != ["-m"] or len(args) < 2:
        return None
    return args[1], args[2:]


def _pytest_targets(args):
    targets, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg in PYTEST_VALUE_OPTIONS:
            i += 2
            continue
        if not arg.startswith("-"):
            targets.append(arg)
        i += 1
    return targets


def _names_files(targets):
    return bool(targets) and all(t.endswith(".py") or "::" in t for t in targets)


def classify(name, args):
    """None for a command that runs no tests, "narrow" for named test files, "broad" for anything wider."""
    base = os.path.basename(name)
    module, rest = _python_module(name, args) or (None, [])
    if base in PYTEST or module == "pytest":
        return "narrow" if _names_files(_pytest_targets(args if base in PYTEST else rest)) else "broad"
    if module == "unittest":
        targets = [a for a in rest if not a.startswith("-")]
        return "narrow" if targets and targets[0] != "discover" else "broad"
    if base in OTHER_RUNNERS:
        return "broad"
    if base in ("npm", "pnpm", "yarn", "npx", "nx", "corepack") and \
            any(a in PACKAGE_TEST or a in OTHER_RUNNERS or a == "e2e" for a in args):
        return "broad"
    return None


def _normal(command):
    return " ".join(command.split())


def decide(command, role, verifies):
    """None to let the command through, else the refusal text."""
    if _normal(command) in {_normal(v) for v in verifies if v}:
        return REVIEWER if role == "reviewer" else WORKER
    found = []
    try:
        walk_text(command, {}, lambda name, args, env: found.append(classify(name, args)))
    except Refused:
        return None                      # an unparsable command is the command gate's to refuse, not this one's
    if role == "reviewer" and any(found):
        return REVIEWER
    if role == "worker" and "broad" in found:
        return WORKER
    return None


def role_of(shown):
    """"reviewer", "worker", or None for a task the harness did not create."""
    task = shown.get("task") or {}
    if not str(task.get("idempotency_key") or "").startswith(KEY_PREFIX):
        return None
    claimed = [e for e in shown.get("events") or [] if e.get("kind") == "claimed"]
    if claimed and (claimed[-1].get("payload") or {}).get("source_status") == "review":
        return "reviewer"
    return "worker"


def board_db():
    """The board the harness's tasks live on: a pinned `HERMES_KANBAN_DB`, else the default board of the Hermes
    root (every profile shares it; a profile's own HERMES_HOME is not the root)."""
    return Path(os.environ.get("HERMES_KANBAN_DB") or Path.home() / ".hermes" / "kanban.db")


def board(task, db=None):
    """The task's idempotency key and its `claimed` events, read-only from the board database: `hermes kanban show
    --json` does not print the key. None when the task or the database is not there."""
    path = Path(db) if db else board_db()
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as conn:
            row = conn.execute("SELECT idempotency_key FROM tasks WHERE id = ?", (task,)).fetchone()
            if row is None:
                return None
            events = [{"kind": kind, "payload": json.loads(payload) if payload else {}} for kind, payload in conn.execute(
                "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind = 'claimed' ORDER BY id", (task,))]
    except (sqlite3.Error, ValueError):
        return None
    return {"task": {"id": task, "idempotency_key": row[0]}, "events": events}


def machine_verifies():
    try:
        from ..settings import config
        return tuple(p.verify for p in config.load().projects.values() if getattr(p, "verify", None))
    except Exception:
        return ()


def respond(payload, board=board, verifies=None):
    if payload.get("tool_name") != TOOL:
        return "{}"
    task = (payload.get("extra") or {}).get("kanban_task_id") or ""
    command = (payload.get("tool_input") or {}).get("command") or ""
    if not task or not command:
        return "{}"
    if decide(command, "reviewer", ()) is None:     # runs no test runner at all: nothing to read, nothing to refuse
        return "{}"
    verifies = machine_verifies() if verifies is None else verifies
    shown = board(task)
    role = role_of(shown) if shown else None
    if role is None:
        return "{}"
    refusal = decide(command, role, verifies)
    return json.dumps({"action": "block", "message": refusal} if refusal else {})


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    print(respond(payload) if isinstance(payload, dict) else "{}")


if __name__ == "__main__":
    main()
