"""The owner's inbox: `engine inbox`, `engine answer <reference> <option> [text]`, `engine chat <reference>`.

No second store: an entry is an `asked` entry of a reference's journal (written by run.py) with no step or start of its token recorded after
it; the branches of a fork each have their own, named by its qid.
It shows the task, the question (`asked`: a step, or `<step>: round limit`), the options, the PR and the last output of a
role, read from the journal and the facts.

The options are the keys of the recorded `options` (an ask of the settings' `on`, e.g. `reviewer: round limit`); a question
with none (`owner yes on merge`, a result nothing routes) takes the options of its ask node. An answer is one journal entry the interpreter's replay already understands, then one
`step` runs at once; a task's workflow goes on from there. `chat` opens the session of the task's last role.
"""
import fcntl
import json
import re
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass

from . import agents, api_json, epics, orphans, pin, refs, run
from . import entries as entries_module
from .per import PER
from .rounds import begun, last_ended, stopped_round
from .vocabulary import HELD, OWNER_ACTIONS, REPIN, RESTART, RETRY, STOP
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
class Custom:
    """An option of an ask that is no question: a button that answers with the engine action `action` and `text` as the owner's own answer."""
    key: str                # "c:<n>", the n-th option of the ask
    label: str
    detail: str
    recommended: bool
    action: str
    text: str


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
    reason: str | None = None           # why a role's ask is no question
    custom: tuple = ()                  # the `Custom` options of such an ask
    branch: str = ""                    # the token of the fork's branch that asks; "" for the main token
    qid: str = ""                       # the question's id; "" for a row that asks nothing


QUESTION_KEYS = ("question", "text", "ask", "prompt")
OPTIONS_KEYS = ("options", "choices")
ID_KEYS = ("id", "key", "value")
LABEL_KEYS = ("label", "title", "text", "name")
DETAIL_KEYS = ("detail", "description")
NESTED_KEYS = ("data", "metadata", "question", "summary", "text", "ask")     # where a role puts the whole ask


class _Unreadable(Exception):
    """Why an ask is no question."""


def _first(found, keys):
    return next((found[key] for key in keys if found.get(key) is not None), None)


def _json_in(value):
    """`value`, or the JSON object a text holds (alone, fenced or among prose); None when there is none."""
    if not isinstance(value, str):
        return value if isinstance(value, dict) else None
    for brace in re.finditer(r"\{", value):
        try:
            return json.JSONDecoder().raw_decode(value, brace.start())[0]
        except (ValueError, RecursionError):
            continue
    return None


def _holder(value, depth=3):
    """The object of `value` that has the options, with the question and lines written beside it; None when none has."""
    found = _json_in(value)
    if found is None or any(key in found for key in OPTIONS_KEYS):
        return found
    for key in NESTED_KEYS if depth else ():
        if (inner := _holder(found.get(key), depth - 1)) is not None:
            beside = {k: found[k] for k in ("question", "done", "not_done", "recommended", "recommendation") if k in found and k != key}
            return {**beside, **inner}
    return None


def _raw_options(ask):
    """The options of an ask as a list of objects `{id, label, detail, recommended}`, whatever keys and form the role used."""
    raw = _first(ask, OPTIONS_KEYS)
    if isinstance(raw, dict):
        raw = [{"id": key, **(one if isinstance(one, dict) else {"label": one})} for key, one in raw.items()]
    if not isinstance(raw, list):
        return None
    named = _first(ask, ("recommended", "recommendation"))
    found = []
    for one in raw:
        if isinstance(one, str):
            one = {"label": one}
        if not isinstance(one, dict):
            found.append({})
            continue
        ident, detail, recommended = _first(one, ID_KEYS), _first(one, DETAIL_KEYS), one.get("recommended", False)
        found.append({"id": ident, "label": _first(one, LABEL_KEYS), "detail": "" if detail is None else detail,
                      "recommended": True if named is not None and named == ident else recommended})
    return found


def _bounded(loaded, value, setting, what):
    if not (isinstance(value, str) and value):
        raise _Unreadable(f"{what} is not a text")
    if len(value) > loaded.value(f"inbox.{setting}"):
        raise _Unreadable(f"{what} is longer than inbox.{setting}")
    return value


def _lines(loaded, ask, key):
    """The tuple of lines of a `done` / `not_done` value (absent: none; one text: one line)."""
    value = ask.get(key)
    value = [] if value is None else [value] if isinstance(value, str) else value
    if not isinstance(value, list):
        raise _Unreadable(f"`{key}` is not a list of texts")
    return tuple(_bounded(loaded, line, "line_max", f"a line of `{key}`") for line in value)


