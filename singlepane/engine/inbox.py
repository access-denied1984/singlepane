"""The owner's inbox: `engine inbox`, `engine answer <reference> <option> [text]`, `engine chat <reference>`.

No second store: an entry is the last `asked` entry of a reference's journal (written by run.py) with no step or start recorded after it.
It shows the task, the question (`asked`: a step, or `<step>: round limit`), the options, the PR and the last output of a
role, read from the journal and the facts.

The options are the keys of the recorded `options` (an ask of the settings' `on`, e.g. `reviewer: round limit`); a question
with none (`owner yes on merge`, a result nothing routes) takes the results the settings know for that step: its `passes`
and the `on` routes `<step>: <result>`. An answer is one journal entry the replay of decide.py already understands, then one
`step` runs at once; a task's workflow goes on from there. `chat` opens the session of the task's last role.
"""
import fcntl
import json
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass

from . import agents, api_json, epics, refs, run
from .per import PER
from .rounds import begun, last_ended
from .vocabulary import HELD, LIMIT, OWNER_ACTIONS, RETRY, STOP
from .journal import NOTICES, Journal
from .store import NOT_READ
from .agent import FAILED
from .scheme_flow import SchemeFlow


SEEN = "seen"           # the one answer to a notice


class AnswerError(Exception):
    """The owner's answer or chat cannot be done; the message says why."""


class BadOption(AnswerError):
    """The answer is not one of the question's options; `options` are the ones it has."""

    def __init__(self, message, options):
        super().__init__(message)
        self.options = options


@dataclass(frozen=True)
class Option:
    id: str
    label: str
    detail: str = ""
    recommended: bool = False


@dataclass(frozen=True)
class Question:
    """What a role's `ask_owner` data holds, validated: the decision asked, what is and is not done, and the options."""
    text: str
    done: tuple[str, ...]
    not_done: tuple[str, ...]
    options: tuple[Option, ...]


@dataclass(frozen=True)
class Item:
    reference: str              # Ref.text()
    id: str                     # the reference's id; "0" for a notice of the daemon
    title: str
    step: str                   # what is asked: a step, or "<step>: round limit"
    options: list
    pr: str | None
    output: str                 # the last output of a role of the task
    head: str | None
    workflow: str = ""          # the reference's workflow ("" for a notice of the daemon)
    number: int | None = None   # the id as a number for a workflow with no prefix (a task), else None
    author: str = ""            # a mention: who wrote it
    text: str = ""              # a mention: what it says
    url: str = ""               # a mention: where to read it
    question: Question | None = None    # a role's structured question, when its data holds a valid one
    recommended: str | None = None      # the option (a role's option id, or a key of the settings' ask) to show first
    kind: str = "question"              # "question", "merge" (a step of kind `ask` that delivers) or "notice" (a daemon's entry of journal 0)


def _bounded(value, longest):
    return isinstance(value, str) and 0 < len(value) <= longest


def _lines(value, longest):
    """The tuple of lines of a `done` / `not_done` value (absent: none), or None when it is no list of bounded texts."""
    if value is None:
        return ()
    return tuple(value) if isinstance(value, list) and all(_bounded(line, longest) for line in value) else None


def question_of(loaded, data):
    """The `Question` that a role's `ask_owner` data holds (C3), or None when it holds no valid one: the bounds are the `inbox.*` settings."""
    if not isinstance(data, dict):
        return None
    done, not_done = _lines(data.get("done"), line_max := loaded.value("inbox.line_max")), _lines(data.get("not_done"), line_max)
    raw = data.get("options")
    if not (_bounded(data.get("question"), loaded.value("inbox.question_max")) and done is not None and not_done is not None
            and isinstance(raw, list) and 1 <= len(raw) <= loaded.value("inbox.options_max")):
        return None
    options = []
    for one in raw:
        if not isinstance(one, dict):
            return None
        detail, recommended = one.get("detail", ""), one.get("recommended", False)
        if not (isinstance(one.get("id"), str) and re.fullmatch(loaded.value("inbox.option_id"), one["id"])
                and _bounded(one.get("label"), loaded.value("inbox.label_max"))
                and isinstance(detail, str) and len(detail) <= loaded.value("inbox.detail_max") and isinstance(recommended, bool)):
            return None
        options.append(Option(one["id"], one["label"], detail, recommended))
    if len({o.id for o in options}) != len(options) or sum(o.recommended for o in options) > 1:
        return None
    return Question(data["question"], done, not_done, tuple(options))


