"""`singlepane architect-split <task id> <card ref> <why>`: hand a card that is too big to the architect and leave.

Writes the board task with its comments and a brief into a scratch folder, runs the architect (read-only, on Sonnet)
detached from the caller, so a webhook session that calls it can end at once; when the draft is written it pins a note
on the owner's corkboard. Tracker writes still wait for the owner's yes. `HARNESS_ARCHITECT` overrides the architect
command (tests); it gets the brief path as its argument. `HARNESS_SPLIT_DIR` overrides the scratch folder."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import approvals

TASK_ID = re.compile(r"t_[0-9a-f]")
BRIEF = """Split {ref} into stacked cards: {why}
Read-only: do not write to the tracker, GitHub or the board, do not change code.

Inputs: the card as briefed on the board with its decisions, {dir}/card.md; the work committed so far on the
worktree named in its first line (git log there). Card language, layout and wording rules are the project's own:
the AGENTS.md of that worktree and its task template (for example .forgejo/issue_template/task.md), then the
project's team standard if the worktree has one; card_max_lines and card_forbidden words come from
`singlepane project-setting <project> card_max_lines` and `singlepane project-setting <project> card_forbidden` when set.
Where none of them names a limit, say so in one line and keep each card to about 35 lines. Keep every contract detail
of the card to the part that needs it; a detail that fits no part is a gap to report, not to drop.

Write {dir}/split.md: card A keeps {ref} (new title) and the committed work, card B (and C only if needed) stacked
on it, each with "Title: ..." then the sections of that layout, in the project's card language. Then one line:
which commits stay with A.
"""


def machine_env(environ):
    """The caller's environment as the machine's, not a worker's: without the Hermes profile and board fence."""
    return {k: v for k, v in environ.items() if not k.startswith("HERMES_")}


def card_text(task, env):
    shown = subprocess.run(["hermes", "kanban", "show", task, "--json"], capture_output=True, text=True, env=env)
    data = json.loads(shown.stdout)
    body = (data.get("task", data).get("body")) or ""
    lines = [body, "", "## Board comments (newest last)"]
    lines += [f"- {c.get('author')} : {c.get('body')}" for c in (data.get("comments") or [])[-8:]]
    return "\n".join(lines) + "\n"


def start(task, ref, why, environ=None):
    """Write the card and the brief, start the architect detached; returns the scratch folder."""
    environ = os.environ if environ is None else environ
    env = machine_env(environ)
    folder = Path(env.get("HARNESS_SPLIT_DIR") or Path.home() / ".hermes" / "cache" / "scratch" / f"split-{ref}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "card.md").write_text(card_text(task, env))
    (folder / "brief.md").write_text(BRIEF.format(ref=ref, why=why, dir=folder))
    root = str(Path(__file__).resolve().parents[2])
    child_env = {**env, "PYTHONPATH": os.pathsep.join(filter(None, [root, env.get("PYTHONPATH")]))}
    with open(folder / "architect.out", "w") as out:
        subprocess.Popen([sys.executable, "-m", "singlepane.core.architect_split", str(folder), ref, task],
                         stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                         env=child_env)
    return folder


def finish(folder, ref, task, environ=None):
    """The detached part: run the architect, then tell the owner whether the draft exists."""
    folder = Path(folder)
    environ = os.environ if environ is None else environ
    override = environ.get("HARNESS_ARCHITECT")
    brief = folder / "brief.md"
    if override:
        subprocess.run(["sh", "-c", f'{override} "$1"', "sh", str(brief)], env=environ)
    else:
        subprocess.run(["hermes", "chat", "-m", "sonnet", "-s", "architect", "-q", brief.read_text()], env=environ)
    split = folder / "split.md"
    if split.is_file() and split.stat().st_size:
        approvals.ask(f"harness:split:{task}", f"{ref}: черновик разбиения готов",
                      "Записать разбиение в трекер и продолжить задачу?", f"file://{split}", fresh=True)
    else:
        note = [f"{ref}: architect не написал разбиение, см. {folder}/architect.out",
                "--dedupe-key", f"harness:split-failed:{ref}"]
        subprocess.run(["hermes", "corkboard", "add", *note], env=environ)


def run(args):
    if len(args) != 3:
        print("usage: singlepane architect-split <task id> <card ref> <why>", file=sys.stderr)
        return 2
    task, ref, why = args
    if not TASK_ID.match(task):
        print(f"architect-split: not a task id: {task}", file=sys.stderr)
        return 2
    folder = start(task, ref, why)
    print(f"architect started for {ref}: {folder}")
    return 0


if __name__ == "__main__":
    finish(sys.argv[1], sys.argv[2], sys.argv[3])