def _question(loaded, data):
    ask = _holder(data) or _json_in(data) or {}
    text = _first(ask, QUESTION_KEYS)
    if text is None:
        raise _Unreadable("the data holds no `question`")
    text = _bounded(loaded, text, "question_max", "`question`")
    raw = _raw_options(ask)
    if not raw:
        raise _Unreadable("the data holds no `options`")
    if len(raw) > loaded.value("inbox.options_max"):
        raise _Unreadable("there are more options than inbox.options_max")
    options = []
    for number, one in enumerate(raw, 1):
        label = _bounded(loaded, one.get("label"), "label_max", f"the label of option {number}")
        ident = one.get("id")
        if ident is None:       # a bare text: it is its own id when the pattern takes it
            ident = label if re.fullmatch(loaded.value("inbox.option_id"), label) else f"option-{number}"
        if not (isinstance(ident, str) and re.fullmatch(loaded.value("inbox.option_id"), ident)):
            raise _Unreadable(f"the id of option {number} does not match inbox.option_id")
        detail, recommended = one["detail"], one["recommended"]
        if not (isinstance(detail, str) and len(detail) <= loaded.value("inbox.detail_max")):
            raise _Unreadable(f"the detail of option {number} is no text within inbox.detail_max")
        if not isinstance(recommended, bool):
            raise _Unreadable(f"`recommended` of option {number} is not true or false")
        options.append(Option(ident, label, detail, recommended))
    if len({o.id for o in options}) != len(options):
        raise _Unreadable("two options have the same id")
    if sum(o.recommended for o in options) > 1:
        raise _Unreadable("more than one option is recommended")
    return Question(text, _lines(loaded, ask, "done"), _lines(loaded, ask, "not_done"), tuple(options))


def question_of(loaded, data):
    """The `Question` that a role's `ask_owner` data holds (C3), or None when it holds no valid one: the bounds are the `inbox.*` settings."""
    try:
        return _question(loaded, data)
    except _Unreadable:
        return None


def _role_ask(loaded, entries, asked):
    """The role's entry behind the open ask `asked` (`{asked: <step>}` with no options of the settings): the latest entry of the step
    before the ask in the round, written by a role with a result nothing passes. None when there is none, or an entry of the step came
    after the ask."""
    if asked is None or asked.get("options"):
        return None
    step = asked["asked"]
    at = next((i for i in range(len(entries) - 1, -1, -1) if entries[i] is asked or entries[i] == asked), None)
    if at is None or any(e.get("step") == step for e in entries[at + 1:]):
        return None
    start = last_ended(entries) + 1
    entry = next((e for e in reversed(entries[start:at]) if e.get("step") == step), None)
    if entry is None or not entries_module.is_role_source(entry) or entry.get("result") in (FAILED, *loaded.value(f"roles.{entries_module.role_of(entry, loaded.names('roles'))}.passes", [])):
        return None
    return entry


def asked_question(loaded, entries, asked):
    """The structured question behind the open ask `asked` (see `_role_ask`), or None."""
    entry = _role_ask(loaded, entries, asked)
    return None if entry is None else question_of(loaded, entry.get("data"))


def unreadable_of(loaded, entries, asked, options):
    """`(reason, custom)` of a role's ask that is no question: why, and a `Custom` button per option it names, when the question's
    `options` have the setting `inbox.custom_option_action`. `(None, ())` for a question, and for an ask no role wrote."""
    entry = _role_ask(loaded, entries, asked)
    if entry is None:
        return None, ()
    try:
        _question(loaded, entry.get("data"))
        return None, ()
    except _Unreadable as error:
        reason = str(error)
    action, longest = loaded.value("inbox.custom_option_action"), loaded.value("inbox.label_max")
    custom = []
    for number, one in enumerate(_raw_options(_holder(entry.get("data")) or {}) or [] if action in options else []):
        ident, label, detail = ("" if one.get(key) is None else str(one[key]).strip() for key in ("id", "label", "detail"))
        if not (shown := label or ident):
            continue
        text = f"{ident}: {label}" if ident and label and ident != label else shown
        shown = shown if len(shown) <= longest else shown[:longest - 1] + "…"
        custom.append(Custom(f"c:{number}", shown, detail, one["recommended"] is True, action, text))
    return reason, tuple(custom)


def workflow_of(engine, ref):
    return run.workflow_of(engine, ref)