def asked_question(loaded, entries, asked):
    """The structured question behind the open ask `asked` (`{asked: <step>}` with no options of the settings), or None: the ask shows as
    today. It is that of the latest entry of the step before the ask in the round, written by a role with a result nothing passes; None
    when that data holds no valid question, or an entry of the step came after the ask."""
    if asked is None or asked.get("options"):
        return None
    step = asked["asked"]
    at = next((i for i in range(len(entries) - 1, -1, -1) if entries[i] is asked or entries[i] == asked), None)
    if at is None or any(e.get("step") == step for e in entries[at + 1:]):
        return None
    start = last_ended(entries) + 1
    entry = next((e for e in reversed(entries[start:at]) if e.get("step") == step), None)
    if entry is None or entry.get("source") != "role" or entry.get("result") in (FAILED, *loaded.value(f"roles.{run.role_of_entry(entry)}.passes", [])):
        return None
    return question_of(loaded, entry.get("data"))


def workflow_of(engine, ref):
    return run.workflow_of(engine, ref)


def open_ask(entries):
    """The last `asked` entry that no step or start has followed, else None."""
    for index in range(len(entries) - 1, -1, -1):
        if "step" in entries[index] or "started" in entries[index]:
            return None
        if "asked" in entries[index]:
            return entries[index]
    return None


def open_notice(entries):
    """The last `notice` entry (a step waiting on a fact, e.g. a busy checkout) that no step or start has followed, else None. It asks nothing: it
    holds no step, and the next step entry hides it."""
    for entry in reversed(entries):
        if "step" in entry or "started" in entry:
            return None
        if "notice" in entry:
            return entry
        if "asked" in entry:
            return None
    return None


def facts_of(engine, ref, entries, read):
    """`(facts, PR)` of `ref`: read from the host, or with `read(reference)` (its stored `store.Entry`, None when it has none) from what
    the daemon read last: `(None, None)` when that is nothing yet. A closed task has no PR asked for."""
    if read is None:
        facts = run.read(engine, ref, entries)
        return facts, None if facts.closed else run.pr_of(engine, ref, run.works_on_of(engine, ref).branch(engine, facts))
    entry = read(ref.text())
    return (entry.facts, entry.pr) if entry is not None else (None, None)


def notice_item(engine, ref, entries, read=None):
    """The inbox row of a notice: what the reference waits for, no options; None when its task is closed."""
    notice = open_notice(entries)
    if notice is None:
        return None
    if read is None:
        facts = run.read(engine, ref, entries)
    else:
        entry = read(ref.text())
        facts = entry.facts if entry is not None else None
        if facts is None:
            return Item(ref.text(), ref.id, f"{ref.name()} ({NOT_READ})", notice["notice"], [], None, "", notice.get("head"), ref.workflow,
                        api_json.number_of(engine.loaded, ref))
    if facts.closed:
        return None
    return Item(ref.text(), ref.id, facts.title, notice["notice"], [], None, "", notice.get("head"), ref.workflow, api_json.number_of(engine.loaded, ref))


def held(asked):
    """Whether `asked` (an entry, or None) is a question of the daemon or the guard: nothing is stepped until it is answered."""
    return asked is not None and asked.get("source") in HELD


def qid_of(ref, entries):
    """`<ref>@<k>`, `k` the absolute index of the open question among `entries`; None when nothing is asked."""
    for index in range(len(entries) - 1, -1, -1):
        if "step" in entries[index] or "started" in entries[index]:
            return None
        if "asked" in entries[index]:
            return f"{ref}@{index}"
    return None


def step_of(asked):
    return asked["asked"].partition(": ")[0]


