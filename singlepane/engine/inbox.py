"""The owner's inbox: `engine inbox`, `engine answer <repository>#<task> <option> [text]`, `engine chat <repository>#<task>`.

No second store: an entry is the last `asked` entry of a task's journal (written by run.py) with no step recorded after it.
It shows the task, the question (`asked`: a step, or `<step>: round limit`), the options, the PR and the last output of a
role, read from the journal and the facts.

The options are the keys of the recorded `options` (an ask of the settings' `on`, e.g. `reviewer: round limit`); a question
with none (`owner yes on merge`, a result nothing routes) takes the results the settings know for that step: its `passes`
and the `on` routes `<step>: <result>`. An answer is one journal entry the replay of decide.py already understands, then one
`step` runs at once; a task's workflow goes on from there. `chat` opens the session of the task's last role.
"""
import fcntl
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass

from . import agents, run
from .decide import ACTIONS, LIMIT, RETRY, Workflow
from .journal import Journal


class AnswerError(Exception):
    """The owner's answer or chat cannot be done; the message says why."""


class BadOption(AnswerError):
    """The answer is not one of the question's options; `options` are the ones it has."""

    def __init__(self, message, options):
        super().__init__(message)
        self.options = options


@dataclass(frozen=True)
class Item:
    reference: str              # <repository>#<task>
    number: int
    title: str
    step: str                   # what is asked: a step, or "<step>: round limit"
    options: list
    pr: str | None
    output: str                 # the last output of a role of the task
    head: str | None


def workflow_of(engine):
    return engine.workflow or Workflow.from_settings(engine.loaded, "task")


def open_ask(entries):
    """The last `asked` entry that no step has followed, else None."""
    for index in range(len(entries) - 1, -1, -1):
        if "step" in entries[index]:
            return None
        if "asked" in entries[index]:
            return entries[index]
    return None


HELD = ("daemon", "guard")      # the sources of a question that stops a task's steps until the owner answers


def held(asked):
    """Whether `asked` (an entry, or None) is a question of the daemon or the guard: nothing is stepped until it is answered."""
    return asked is not None and asked.get("source") in HELD


def qid_of(ref, entries):
    """`<ref>@<k>`, `k` the absolute index of the open question among `entries`; None when nothing is asked."""
    for index in range(len(entries) - 1, -1, -1):
        if "step" in entries[index]:
            return None
        if "asked" in entries[index]:
            return f"{ref}@{index}"
    return None


def step_of(asked):
    return asked["asked"].partition(": ")[0]


def own_options(workflow, asked):
    """What the question itself offers: the recorded ask's options, else the step's passes and routes of the settings."""
    if asked.get("options"):
        return list(asked["options"])
    step = asked["asked"]
    found = sorted(workflow.passes.get(step, ()))
    prefix = f"{step}: "
    found += [key[len(prefix):] for key in workflow.on if key.startswith(prefix) and not key.endswith(LIMIT) and not isinstance(workflow.on[key], dict)]   # an ask is a question of its own, not an answer
    return list(dict.fromkeys(found))


def actions_of(engine, workflow, asked):
    """The settings' `inbox.actions` that apply to this question (a retry needs a step of the workflow)."""
    wanted = [a for a in engine.loaded.value("inbox.actions", []) if a in ACTIONS]
    return [a for a in wanted if a != RETRY or step_of(asked) in workflow.steps]


def options_of(engine, asked):
    workflow = workflow_of(engine)
    return list(dict.fromkeys(own_options(workflow, asked) + actions_of(engine, workflow, asked)))


def last_output(engine, entries):
    roles = engine.loaded.names("roles")
    for entry in reversed(entries):
        if entry.get("step") in roles:
            data = f" {json.dumps(entry['data'], ensure_ascii=False)}" if entry.get("data") else ""
            return f"{entry['step']}: {entry['result']}{data}"
    return ""


def item_of(engine, number, entries):
    asked = open_ask(entries)
    if asked is None:
        return None
    task = engine.tracker.task(number)
    if task.state == "closed":
        return None
    pr = engine.host.pr_for_branch(engine.git.branch(task))
    return Item(f"{engine.repository}#{number}", number, task.title, asked["asked"],
                options_of(engine, asked), pr.url if pr else None, last_output(engine, entries),
                asked.get("head"))


def find(engine, number):
    """The inbox entry of task `number`, or None when nothing is asked of the owner."""
    return item_of(engine, number, Journal(engine.repository, number, engine.state).read())