def _stops(entry):
    """Whether `entry` is the owner's stop, already while it is `stopping` processes: it closes every question."""
    return entry.get("action") == STOP or "stopping" in entry


def open_ask(entries):
    """The last `asked` entry that no step, start or stop has followed, else None."""
    for index in range(len(entries) - 1, -1, -1):
        if _stops(entries[index]) or "step" in entries[index] or "started" in entries[index]:
            return None
        if "asked" in entries[index]:
            return entries[index]
    return None


def _open(entries):
    """`[(index, entry)]` of the open questions, oldest first: per token the last `asked` entry that no step or start of that token has
    followed. The owner's stop, already while it is `stopping` processes, closes every one; the end of a round closes those of the branches."""
    found = {}
    for index, entry in enumerate(entries):
        if _stops(entry):
            found.clear()
        elif "ended" in entry:
            found = {token: one for token, one in found.items() if not token}
        elif "step" in entry or "started" in entry:
            found.pop(entries_module.closing_token(entry), None)
        elif "asked" in entry:
            found[entries_module.token_of(entry)] = (index, entry)
    return sorted(found.values(), key=lambda one: one[0])


def open_asks(entries):
    """Every open question's `asked` entry, oldest first (see `_open`)."""
    return [entry for _, entry in _open(entries)]


def qids_of(ref, entries):
    """`<ref>@<k>` of every open question, `k` the absolute index of its `asked` entry among `entries`."""
    return [f"{ref}@{index}" for index, _ in _open(entries)]


def sole_qid(ref, entries):
    """The qid an answer by reference means, None when nothing is asked; `AnswerError` when several questions are open."""
    found = qids_of(ref, entries)
    if len(found) > 1:
        raise AnswerError(f"several questions are open: {', '.join(found)}")
    return found[0] if found else None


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
    """The qid of the latest open question, None when nothing is asked."""
    return next(reversed(qids_of(ref, entries)), None)


def node_of(workflow, asked):
    """The step an owner's action on the question `asked` is written for: a scheme's node by its whole id (`replay.retry_target` finds what
    a limit ask retries), also under a daemon's or guard's `<node>: <why>`."""
    name = asked["asked"]
    about = name.rpartition(": ")[0]
    return about if workflow.node_kind(name) is None and workflow.node_kind(about) is not None else name


def asking_flow(engine, ref, entries):
    """The flow a question was asked by: a scheme's, the round's pinned one (a pin this engine cannot serve: the current one)."""
    workflow = workflow_of(engine, ref)
    if not isinstance(workflow, SchemeFlow):
        return workflow
    pinned = run.flow_of(engine, ref, entries)
    return workflow if isinstance(pinned, run.Outcome) else pinned


def own_options(workflow, asked):
    """What the question itself offers: the recorded ask's options, else the ask node's own."""
    return workflow.own_options(asked["asked"], asked)


def actions_of(engine, workflow, asked, entries=None):
    """The settings' `inbox.actions` that apply to this question (a retry needs a step of the workflow), then `repin` when the journal's
    `entries` are given, the workflow is a scheme's and the settings now hold another structure than the round's pin."""
    wanted = [a for a in engine.loaded.value("inbox.actions", []) if a in OWNER_ACTIONS]
    found = [a for a in wanted if a != RETRY or workflow.retryable(node_of(workflow, asked))]
    if entries is not None and workflow.repinnable() and pin.differs(pin.pin_of(entries), workflow.scheme):
        found.append(REPIN)
    return found


def task_actions(engine, ref, entries):
    """`(differs, actions)` of the task's page: whether the settings hold another structure than the pin, and the owner's actions (asking
    or not: `repin` whenever the pin differs; `retry` only under a question, where its node is known)."""
    workflow = workflow_of(engine, ref)
    differs = bool(workflow.repinnable() and pin.differs(pin.pin_of(entries), workflow.scheme))
    asks = open_asks(entries)
    if asks:
        return differs, actions_of(engine, workflow, asks[0], entries)
    found = [a for a in engine.loaded.value("inbox.actions", []) if a in OWNER_ACTIONS and a != RETRY]
    return differs, found + [REPIN] * differs + [RESTART] * restartable(engine, ref, entries)


def options_of(engine, ref, asked, entries=None):
    """The options of `asked`; `entries` (the journal's, read here when None) decide whether `repin` is offered."""
    workflow = workflow_of(engine, ref)
    entries = journal_of(engine, ref).read() if entries is None else entries
    return list(dict.fromkeys(own_options(workflow, asked) + actions_of(engine, workflow, asked, entries)))


