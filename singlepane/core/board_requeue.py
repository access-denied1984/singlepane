"""`singlepane board-requeue <task id>`: put a board task the unblock-loop breaker parked in `triage` back in the work
pool (triage -> todo -> ready when its parents are done), unchanged.

The Hermes CLI has no such move: `promote` takes only todo/blocked and `specify` rewrites the task with a model; this
calls the same database function `specify` ends with, without the rewrite. Use it after the reason for the repeated
blocks is settled (a decision comment, a new assignee), or the task comes back. The function lives in Hermes, so the
code runs on the interpreter Hermes itself runs on (its launcher's `exec <python> -I -c ...` line)."""
import os
import re
import subprocess
import sys
from pathlib import Path

TASK_ID = re.compile(r"t_[0-9a-f]")
LAUNCHER_PYTHON = re.compile(r"^exec (\S*python3) ", re.MULTILINE)
CODE = """
import sys
sys.path.insert(0, '{home}/hermes-agent')
sys._hermes_pin_default_home = True
import hermes_bootstrap  # noqa: F401
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
with kbc.connect_closing() as conn:
    moved = kb.specify_triage_task(conn, sys.argv[1], author='orchestrator')
    status = kb.get_task(conn, sys.argv[1]).status
print(f'{{sys.argv[1]}}: {{status}}' if moved else f'{{sys.argv[1]}}: not in triage ({{status}}), left as it is')
"""


def hermes_python(home):
    launcher = Path(home) / "hermes-agent" / ".hermes" / "bin" / "hermes"
    try:
        found = LAUNCHER_PYTHON.search(launcher.read_text())
    except OSError:
        found = None
    python = found.group(1) if found else ""
    return python if python and os.access(python, os.X_OK) else None


def run(args):
    if len(args) != 1:
        print("usage: singlepane board-requeue <task id>", file=sys.stderr)
        return 2
    task = args[0]
    if not TASK_ID.match(task):
        print(f"board-requeue: not a task id: {task}", file=sys.stderr)
        return 2
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    python = hermes_python(home)
    if not python:
        print(f"board-requeue: no Hermes python in {home}/hermes-agent/.hermes/bin/hermes", file=sys.stderr)
        return 1
    return subprocess.run([python, "-I", "-c", CODE.format(home=home), task]).returncode