def node_of(workflow, asked):
    """The step an owner's action on the question `asked` is written for: a scheme's node by its whole id (`replay.retry_target` finds what
    a limit ask retries), also under a daemon's or guard's `<node>: <why>`; an old workflow's by `step_of`."""
    if not isinstance(workflow, SchemeFlow):
        return step_of(asked)
    name = asked["asked"]
    about = name.rpartition(": ")[0]
    return about if name not in workflow.scheme.nodes and about in workflow.scheme.nodes else name


def asking_flow(engine, ref, entries):
    """The flow a question was asked by: a scheme's, the round's pinned one (a pin this engine cannot serve: the current one)."""
    workflow = workflow_of(engine, ref)
    if not isinstance(workflow, SchemeFlow):
        return workflow
    pinned = run.flow_of(engine, ref, entries)
    return workflow if isinstance(pinned, run.Outcome) else pinned


def own_options(workflow, asked):
    """What the question itself offers: the recorded ask's options, else the step's passes and routes of the settings."""
    return workflow.own_options(asked["asked"], asked)


def actions_of(engine, workflow, asked):
    """The settings' `inbox.actions` that apply to this question (a retry needs a step of the workflow)."""
    wanted = [a for a in engine.loaded.value("inbox.actions", []) if a in OWNER_ACTIONS]
    return [a for a in wanted if a != RETRY or workflow.retryable(node_of(workflow, asked))]


def options_of(engine, ref, asked):
    workflow = workflow_of(engine, ref)
    return list(dict.fromkeys(own_options(workflow, asked) + actions_of(engine, workflow, asked)))


def last_output(engine, entries):
    """What the owner is shown with a question: the output of the last role that answered (a role that carries `replies` before one that
    does not: the reviewer after it must not hide what is about to be posted), then the latest result of each code host step of the round
    (whether the checks ran, what was posted)."""
    roles = engine.loaded.names("roles")
    outputs = [e for e in entries[last_ended(entries) + 1:] if run.role_of_entry(e) in roles]
    chosen = next((e for e in reversed(outputs) if "replies" in (e.get("data") or {})), outputs[-1] if outputs else None)
    lines = []
    if chosen:
        data = f" {json.dumps(chosen['data'], ensure_ascii=False)}" if chosen.get("data") else ""
        lines.append(f"{chosen['step']}: {chosen['result']}{data}")
    latest, flow = {}, epics.flow_of(engine)
    for entry in entries[last_ended(entries) + 1:]:
        if "step" in entry and flow.node_kind(entry["step"]) == "codehost":
            latest[entry["step"]] = entry
    if chosen and "replies" in (chosen.get("data") or {}):
        lines += [f"{step}: {entry['result']}" for step, entry in latest.items()]
    return "\n".join(lines)


def task_number(ref):
    """The tracker's number of a reference to a task: the id of its workflow's references is the number."""
    return int(ref.id)


def journal_of(engine, ref):
    return Journal(ref.repository, ref.name(), engine.state)


def recommended_of(workflow, asked, question):
    """What the owner is pointed to: the option a role's question recommends, else the `recommended` of the settings' ask."""
    if question is not None:
        return next((o.id for o in question.options if o.recommended), None)
    if isinstance(asked.get("options"), list):          # a scheme's ask node recorded it
        return asked.get("recommended") or None
    route = getattr(workflow, "on", {}).get(asked["asked"])
    return route.get("recommended") if isinstance(route, dict) else None


def kind_of(asked):
    """`merge` for a step of kind `ask` that delivers (one the settings may pass by `auto_yes`), else `question`."""
    spec = run.STEPS.get(step_of(asked))
    return "merge" if spec is not None and spec.kind == "ask" and spec.auto_yes else "question"