def last_output(engine, entries):
    """What the owner is shown with a question: the output of the last role that answered (a role that carries `replies` before one that
    does not: the reviewer after it must not hide what is about to be posted), then the latest result of each code host step of the round
    (whether the checks ran, what was posted)."""
    roles = engine.loaded.names("roles")
    outputs = [e for e in entries[last_ended(entries) + 1:] if "step" in e and entries_module.role_of(e, roles) in roles]
    chosen = next((e for e in reversed(outputs) if "replies" in (e.get("data") or {})), outputs[-1] if outputs else None)
    lines = []
    if chosen:
        data = f" {json.dumps(chosen['data'], ensure_ascii=False)}" if chosen.get("data") else ""
        lines.append(f"{chosen['step']}: {chosen['result']}{data}")
    if chosen and "replies" in (chosen.get("data") or {}):
        latest, flow = {}, epics.flow_of(engine)
        for entry in entries[last_ended(entries) + 1:]:
            if "step" in entry and flow.action_kind(entry["step"]) == "codehost":
                latest[entry["step"]] = entry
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
    return None


def kind_of(workflow, asked):
    """`merge` for an ask node that delivers (one the settings may pass by `auto_yes`), else `question`."""
    node = node_of(workflow, asked)
    return "merge" if workflow.node_kind(node) == "ask" and workflow.auto_yes(node) else "question"


def items_of(engine, ref, entries, read=None):
    """The entries of the open questions of `ref`, oldest first; with `read` (see `facts_of`) nothing is read from the tracker or the code host."""
    found = _open(entries)
    if not found:
        return []
    idle = refs.idle(engine.loaded, engine.repository, ref, entries)       # not stepped: nothing is read from the code host for it
    facts, pr = (None, None) if idle else facts_of(engine, ref, entries, read)
    if facts is not None and facts.closed:
        return []
    title = ref.name() if idle else f"{ref.name()} ({NOT_READ})" if facts is None else facts.title
    mention = (facts.mention.author, facts.mention.body, facts.mention.url) if facts is not None and facts.mention else ()
    items = []
    for index, asked in found:
        token, options = entries_module.token_of(asked), options_of(engine, ref, asked, entries)
        own = [e for e in entries if entries_module.closing_token(e) in ("", token)] if token else entries     # a branch does not show another's
        question = asked_question(engine.loaded, entries, asked)
        reason, custom = unreadable_of(engine.loaded, entries, asked, options)
        items.append(Item(ref.text(), ref.id, title, asked["asked"], options, pr.url if pr else None,
                          asked.get("shows") or last_output(engine, own), asked.get("head"), ref.workflow,
                          api_json.number_of(engine.loaded, ref), *mention, question=question,
                          recommended=recommended_of(workflow_of(engine, ref), asked, question), kind=kind_of(workflow_of(engine, ref), asked), reason=reason,
                          custom=custom, branch=token, qid=f"{ref.text()}@{index}"))
    return items


def find(engine, ref, read=None):
    """The inbox entry of the latest question of reference `ref`, or None when nothing is asked of the owner."""
    return next(reversed(items_of(engine, ref, journal_of(engine, ref).read(), read)), None)


def listing(state, engine_of, read=None):
    """Every entry of the journals under `state`; `engine_of(repository)` is the repository's engine (None: skip it). `read(reference)`
    is the stored `Entry` of a reference: the facts and the PR are taken from it and the host is not asked."""
    items = []
    for repository, name in Journal.all(state, notices=True):
        entries = Journal(repository, name, state).listed()
        asks = open_asks(entries)
        if name != NOTICES and (engine := engine_of(repository)) is not None:
            try:
                idle = refs.idle(engine.loaded, repository, (found := refs.of_name(engine.loaded, repository, name)), entries)
            except ValueError:
                idle = None
            if idle and run.runs_something(engine, found) and begun(live := entries[last_ended(entries) + 1:], run.workflow_of(engine, found).on_end()) and not any(e.get("action") == STOP for e in live):
                items.append(Item(found.text(), found.id, found.name(), idle, [], None, "", None, found.workflow,
                                  api_json.number_of(engine.loaded, found)))     # shown once; the open question below stays answerable
        if not asks and name != NOTICES and open_notice(entries):
            if (engine := engine_of(repository)) is not None:
                try:
                    ref = refs.of_name(engine.loaded, repository, name)
                except ValueError:
                    continue
                if item := notice_item(engine, ref, entries, read):
                    items.append(item)
            continue
        if not asks:
            continue
        if name == NOTICES:     # the daemon's own notice (it belongs to no reference): nothing to look up, `seen` is its one answer
            asked, reference = asks[-1], f"{repository}#{NOTICES}"
            items.append(Item(reference, NOTICES, "daemon", asked["asked"], [SEEN], None, asked.get("reason", ""), None, kind="notice",
                              qid=qid_of(reference, entries)))
            continue
        engine = engine_of(repository)
        if engine is None:
            continue
        try:
            ref = refs.of_name(engine.loaded, repository, name)
        except ValueError:      # a journal no workflow of the settings names: nothing to ask
            continue
        if run.runs_something(engine, ref):
            items += items_of(engine, ref, entries, read)
    return items