def listing(state, engine_of):
    """Every entry of the journals under `state`; `engine_of(repository)` is the repository's engine (None: skip it)."""
    items = []
    for repository, number in Journal.tasks(state, notices=True):
        asked = open_ask(Journal(repository, number, state).read())
        if not asked:
            continue
        if number == 0:         # the daemon's own notice (it belongs to no task): nothing to look up, no answer to give
            items.append(Item(f"{repository}#0", 0, "daemon", asked["asked"], [], None, asked.get("reason", ""), None))
            continue
        engine = engine_of(repository)
        if engine is not None and (item := find(engine, number)):
            items.append(item)
    return items


def render(items):
    lines = []
    for item in items:
        lines += [f"{item.reference}  {item.title}", f"  asked: {item.step}", f"  options: {', '.join(item.options) or 'none'}",
                  f"  pr: {item.pr or 'none'}", f"  last output: {item.output or 'none'}",
                  f"  answer: singlepane engine answer {item.reference} <option> [text]"]
    return lines


@contextmanager
def step_lock(journal, wait):
    """The task's step lock (the file `run.step` holds), taken blocking for at most `wait` seconds; `AnswerError("busy")` after that."""
    path = journal.path.with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    with path.open("w") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise AnswerError("busy") from None
                time.sleep(0.02)
        yield


def answer_qid(engine, qid, option, text=None):
    """The one path of an answer (API, bot, CLI): under the task's step lock, the answer is recorded only when `qid` is still
    the open question, then the daemon is woken. `AnswerError("already answered")` when it is not."""
    from . import daemon        # the daemon imports this module
    reference, _, _ = qid.rpartition("@")
    repository, _, number = reference.rpartition("#")
    if repository != engine.repository or not number.isdigit():
        raise AnswerError(f"{qid!r} is not a question of {engine.repository}")
    journal = Journal(engine.repository, int(number), engine.state)
    with step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        if qid_of(reference, journal.read()) != qid:
            raise AnswerError("already answered")
        record(engine, int(number), option, text)
    daemon.wake(engine.state, reference)


def answer(engine, number, option, text=None):
    """Answer the open question of task `number` (through `answer_qid`) and run one step; its `Outcome`."""
    reference = f"{engine.repository}#{number}"
    qid = qid_of(reference, Journal(engine.repository, number, engine.state).read())
    if qid is None:
        raise AnswerError(f"nothing is asked of the owner on {reference}")
    answer_qid(engine, qid, option, text)
    return run.step(engine, number)


def record(engine, number, option, text=None):
    """Write the owner's answer into the journal of task `number` (the daemon, when one runs, moves the task on)."""
    journal = Journal(engine.repository, number, engine.state)
    asked = open_ask(journal.read())
    if asked is None:
        raise AnswerError(f"nothing is asked of the owner on {engine.repository}#{number}")
    options = options_of(engine, asked)
    if option not in options:
        raise BadOption(f"{option!r} is not an option of {asked['asked']!r} (options: {', '.join(options) or 'none'})", options)
    data = {"text": text} if text else None
    if option not in own_options(workflow_of(engine), asked):       # an action of the settings
        entry = {"step": step_of(asked), "result": option, "action": option, "head": asked.get("head"), "source": "owner"}
    elif asked["options"]:                                    # an ask of the settings: `<step>: <result>`, or a bare event
        step, _, result = asked["asked"].partition(": ")
        entry = {"step": step, "answer": option, "head": asked.get("head"), "source": "owner"}
        if result:
            entry["result"] = result
    else:                                                   # the step's own result is the answer
        entry = {"step": asked["asked"], "result": option, "head": asked.get("head"), "source": "owner"}
    if data:
        entry["data"] = data
    journal.append(entry)


class NoSession(AnswerError):
    """No role of the task has recorded an agent session (yet)."""


def chat_target(engine, number):
    """`(model, session, folder)` of task `number`: its last role's session, the model that role ran with and where it ran
    (`folder` None when unknown)."""
    entries = Journal(engine.repository, number, engine.state).read()
    roles = engine.loaded.names("roles")
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("step") in roles and entry.get("session"):
            break
    else:
        raise NoSession(f"no agent session is recorded for {engine.repository}#{number}")
    begun = next((e for e in reversed(entries[:index]) if e.get("started") == entry["step"] and e.get("model")), {})
    model = begun.get("model", "")
    if not model:
        raise AnswerError(f"the model of {entry['step']} is not recorded: no provider to open its session with")
    return model, entry["session"], begun.get("folder")


def chat_command(engine, number):
    """`(argv, env, folder)` that opens the agent session of task `number`: its last role's, as the chosen adapter's `chat` says;
    `env` is what the adapter adds to the environment, `folder` where the role ran (None when unknown)."""
    model, session, folder = chat_target(engine, number)
    return agents.chat_argv(engine.loaded, model, session), agents.agent_env(engine.loaded, model), folder


def chat_argv(engine, number):
    """The command that opens the agent session of task `number`."""
    return chat_command(engine, number)[0]