def item_of(engine, ref, entries, read=None):
    """The entry of an open question; with `read` (see `facts_of`) nothing is read from the tracker or the code host."""
    asked = open_ask(entries)
    if asked is None:
        return None
    question = asked_question(engine.loaded, entries, asked)
    more = {"question": question, "recommended": recommended_of(workflow_of(engine, ref), asked, question), "kind": kind_of(asked)}
    if refs.idle(engine.loaded, engine.repository, ref, entries):       # not stepped: nothing is read from the code host for it
        return Item(ref.text(), ref.id, ref.name(), asked["asked"], options_of(engine, ref, asked), None,
                    asked.get("shows") or last_output(engine, entries), asked.get("head"), ref.workflow, api_json.number_of(engine.loaded, ref), **more)
    facts, pr = facts_of(engine, ref, entries, read)
    if facts is None:
        return Item(ref.text(), ref.id, f"{ref.name()} ({NOT_READ})", asked["asked"], options_of(engine, ref, asked), None,
                    asked.get("shows") or last_output(engine, entries), asked.get("head"), ref.workflow, api_json.number_of(engine.loaded, ref), **more)
    if facts.closed:
        return None
    return Item(ref.text(), ref.id, facts.title, asked["asked"],
                options_of(engine, ref, asked), pr.url if pr else None, asked.get("shows") or last_output(engine, entries),
                asked.get("head"), ref.workflow, api_json.number_of(engine.loaded, ref),
                *((facts.mention.author, facts.mention.body, facts.mention.url) if facts.mention else ()), **more)


def find(engine, ref, read=None):
    """The inbox entry of reference `ref`, or None when nothing is asked of the owner."""
    return item_of(engine, ref, journal_of(engine, ref).read(), read)


def listing(state, engine_of, read=None):
    """Every entry of the journals under `state`; `engine_of(repository)` is the repository's engine (None: skip it). `read(reference)`
    is the stored `Entry` of a reference: the facts and the PR are taken from it and the host is not asked."""
    items = []
    for repository, name in Journal.all(state, notices=True):
        entries = Journal(repository, name, state).read()
        asked = open_ask(entries)
        if name != NOTICES and (engine := engine_of(repository)) is not None:
            try:
                idle = refs.idle(engine.loaded, repository, (found := refs.of_name(engine.loaded, repository, name)), entries)
            except ValueError:
                idle = None
            if idle and begun(live := entries[last_ended(entries) + 1:]) and not any(e.get("action") == STOP for e in live):
                items.append(Item(found.text(), found.id, found.name(), idle, [], None, "", None, found.workflow,
                                  api_json.number_of(engine.loaded, found)))     # shown once; the open question below stays answerable
        if not asked and name != NOTICES and open_notice(entries):
            if (engine := engine_of(repository)) is not None:
                try:
                    ref = refs.of_name(engine.loaded, repository, name)
                except ValueError:
                    continue
                if item := notice_item(engine, ref, entries, read):
                    items.append(item)
            continue
        if not asked:
            continue
        if name == NOTICES:     # the daemon's own notice (it belongs to no reference): nothing to look up, `seen` is its one answer
            items.append(Item(f"{repository}#{NOTICES}", NOTICES, "daemon", asked["asked"], [SEEN], None, asked.get("reason", ""), None, kind="notice"))
            continue
        engine = engine_of(repository)
        if engine is None:
            continue
        try:
            ref = refs.of_name(engine.loaded, repository, name)
        except ValueError:      # a journal no workflow of the settings names: nothing to ask
            continue
        if item := find(engine, ref, read):
            items.append(item)
    return items