def render(items):
    lines = []
    asked = Counter(item.reference for item in items if item.qid)
    for item in items:
        lines += [f"{item.reference}  {item.title}", *([f"  branch: {item.branch}"] if item.branch else []), f"  asked: {item.step}", f"  options: {', '.join(item.options) or 'none'}",
                  *([f"  not a question: {item.reason}"] if item.reason else []),
                  f"  pr: {item.pr or 'none'}", f"  last output: {item.output or 'none'}",
                  *([f"  from: {item.author}", f"  text: {item.text}", f"  url: {item.url}"] if item.text else []),
                  f"  question: {item.qid} (several are open: answer it by this id, in the inbox page or the bot)"
                  if item.qid and asked[item.reference] > 1 else f"  answer: vataga engine answer {item.reference} <option> [text]"]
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
    """The one path of an answer: under the task's step lock, `write(ref, entries, asked)` runs only when `qid` is still an open question and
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
        entries = journal.read()
        asked = dict(zip(qids_of(ref.text(), entries), open_asks(entries))).get(qid)
        if asked is None:
            raise AnswerError("already answered")
        if (changed := stale_fact(engine, ref, asked, entries)) is not None:
            raise AnswerError(f"stale: {changed} changed")
        write(ref, entries, asked)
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
    """The one path of an answer (API, bot, CLI): recorded only when `qid` is still an open question (see `under_question`)."""
    try:
        if parse_qid(qid)[1] == NOTICES:
            return see_notice(engine, qid, option)
    except ValueError:
        raise AnswerError(f"{qid!r} is not a question of {engine.repository}") from None
    if option == REPIN:         # the owner's action on the whole task, under its own lock
        from . import repin
        return repin.repin(engine, refs.parse(engine.loaded, qid.rpartition("@")[0]))
    under_question(engine, qid, lambda ref, entries, asked: record(engine, ref, option, text, asked))


def record_choice(engine, qid, option_id, text):
    """The answer to a role's structured question (the `answer_qid` path): the option `option_id`, or the owner's own `text`, goes to the
    role as a retry of its step with the choice as data. `BadOption` when `option_id` is none of the question's options."""
    def write(ref, entries, asked):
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
        journal_of(engine, ref).append({"step": step, "result": RETRY, "action": RETRY, "head": asked.get("head"), "source": "owner", "data": data,
                                        **_of(asked)})
    under_question(engine, qid, write)


def record_custom(engine, qid, key):
    """The answer by the `Custom` button `key` (the `answer_qid` path): its action with its text. `BadOption` when the ask has no such button."""
    def write(ref, entries, asked):
        _, custom = unreadable_of(engine.loaded, entries, asked, options_of(engine, ref, asked))
        chosen = next((c for c in custom if c.key == key), None)
        if chosen is None:
            keys = [c.key for c in custom]
            raise BadOption(f"{key!r} is not an option of the question (options: {', '.join(keys) or 'none'})", keys)
        record(engine, ref, chosen.action, chosen.text, asked)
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
        if not run.runs_something(engine, ref):
            raise AnswerError("the workflow of the task has no nodes: nothing runs")
        if not begun(live, workflow_of(engine, ref).on_end()):
            raise AnswerError("the task has no running round")
        if run.stopping_of(entries) or any(e.get("action") == STOP for e in live):
            raise AnswerError("already stopping")
        if handles := run.running_handles(live):
            journal.append({"stopping": handles, "source": "owner"})
        else:
            journal.append({"action": STOP, "aborted": [], "reason": "stopped by the owner", "source": "owner"})
    daemon.wake(engine.state, ref.text())