def render(items):
    lines = []
    for item in items:
        lines += [f"{item.reference}  {item.title}", f"  asked: {item.step}", f"  options: {', '.join(item.options) or 'none'}",
                  f"  pr: {item.pr or 'none'}", f"  last output: {item.output or 'none'}",
                  *([f"  from: {item.author}", f"  text: {item.text}", f"  url: {item.url}"] if item.text else []),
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


def stale_fact(engine, ref, asked, entries):
    """The first fact (`head`, `commit`, or a `per` fact of the workflow that answers go stale on) whose value now is not the one the question recorded,
    else None. A question that recorded no `commit` is of an older engine: nothing is compared."""
    if "commit" not in asked:
        return None
    facts, workflow = run.read(engine, ref, entries), asking_flow(engine, ref, entries)
    now = {"head": facts.head, "commit": run.approved_commit(workflow, engine, facts, asked["asked"])}
    now.update({fact: PER[fact](facts, workflow.round_of(facts, entries)[0]) for fact in (asked.get("per") or {})
                if fact not in now and fact in workflow.per_facts() and PER[fact].answers_stale})    # `commit` of `per` is not the approved one
    return next((fact for fact, value in now.items()
                 if (asked.get(fact) if fact in ("head", "commit") else asked["per"][fact]) != value), None)


def under_question(engine, qid, write):
    """The one path of an answer: under the task's step lock, `write(ref, entries)` runs only when `qid` is still the open question and
    its facts are still the ones it recorded, then the daemon is woken. `AnswerError("already answered")` when `qid` is not open."""
    from . import daemon        # the daemon imports this module
    reference, _, _ = qid.rpartition("@")
    try:
        ref = refs.parse(engine.loaded, reference)
    except ValueError:
        raise AnswerError(f"{qid!r} is not a question of {engine.repository}") from None
    if ref.repository != engine.repository:
        raise AnswerError(f"{qid!r} is not a question of {engine.repository}")
    journal = journal_of(engine, ref)
    with step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        if qid_of(ref.text(), journal.read()) != qid:
            raise AnswerError("already answered")
        entries = journal.read()
        if (changed := stale_fact(engine, ref, open_ask(entries), entries)) is not None:
            raise AnswerError(f"stale: {changed} changed")
        write(ref, entries)
    daemon.wake(engine.state, ref.text())


def parse_qid(qid):
    """`(repository, name, index)` of `<repository>#<name>@<index>`; `name` is the journal's (`0`: the repository's notices, which no reference
    names, so `refs.parse` is not used). ValueError when `qid` has not that form."""
    reference, at, index = qid.rpartition("@")
    repository, hash_, name = reference.rpartition("#")
    if not (at and hash_ and repository and name and index.isdigit()):
        raise ValueError(f"{qid!r} is not a question: <repository>#<name>@<index>")
    return repository, name, int(index)


def see_notice(engine, qid, option):
    """Answer a notice of journal 0 (`seen`): one `seen` entry closes it. `AnswerError("already answered")` when `qid` is not the open one."""
    repository, _, _ = parse_qid(qid)
    if repository != engine.repository:
        raise AnswerError(f"{qid!r} is not a question of {engine.repository}")
    if option != SEEN:
        raise BadOption(f"{option!r} is not an option of the notice (options: {SEEN})", [SEEN])
    journal = Journal(repository, NOTICES, engine.state)
    with step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        entries = journal.read()
        if qid_of(f"{repository}#{NOTICES}", entries) != qid:
            raise AnswerError("already answered")
        journal.append({"step": open_ask(entries)["asked"], "result": SEEN, "source": "owner"})


def answer_qid(engine, qid, option, text=None):
    """The one path of an answer (API, bot, CLI): recorded only when `qid` is still the open question (see `under_question`)."""
    try:
        if parse_qid(qid)[1] == NOTICES:
            return see_notice(engine, qid, option)
    except ValueError:
        raise AnswerError(f"{qid!r} is not a question of {engine.repository}") from None
    under_question(engine, qid, lambda ref, entries: record(engine, ref, option, text))


def record_choice(engine, qid, option_id, text):
    """The answer to a role's structured question (the `answer_qid` path): the option `option_id`, or the owner's own `text`, goes to the
    role as a retry of its step with the choice as data. `BadOption` when `option_id` is none of the question's options."""
    def write(ref, entries):
        asked = open_ask(entries)
        question = asked_question(engine.loaded, entries, asked)
        if question is None:
            raise AnswerError(f"{asked['asked']!r} holds no question with options")
        chosen = next((o for o in question.options if o.id == option_id), None) if option_id is not None else None
        if option_id is not None and chosen is None:
            ids = [o.id for o in question.options]
            raise BadOption(f"{option_id!r} is not an option of the question (options: {', '.join(ids)})", ids)
        if chosen is None and not text:
            raise AnswerError("an answer needs an option or a text")
        data = {**({"option": chosen.id, "label": chosen.label} if chosen else {}), **({"text": text} if text else {})}
        step = node_of(asking_flow(engine, ref, entries), asked)
        journal_of(engine, ref).append({"step": step, "result": RETRY, "action": RETRY, "head": asked.get("head"), "source": "owner", "data": data})
    under_question(engine, qid, write)


def stop_task(engine, ref):
    """The owner's Stop of a running task (C5), under the step lock: one `stopping` entry listing every unfinished process handle,
    durable before anything is signalled (the daemon then signals and finishes it); with no process the terminal stop at once.
    `AnswerError` when the round has ended, or a stop is already recorded."""
    from . import daemon        # the daemon imports this module
    journal = journal_of(engine, ref)
    with step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        entries = journal.read()
        live = entries[last_ended(entries) + 1:]
        if not begun(live):
            raise AnswerError("the task has no running round")
        if run.stopping_of(entries) or any(e.get("action") == STOP for e in live):
            raise AnswerError("already stopping")
        handles = [{"step": step, "handle": handles[-1]} for step, started in run.unfinished(live).items()
                   if (handles := [e["handle"] for e in started if e.get("handle")])]
        if handles:
            journal.append({"stopping": handles, "source": "owner"})
        else:
            journal.append({"action": STOP, "aborted": [], "reason": "stopped by the owner", "source": "owner"})
    daemon.wake(engine.state, ref.text())


def answer(engine, ref, option, text=None):
    """Answer the open question of reference `ref` (through `answer_qid`) and run one step; its `Outcome`."""
    qid = qid_of(ref.text(), journal_of(engine, ref).read())
    if qid is None:
        raise AnswerError(f"nothing is asked of the owner on {ref.text()}")
    answer_qid(engine, qid, option, text)
    return run.step(engine, ref)


def record(engine, ref, option, text=None):
    """Write the owner's answer into the journal of `ref` (the daemon, when one runs, moves the workflow on)."""
    journal = journal_of(engine, ref)
    asked = open_ask(journal.read())
    if asked is None:
        raise AnswerError(f"nothing is asked of the owner on {ref.text()}")
    options = options_of(engine, ref, asked)
    if option not in options:
        raise BadOption(f"{option!r} is not an option of {asked['asked']!r} (options: {', '.join(options) or 'none'})", options)
    data = {"text": text} if text else None
    if option not in own_options(workflow_of(engine, ref), asked):       # an action of the settings
        step = node_of(asking_flow(engine, ref, journal.read()), asked)
        entry = {"step": step, "result": option, "action": option, "head": asked.get("head"), "source": "owner"}
    elif isinstance(asked["options"], dict) and asked["options"]:      # an ask of the settings: `<step>: <result>`, or a bare event
        step, _, result = asked["asked"].partition(": ")
        entry = {"step": step, "answer": option, "head": asked.get("head"), "source": "owner"}
        if result:
            entry["result"] = result
    else:                                                   # the step's (or the ask node's) own result is the answer
        entry = {"step": asked["asked"], "result": option, "head": asked.get("head"), "source": "owner"}
    if asked.get("commit") is not None:                      # the answer counts for that local commit only
        entry["commit"] = asked["commit"]
    if asked.get("per"):                                     # and for the values of the workflow's `per` facts it was asked at
        entry["per"] = asked["per"]
    if data:
        entry["data"] = data
    journal.append(entry)


class NoSession(AnswerError):
    """No role of the task has recorded an agent session (yet)."""


def chat_target(engine, ref):
    """`(model, session, folder)` of reference `ref`: its last role's session, the model that role ran with and where it ran
    (`folder` None when unknown)."""
    entries = journal_of(engine, ref).read()
    roles = engine.loaded.names("roles")
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if run.role_of_entry(entry) in roles and entry.get("session"):
            break
    else:
        raise NoSession(f"no agent session is recorded for {ref.text()}")
    begun = next((e for e in reversed(entries[:index]) if e.get("started") == entry["step"] and e.get("model")), {})
    model = begun.get("model", "")
    if not model:
        raise AnswerError(f"the model of {entry['step']} is not recorded: no provider to open its session with")
    return model, entry["session"], begun.get("folder")


def chat_command(engine, ref):
    """`(argv, env, folder)` that opens the agent session of `ref`: its last role's, as the chosen adapter's `chat` says;
    `env` is what the adapter adds to the environment, `folder` where the role ran (None when unknown)."""
    model, session, folder = chat_target(engine, ref)
    return agents.chat_argv(engine.loaded, model, session), agents.agent_env(engine.loaded, model), folder


def chat_argv(engine, ref):
    """The command that opens the agent session of `ref`."""
    return chat_command(engine, ref)[0]