def orphaned_handles(engine, ref):
    """The handles of the task's unfinished processes now (what a daemon found at its start, to be stopped as orphans)."""
    entries = journal_of(engine, ref).read()
    return [h["handle"] for h in run.running_handles(entries[last_ended(entries) + 1:])]


def stop_orphaned(engine, ref, only=None):
    """The stop of a task whose daemon was gone longer than `daemon.orphan_grace`, as `stop_task` writes it but from the engine: one
    `stopping` entry (the reason `daemon gone`) listing every unfinished process handle. Whether it was written: nothing is, when no
    process is unfinished or a stop is recorded already. With `only`, just the handles named there (those found at the daemon's start)."""
    journal = journal_of(engine, ref)
    with step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        entries = journal.read()
        live = entries[last_ended(entries) + 1:]
        if run.stopping_of(entries) or any(e.get("action") == STOP for e in live) or not (handles := [h for h in run.running_handles(live) if only is None or h["handle"] in only]):
            return False
        journal.append({"stopping": handles, "source": "engine", "reason": orphans.REASON})
    return True


def restartable(engine, ref, entries):
    """Whether the owner may start the task again: its last round ended by their stop (the stop entry is written; a `stopping` still
    signalling processes is not yet an end), and no round has begun since."""
    return run.runs_something(engine, ref) and stopped_round(entries, workflow_of(engine, ref).on_end())


def restart_task(engine, ref):
    """The owner's restart of a stopped task, under the step lock: the entry `{"restart": true, "source": "owner"}` closes the round the stop ended,
    and the next decision starts a new one from the first node; the old rounds stay in the journal. `AnswerError` unless the last round ended by the stop."""
    from . import daemon        # the daemon imports this module
    journal = journal_of(engine, ref)
    with step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        entries = journal.read()
        if not restartable(engine, ref, entries):
            raise AnswerError("the task is not stopped: only a round that ended by the owner's stop can be started again")
        journal.append({"restart": True, "source": "owner"})
    daemon.wake(engine.state, ref.text())


def answer(engine, ref, option, text=None):
    """Answer the one open question of reference `ref` (through `answer_qid`) and run one step; its `Outcome`."""
    qid = sole_qid(ref.text(), journal_of(engine, ref).read())
    if qid is None:
        raise AnswerError(f"nothing is asked of the owner on {ref.text()}")
    answer_qid(engine, qid, option, text)
    return run.step(engine, ref)


def _of(asked):
    """What an owner's retry of a branch's question says: whose it answers (it has no token: it acts on the task)."""
    token = entries_module.token_of(asked)
    return {"of": token} if token else {}


def record(engine, ref, option, text=None, asked=None):
    """Write the owner's answer to the question `asked` (None: the latest open one) into the journal of `ref` (the daemon, when one runs,
    moves the workflow on)."""
    journal = journal_of(engine, ref)
    asked = asked or next(reversed(open_asks(journal.read())), None)
    if asked is None:
        raise AnswerError(f"nothing is asked of the owner on {ref.text()}")
    options = options_of(engine, ref, asked)
    if option not in options:
        raise BadOption(f"{option!r} is not an option of {asked['asked']!r} (options: {', '.join(options) or 'none'})", options)
    data = {"text": text} if text else None
    entries = journal.read()
    if option == STOP and option not in own_options(workflow_of(engine, ref), asked) \
            and (handles := run.running_handles(entries[last_ended(entries) + 1:])):     # another branch's agent: stopped before the round ends
        journal.append({"stopping": handles, "source": "owner", **({"data": data} if data else {})})
        return
    if option not in own_options(workflow_of(engine, ref), asked):       # an action of the settings
        step = node_of(asking_flow(engine, ref, journal.read()), asked)
        entry = {"step": step, "result": option, "action": option, "head": asked.get("head"), "source": "owner",
                 **(_of(asked) if option == RETRY else {})}
    elif isinstance(asked["options"], dict) and asked["options"]:      # an ask of the settings: `<step>: <result>`, or a bare event
        step, _, result = asked["asked"].partition(": ")
        entry = {"step": step, "answer": option, "head": asked.get("head"), "source": "owner"}
        if result:
            entry["result"] = result
    else:                                                   # the step's (or the ask node's) own result is the answer
        entry = {"step": asked["asked"], "result": option, "head": asked.get("head"), "source": "owner"}
    if "action" not in entry and (token := entries_module.token_of(asked)):      # the answer is the branch's own result
        entry["token"] = token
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
        if entries_module.role_of(entry, roles) in roles and entry.get("session"):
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
