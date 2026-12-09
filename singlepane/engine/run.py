"""`singlepane engine step <repository>#<task>`: read the facts and the journal, decide, do one step, record it.

Nothing but the facts (tracker, code host, git) and the journal holds state; a step is one call and the engine may die
between any two lines of it. So:
- an outside action is recorded before (`{started, head, source}`) and after (`{step, result, head, source}`, the entry
  `decide.py` replays); a role also records its agent's handle right after starting it;
- a step found started but not finished is checked against the facts, not repeated: a role by its handle (running: wait;
  finished: read its result), an action by what it changed (a PR open, a PR merged); an action with nothing to look at
  is repeated, because every port action first looks whether it is done;
- one lock per reference: a second `step` of the same reference meanwhile does nothing and says so;
- what a reference works on is the registry entry its workflow names (`works_on.WORKS_ON`): its facts, its branch, the "what you work on" block of a role's prompt.
  Two references may work on one branch: a step takes the branch under a file lock (`{branch, run: taken}`), waits (`branch busy: <ref>`) while another
  runs on it, and gives it back (`released`) when its round waits on an ask or a fact and when it ends; `cleanup` leaves a worktree another round still keeps (`kept`).

A step kind is a registry entry: `KINDS` (kind -> `Kind`) and `STEPS` (step -> `StepSpec`: its kind and what it can do; a role is the kind `role`). The
kinds: `role` (an agent), `git`, `codehost` and `tracker` actions, and `ask` (a question for the owner; the entry
`{asked, options, head}` is what an inbox reads). What flows where (counts, orders, what a result leads to) is the
workflow of the settings; this module only does the step `decide` names.

The engine names an agent's handle and journals it before the agent starts, so a kill at any point leaves either no agent
(the adapter says `unknown` for the handle: the step starts again under a new one) or one known by its handle.

A step that changes the worktree (a writing role, `merge base`) pushes nothing: its result entry records `data: {commit, remote, folder}`
(the folder's HEAD after, the remote branch head when it started) and the step `push` publishes, over that remote head and never forced;
a question records the `commit` (and the `per` values) it was asked for, and its answer counts for them only.
A role's started entry records the `per` values of its node, and its result takes them from there, also after a restart (not `commit`: the role makes it).

A base conflict is left in the worktree by `merge base` (recorded as an aborted step, not a result); the settings route
`base conflict` to a role (shipped: the worker), whose prompt then says it resolves the unfinished merge; `merge base`
goes on after it. A write refused for a forbidden word (guard.py) aborts the step and asks the owner (`<step>: forbidden word`).
Step `checks` follows the setting `checks_from`: the code host's checks, the repository's `check` command run in the task's
worktree as a process of its own (adapters/command_check.py; its result is journalled with `data: {exit, head, tail}`), or both.
A task whose blocker has an open PR is stacked on it (`ports.stacking`): its branch starts from the blocker's branch and its PR
is opened against it; when the blocker's PR is no longer open the engine retargets the task's PR onto the repository's base
(step `retarget`) and merges the base in. A role's verdict `split` with `data.tasks` is asked of the owner (`worker: split`); on
yes the step `split task` creates them as sub-tasks through the tracker and the task ends.
When the task ends (any `End`), the engine's own work on it is cleaned up once (`cleanup`, a git action).
"""
import fcntl
import hashlib
import json
import string
import types
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from ..adapters.github.git_tools import git as run_git
from . import agents, epics, guard, probe, processes, providers, qa_scenarios, qa_verdict, refs, settings, settings_view, skills, targets
from . import pr_body as pr_body_text
from .agent import FINISHED, RESULT_FILE, UNKNOWN, AgentError
from . import entries as entries_module
from . import findings as findings_module
from . import flow as flow_module
from . import pin
from .pin import PinnedJournal
from .scheme_flow import SchemeFlow
from .decide import RETARGET_STEP, SPLIT_TASK, Workflow
from .decisions import Ask, End, Step, Wait
from .per import PER, entry_value, recorded_value
from .rounds import begun, last_ended
from .journal import Journal, state_root
from .ports import LockTimeout, PushRefused, RemoteMoved, StaleHead, read_facts, subject_id
from .rounds import stopping_of
from .vocabulary import CHECKOUT_BUSY, ENGINE_OWN, StepSpec
from .works_on import WORKS_ON


@dataclass
class Engine:
    loaded: object              # the settings
    repository: str
    tracker: object
    host: object
    git: object
    agent: object
    state: object = None        # the journal's root (None: the user's state directory)
    choose: object = providers.choose
    now: object = providers.now
    workflow: object = None     # None: the repository's workflow `task` of the settings
    command: object = None      # runs the repository's check command (adapters/command_check.py); None: on the user's state directory
    hold: bool = False          # nothing new is begun (`queue.mode`, a drain): only a step already started is finished or run again

    def __post_init__(self):
        if self.choose is providers.choose:          # the readings of the providers are noted under the state
            self.choose = partial(providers.choose, state=self.state if self.state is not None else state_root())


@dataclass(frozen=True)
class Outcome:
    decision: object            # Step (done or started), Wait, Ask or End
    result: str | None = None   # the journalled result of a step that ran
    note: str = ""
    more: bool = False          # another Step stays launchable (a fork's other branch)
    tokens: int = 1             # how many tokens are active


@dataclass(frozen=True)
class Done:
    result: str
    data: dict | None = None
    head: str | None = None     # the head the result counts for (None: read now)
    source: str = "engine"
    session: str | None = None
    usage: dict | None = None   # the tokens a role run used
    model: str | None = None    # the model a role ran on
    note: str = ""
    commit: str | None = None   # an owner's yes counts for this local commit only


@dataclass(frozen=True)
class Pending:
    note: str
    started: bool = False       # the step has just begun and goes on without the engine (an agent)


@dataclass(frozen=True)
class Aborted:
    reason: str                 # the action was refused, nothing happened


@dataclass(frozen=True)
class Kind:
    run: object                 # (ctx, step) -> Done | Pending | Aborted
    recover: object = None      # (ctx, step, started) -> Done | Pending | None (None: nothing to look at, run it again)
    ready: object = None        # (ctx, step) -> Pending | None; a Pending stops before anything is recorded or done


def flow_of_settings(loaded, name, repository=None):
    """The `Flow` of workflow `name` built from the settings alone: no engine, no host."""
    return Workflow.from_settings(loaded, name, STEPS, repository)


def workflow_of(engine, ref):
    """The current `Flow` of `ref`'s workflow: the scheme when the settings hold one, else the settings' `Workflow` (an injected one is
    given the live registry and roles it was built without)."""
    if engine.workflow is not None:
        if not isinstance(engine.workflow, Workflow):
            return engine.workflow
        return replace(engine.workflow, registry=engine.workflow.registry or STEPS, roles=engine.workflow.roles or frozenset(engine.loaded.names("roles")))
    if engine.loaded.is_scheme(engine.repository, ref.workflow):
        return SchemeFlow(engine.loaded.scheme(engine.repository, ref.workflow), settings.SettingsLive(engine.loaded, engine.repository), False)
    return flow_of_settings(engine.loaded, ref.workflow, engine.repository)


def flow_of(engine, ref, entries, journal=None):
    """The `Flow` that decides the round of `entries`: an old workflow as `workflow_of`; a scheme flow on the scheme the round's pin holds,
    else (no pin: scheme 0, spec §8) on the current one. A pin this engine cannot serve is an `Outcome` that waits, after one notice."""
    flow = workflow_of(engine, ref)
    if not isinstance(flow, SchemeFlow) or engine.workflow is not None:
        return flow
    found = pin.pin_of(entries)
    if found is None:
        return flow
    if (why := pin.refusal(found)) is not None:
        journal = journal or Journal(engine.repository, ref.name(), engine.state)
        note_once(journal, "pin refused", None)
        return Outcome(Wait("pin refused"), None, why)
    return SchemeFlow(pin.pinned_scheme(ref.workflow, found), flow.live, True)


def works_on_of(engine, ref):
    """The `WORKS_ON` entry the workflow of `ref` works on (its setting `works_on`)."""
    name = engine.loaded.workflow_value(ref.repository, ref.workflow, "works_on")
    if name not in WORKS_ON:
        raise ValueError(f"engine: the workflow {ref.workflow!r} of {ref.text()} has no works_on of the registry (it is {name!r})")
    return WORKS_ON[name]


class Ctx:
    def __init__(self, engine, ref, journal, entries, facts, workflow=None):
        self.engine, self.ref, self.journal, self.entries, self.facts = engine, ref, journal, entries, facts
        self.flow = workflow or workflow_of(engine, ref)
        self.round = self.flow.round_of(facts, entries)[0]
        self.loaded, self.tracker, self.host, self.git, self.agent = (
            engine.loaded, engine.tracker, engine.host, engine.git, engine.agent)
        self.works = works_on_of(engine, ref)
        self.task, self.subject, self.branch, self.model = facts.task, facts.subject, self.works.branch(engine, facts), None
        self.args = {}      # the arguments of the node being run (the scheme runner sets them)
        self.do = ""        # the action of the node being run or recovered: its name, unless a scheme's node names another by `do`
        self.via = ""       # the interrupt the step being run is an excursion for
        self.token = ""     # the token the step being run is for ("" = main): its entries carry it

    def source(self):
        """`(base_from, fetch)` of this reference's workflow: passed to every git call that reads the base."""
        return (self.loaded.workflow_value(self.ref.repository, self.ref.workflow, "base_from", "remote"),
                self.loaded.workflow_value(self.ref.repository, self.ref.workflow, "fetch", True))

    def folder_name(self):
        """Where the worktree of a reference that is no task goes: its workflow's `folder` with the id, else the reference's name."""
        template = self.loaded.workflow_value(self.ref.repository, self.ref.workflow, "folder")
        return template.format(id=self.ref.id) if template else self.ref.name()

    def local(self):
        """Whether this reference's workflow reads its base from the local branches: it asks no code host."""
        return self.source()[0] == "local"

    def fresh_head(self):
        if self.branch is None:         # a reference with no branch of its own (a PR to review): the head the facts read
            return self.facts.head
        if self.local():
            return self.git.branch_head(self.branch, "local")
        pr = self.host.pr_for_branch(self.branch)
        return pr.head if pr else self.host.branch_head(self.branch)

    def per(self, head):
        """`{fact: value}` of the facts the workflow's `per` names except `head`, as an entry made now records them."""
        now = replace(self.facts, head=head, commit=self.git.commit(self.branch))
        if SETUP in self.flow.per_facts() and not now.no_setup:
            now = replace(now, setup_mark=setup_mark(self.engine, self.works, now))       # read again: the step wrote its marker after the facts were read
        return {fact: recorded_value(fact, now, self.round) for fact in self.flow.per_facts() if fact != "head" and PER[fact].applies(now)}


# ---- tracker actions

TRACKER = {"take task": "taken", "task status: done": "done"}      # step -> the event of the settings' statuses
KEPT = "kept"       # the result of `cleanup` when another reference still uses the worktree
TAKEN, RELEASED = "taken", "released"       # `{branch, run}`: a reference running on a branch, and giving it back
PR_BODY = "pr_body"         # a journal entry `{pr_body: <digest of the text>, head}`: the body the PR has had since its last write
REVIEW_CHECKOUT = "review checkout"
CLOSE = "close task"        # closes the merged task in the tracker, with the reason of the setting `close_reason`


def needs_of(item):
    """The indices a part of a `split` verdict waits for: the integers of its `needs`."""
    found = item.get("needs")
    return [n for n in found if isinstance(n, int) and not isinstance(n, bool)] if isinstance(found, list) else []


def split_tasks(entries):
    """The tasks the last `split` verdict listed: `[{title, body}]` (a plain string is a title); [] when it listed none."""
    for entry in reversed(entries):
        found = (entry.get("data") or {}).get("tasks") if entry.get("result") == "split" else None
        if isinstance(found, list):
            tasks = [{"title": item, "body": "", "needs": []} if isinstance(item, str) else
                     {"title": item.get("title"), "body": item.get("body") or "", "needs": needs_of(item)} for item in found
                     if isinstance(item, str) or isinstance(item, dict)]
            return [task for task in tasks if isinstance(task["title"], str) and task["title"].strip()]
    return []


MEMBERS = {"tasks status: done": "done", "close tasks": "closed"}      # the steps that write every task of an epic that is in its branch -> what each ends as


def epic_members(ctx):
    """The tasks delivered into the epic's branch as of the head its delivering step delivered (a task added later is no one's of these)."""
    entry = next((e for e in reversed(ctx.entries) if epics.delivering(ctx.flow, e)), None)
    return epics.members_in(ctx.engine, ctx.branch, entry["head"], ctx.local()) if entry and entry.get("head") else ()


def members_run(ctx, step):
    return write_members(ctx, MEMBERS[step])


def run_members(ctx, node):
    return write_members(ctx, ctx.args["what"])


def write_members(ctx, what):
    """`done` on each task in the epic's branch, or closing each, and each read back; the ones that failed make the result `partial` (written again at the
    next step: a task already as wanted is skipped)."""
    failed = []
    for number in epic_members(ctx):
        try:
            found = ctx.tracker.task(number)
            if found.state == "closed":
                continue
            if what == "done":
                if found.status != "done":
                    ctx.tracker.set_status(number, "done")
                    if ctx.tracker.task(number).status != "done":
                        raise RuntimeError("the status was not read back as done")
            else:
                ctx.tracker.close(number, ctx.loaded.repository_value(ctx.engine.repository, "close_reason"))
                if ctx.tracker.task(number).state != "closed":
                    raise RuntimeError("the task was not read back as closed")
        except guard.Forbidden:
            raise
        except Exception as error:      # a tracker write or read failed: the others still go, this one is tried again
            failed.append({"task": number, "reason": str(error)})
    return Done("partial", {"failed": failed}, note=f"{len(failed)} of the epic's tasks were not written") if failed else Done("ok")


PART_QUEUED = "queue"      # the event of the settings' status of a part: the queue itself holds a task back while a blocker is open, so a part that needs others is queued too


def run_split(ctx, node):
    """The parts enter the queue in order: a blocker for each of a part's `needs`, every task the split task blocks blocked by every part, every part queued (one with `needs` waits on its blockers there), then the split task closed. Each write is read back; the ones that failed make the result `partial` (written
    again at the next step: what is already as wanted is skipped), and the split task stays open until every write stands."""
    tasks = split_tasks(ctx.entries)
    if not tasks:
        return Aborted("the split lists no tasks: data.tasks of the role's verdict is empty")
    parts = ctx.tracker.split(ctx.task.number, tasks)
    edges = [(parts[i], parts[need]) for i, task in enumerate(tasks) for need in task["needs"] if 0 <= need < len(parts) and need != i]
    edges += [(dependent, part) for dependent in ctx.tracker.blocking(ctx.task.number) for part in parts]
    failed = []

    def attempt(what, write, stands):
        try:
            write()
            if not stands():
                raise RuntimeError(f"{what} was not read back")
        except guard.Forbidden:
            raise
        except Exception as error:      # a tracker write or read failed: the others still go, this one is tried again
            failed.append({"task": what, "reason": str(error)})

    for number, blocker in edges:
        attempt(f"#{number} blocked by #{blocker}", lambda: ctx.tracker.add_blocker(number, blocker), lambda: blocker in ctx.tracker.blockers(number))
    for part in parts:
        attempt(f"#{part} status", lambda part=part: ctx.tracker.set_status(part, PART_QUEUED),
                lambda part=part: ctx.tracker.task(part).status == ctx.tracker.statuses[PART_QUEUED])
    if failed:
        return Done("partial", {"tasks": parts, "failed": failed}, note=f"{len(failed)} writes of the split were not made")
    reason = "split into " + ", ".join(f"#{part}" for part in parts)
    attempt("the split task closed", lambda: ctx.tracker.close(ctx.task.number, reason), lambda: ctx.tracker.task(ctx.task.number).state == "closed")
    return Done("partial", {"tasks": parts, "failed": failed}, note="the split task was not closed") if failed else Done("ok", {"tasks": parts})


ADD_MARKER = "<!-- singlepane add-tasks {subject} {generation} {index} -->"      # in the body of the task of one finding: how a retry finds it


def role_findings(ctx, role):
    """`(g, findings)` of the last verdict of `role`: `g` is the journal index of its entry; `(None, [])` when it gave none."""
    for index in range(len(ctx.entries) - 1, -1, -1):
        entry = ctx.entries[index]
        if entry.get("source") in entries_module.ROLE_SOURCES and ctx.flow.role_of_node(entry.get("step")) == role:
            found = (entry.get("data") or {}).get("findings")
            return index, found if isinstance(found, list) else []
    return None, []


def finding_task(finding, number, body_fields=("body",)):
    """`(title, body)` of the task of one finding. One without a title is not dropped: its first line of text names it. The body is the field `body`
    as it is and each other field of `body_fields` as a line `Name: value`, in the order of the list."""
    finding = finding if isinstance(finding, dict) else {"title": str(finding)}
    text = str(finding.get("body") or "")
    title = str(finding.get("title") or "").strip() or next((line.strip() for line in text.splitlines() if line.strip()), f"Finding {number}")
    lines = "\n".join(f"{name.title()}: {finding[name]}" for name in body_fields if name != "body" and finding.get(name))
    parts = [text if "body" in body_fields else "", lines]
    return title, "\n\n".join(part for part in parts if part)


def run_add_tasks(ctx, node):
    """Each finding of the last verdict of the role `args.from` becomes a sub-task of the subject, with the status of the event `args.status`; the subject
    stays open. The task of a finding is found by its marker before it is created, so a retry after a lost answer makes no second one; a new verdict has new
    markers. `args.body_fields` (default `["body"]`) names the fields of a finding that make the body; `args.parent` is `subject` (default: the task is
    attached to the subject) or `none` (it stands alone); `args.labels` (default none) are put on the new task. Attachment and status are read back; what failed makes the result `partial`. A retry sets no status on a task that is closed, taken or done."""
    role, event = ctx.args.get("from"), ctx.args.get("status", PART_QUEUED)
    if not role:
        return Aborted("add tasks: the node's args name no role in `from`")
    generation, findings = role_findings(ctx, role)
    if not findings:
        return Done("none")
    parent_of, labels, body_fields = ctx.args.get("parent", "subject"), ctx.args.get("labels") or [], ctx.args.get("body_fields") or ["body"]
    for name, value in (("labels", labels), ("body_fields", body_fields)):
        if not isinstance(value, list) or not all(isinstance(one, str) for one in value):
            return Aborted(f"add tasks: `{name}` must be a list of strings")
    labels, body_fields = tuple(labels), tuple(body_fields)
    if parent_of not in ("subject", "none"):
        return Aborted(f"add tasks: `parent` is {parent_of!r}, not subject or none")
    subject = subject_id(ctx.subject)
    parent = int(subject) if subject.isdigit() else subject      # an adapter takes the epic's id as the tracker names it
    tasks, failed = [], []
    for index, finding in enumerate(findings):
        marker = ADD_MARKER.format(subject=subject, generation=generation, index=index)
        title, body = finding_task(finding, index + 1, body_fields)
        what = f"finding {index + 1}"
        try:
            found = ctx.tracker.find_marked(marker)
            number = min(found) if found else ctx.tracker.create_task(title, f"{marker}\n\n{body}", labels)
            tasks.append(number)
            what = f"#{number}"
            if parent_of == "subject":
                ctx.tracker.attach(parent, number)
                if ctx.tracker.epic_of(number) != subject:
                    raise RuntimeError(f"the attachment to #{parent} was not read back")
            current = ctx.tracker.task(number)
            moved_on = current.state == "closed" or current.status in {ctx.tracker.statuses.get(e) for e in ("taken", "done")} - {None}
            if not (found and moved_on):
                ctx.tracker.set_status(number, event)
                if ctx.tracker.task(number).status != ctx.tracker.statuses[event]:
                    raise RuntimeError("the status was not read back")
        except guard.Forbidden:
            raise
        except Exception as error:      # a tracker write or read failed: the others still go, this one is tried again
            failed.append({"task": what, "reason": str(error)})
    if failed:
        return Done("partial", {"tasks": tasks, "failed": failed}, note=f"{len(failed)} of the findings' tasks were not written")
    return Done("ok", {"tasks": tasks})


def run_close(ctx, node):      # a task the code host closed with the merge is left as it is
    ctx.works.close(ctx.engine, ctx.facts, ctx.loaded.repository_value(ctx.engine.repository, "close_reason"))
    return Done("ok")


def run_set_status(ctx, node):
    ctx.works.set_status(ctx.engine, ctx.facts, ctx.args["status"])
    return Done("ok")


def tracker_run(ctx, step):
    if step in MEMBERS:
        return members_run(ctx, step)
    if step == SPLIT_TASK:
        return run_split(ctx, step)
    if step == CLOSE:
        return run_close(ctx, step)
    ctx.args = {"status": TRACKER[step]}
    return run_set_status(ctx, step)


# ---- git actions

def workspace(ctx, base=None):
    """The folder of the reference's worktree, made when missing: a task's by its folder setting, any other reference's by its workflow's."""
    if checked := epics.checkout_entry(ctx.entries):        # the run checked its target out: later steps work in that worktree
        return checked["folder"]
    if ctx.subject is not None:
        folder = ctx.works.folder(ctx.engine, ctx.facts) if ctx.works.folder else None
        if folder is None:
            return ctx.git.prepare(ctx.task, base or ctx.facts.base, *ctx.source())
        base_from, fetch = ctx.source()
        return ctx.git.worktree(ctx.branch, folder, targets.ref_of(repository_value(ctx, "remote"), base or ctx.facts.base, base_from), fetch=fetch)
    if ctx.branch is None and ctx.facts.pr is not None:      # a PR of somebody else: a detached worktree at exactly the head the facts read
        return ctx.git.checkout_commit(f"pull/{ctx.facts.pr}/head", ctx.facts.head, ctx.folder_name())
    base_from, fetch = ctx.source()
    start = targets.ref_of(ctx.loaded.repository_value(ctx.engine.repository, "remote"), base or ctx.facts.base, base_from)
    return ctx.git.worktree(ctx.branch, ctx.folder_name(), start, fetch=fetch)


def git_branch(ctx, step):
    """The worktree of the branch; for a task, first its target: the journalled one, else the repository's `base` resolved now, and
    recorded in the result as `data.target` so that a newer release branch never moves a task under way."""
    journal = ctx.args["journal_target"] if "journal_target" in ctx.args else ctx.do == "branch"
    if not journal or ctx.task is None:
        workspace(ctx)
        return Done("ok")
    if ctx.facts.epic is not None:
        return epic_member_branch(ctx)
    try:
        target = ctx.facts.target or targets.of_settings(ctx.loaded, ctx.engine.repository, ctx.ref.workflow, ctx.git, ctx.host)
    except targets.NoTarget as error:
        return Done("no target", note=f"{error}: set repositories.{ctx.engine.repository}.base to a branch, or to a glob that matches one")
    workspace(ctx, ctx.facts.wanted or target)
    return Done("ok", {"target": target})


def make_epic_branch(ctx, epic):
    """`(target, branch)` of `epic` with the branch made where the workflow reads its base from: chosen now when nobody has (journalled in the epic's journal),
    made when missing and published when that is the remote; a `Done("no target")` when the target cannot be known."""
    try:
        target, name = epics.choose(ctx.engine, ctx.ref, epic)
    except targets.NoTarget as error:
        return Done("no target", note=f"{error}: set repositories.{ctx.engine.repository}.base to a branch, or to a glob that matches one")
    base_from, _ = ctx.source()
    start = targets.ref_of(repository_value(ctx, "remote"), target, base_from)
    with ctx.git.integration_lock(ctx.loaded.value("daemon.lock_wait")):
        ctx.git.ensure_branch(name, start, base_from == "remote")
    return target, name


def epic_member_branch(ctx):
    """The branch of a member of an epic whose branch is its target: it starts from the epic branch. The task's own `data.target` stays the epic's
    target, which its statuses use."""
    made = make_epic_branch(ctx, ctx.facts.epic)
    if isinstance(made, Done):
        return made
    target, name = made
    stacked = ctx.facts.wanted not in ("", target, name)        # on a blocker's PR outside the epic: that rule is today's
    workspace(ctx, ctx.facts.wanted if stacked else name)
    return Done("ok", {"target": target, "epic": ctx.facts.epic, "epic_branch": name})


def git_epic_branch(ctx, step):
    """The step of an epic: its branch exists (the reference is the epic's id)."""
    made = make_epic_branch(ctx, ctx.ref.id)
    return made if isinstance(made, Done) else Done("ok", {"target": made[0], "epic_branch": made[1]})


def remote_head(ctx):
    """The head of the branch on the code host; None for a workflow that asks none."""
    return None if ctx.local() else ctx.host.branch_head(ctx.branch)


def pr_of(engine, ref, branch, loaded=None):
    """The open PR of `branch` for a workflow that has a code host, else None (a local workflow shows no PR and asks no host)."""
    if not branch or (loaded or engine.loaded).workflow_value(ref.repository, ref.workflow, "base_from", "remote") != "remote":
        return None
    return engine.host.pr_for_branch(branch)


def git_merge_base(ctx, step):
    folder = workspace(ctx)
    if ctx.works.sync and (stopped := ctx.works.sync(ctx, folder)) is not None:
        return stopped
    remote = remote_head(ctx)
    if ctx.git.merge_base(folder, ctx.facts.base, *ctx.source()) == "conflict":        # left in the folder for the role that the settings route it to
        return Aborted("the base conflicts: the merge is left unfinished in the worktree")
    return Done("ok", changed(ctx, folder, remote))


def changed(ctx, folder, remote):
    """`data` of a step that changed the worktree: the folder's HEAD now, the remote branch head when the step started, the folder.
    Nothing is pushed by it: the step `push` publishes."""
    return {"commit": ctx.git.commit(ctx.branch), "remote": remote, "folder": str(folder)}


def approval(ctx, step):
    """The answer of the ask step that approves `step`'s write, when the workflow lists it: its latest entry of the round, else None."""
    ask = ctx.flow.approver_of(step)
    if not ask:
        return None
    return next((e for e in reversed(ctx.round) if e.get("step") == ask and e.get("result") == "yes"), None)


def expected_remote(ctx):
    """The remote branch head the push goes over: the one the earliest step that changed the worktree since the last `push: ok`
    saw; for a result recorded before `data.remote` existed (the old code pushed it), the remote branch head now."""
    published = max((i for i, e in enumerate(ctx.entries) if flow_module.tagged(ctx.flow, [e], "publishes", "ok")), default=-1)
    since = [e for e in ctx.entries[published + 1:] if "step" in e]
    first = next((e for e in since if "remote" in (e.get("data") or {})), None)
    return first["data"]["remote"] if first else ctx.host.branch_head(ctx.branch)


def git_push(ctx, step):
    folder = workspace(ctx)
    commit = ctx.git.commit(ctx.branch)
    answer = approval(ctx, step)
    if answer is not None and answer.get("commit") is not None and answer["commit"] != commit:
        return Done("changed", {"approved": answer["commit"], "commit": commit}, head=ctx.facts.head)
    remote = ctx.host.branch_head(ctx.branch)
    if remote == commit:                                   # published already (the engine died after the push)
        return Done("ok", {"commit": commit}, head=commit)
    try:
        ctx.git.push(folder, expected_remote(ctx))
    except RemoteMoved as error:
        return Done("moved", {"reason": str(error)}, head=ctx.facts.head)
    return Done("ok", {"commit": commit}, head=commit)


def git_review_checkout(ctx, step):
    """The detached worktree of the PR at the head the facts read; the round's head for the review and its post."""
    try:
        workspace(ctx)
    except ValueError as error:         # the head moved on before it was fetched: the next step reads the new one
        return Aborted(str(error))
    return Done("ok", head=ctx.facts.head)


def git_checkout_target(ctx, step):
    """A detached worktree at the head of the run's target (the remote's or the local one per `base_from`), recorded as `{head, folder}`."""
    target = ctx.facts.wanted or ctx.facts.target
    if not target:
        return Done("no target", note="the run has no target to check out")
    if ctx.subject is not None and epics.pair(ctx.engine, ctx.ref.id):      # the epic's own worktree is its checkout: this one would move it
        return Done("no target", note="the epic has a branch of its own: nothing to check out")
    base_from, fetch = ctx.source()
    folder, commit = ctx.git.checkout_detached(targets.ref_of(repository_value(ctx, "remote"), target, base_from), ctx.folder_name(), fetch)
    return Done("ok", {"head": commit, "folder": folder}, head=commit)


def git_cleanup(ctx, step):
    if checked := epics.checkout_entry(ctx.entries):
        ctx.git.remove(None, checked["folder"])
    if ctx.subject is not None and ctx.works.folder and ctx.works.folder(ctx.engine, ctx.facts):
        if not epics.finished(ctx):      # an epic that did not end delivered keeps its branch and worktree: with `local` they hold the only copy of its tasks' work
            where = epics.kept_where(ctx)
            notice(ctx, f"cleanup: the branch {where['branch']} and its worktree {where['folder']} are kept: the epic was not delivered")
            return Done(KEPT, where)
        ctx.git.remove(ctx.branch, ctx.works.folder(ctx.engine, ctx.facts))
    elif ctx.subject is not None:
        ctx.git.cleanup(ctx.task)
    elif ctx.branch or ctx.facts.pr is not None:
        ctx.git.remove(ctx.branch, ctx.folder_name())
    return Done("ok")


def merge_text(ctx):
    """The message of a merge commit the engine makes: the setting `merge_message` of the task."""
    return ctx.loaded.repository_value(ctx.engine.repository, "merge_message").format(number=subject_id(ctx.subject), title=ctx.subject.title)


def notice(ctx, text):
    note_once(ctx.journal, text, ctx.facts.head)


def note_once(journal, text, head):
    """`{notice, head}` for the inbox, once: not again while the journal's last notice is this text for this head and no step entry came after it."""
    entries = journal.read()
    last = next((i for i in range(len(entries) - 1, -1, -1) if "notice" in entries[i]), None)
    if last is not None and entries[last]["notice"] == text and entries[last].get("head") == head \
            and not any("step" in e for e in entries[last + 1:]):
        return
    journal.append({"notice": text, "head": head, "source": "engine"})


def merged_locally(ctx, target, merged, head):
    return Done("ok", {"target": target, "merged": merged, "head": head}, head=head)


def git_merge_locally(ctx, step):
    """C5: under the integration lock, the checked head becomes a merge commit on the target (a compare-and-swap of the ref) and the main
    checkout's files follow. The journal gets `{started, old, new, checkout}` between the plan and the swap, so a kill is settled by `git_recover`."""
    target, head = ctx.facts.wanted or ctx.facts.target, ctx.facts.head
    if not target or not head:
        return Aborted("there is no target or no checked head to merge")
    wait = ctx.loaded.value("daemon.lock_wait")
    try:
        with epic_delivery(ctx) as stopped:
            if stopped is not None:
                return stopped
            with merge_lock(ctx.engine, target), ctx.git.integration_lock(wait):
                return merge_under_lock(ctx, step, target, head)
    except LockTimeout:
        return Pending(f"the integration lock is held (waited {wait}s)")


@contextmanager
def epic_delivery(ctx):
    """A member delivered into its epic's branch is delivered under the epic's lock, after the order is looked at again: yields the `Done`/`Pending` that
    stops the delivery (the epic was delivered or the branch changed meanwhile: `changed`; an earlier member is not in yet: wait), else None."""
    if ctx.works.recheck:           # the reference is itself delivered whole (an epic): its last read of its tasks and its branch head, under the epic's lock
        with epics.lock(ctx.engine, subject_id(ctx.subject)):
            found = ctx.works.recheck(ctx)
            if found is None:
                yield None
            elif found[0] == "changed":
                yield Done("changed", {"reason": found[1], "head": ctx.facts.head}, head=ctx.facts.head)
            else:
                yield Pending(found[1])
        return
    if not ctx.facts.in_epic_branch:
        yield None
        return
    with epics.lock(ctx.engine, ctx.facts.epic):
        found = epics.recheck(ctx)
        if found is None:
            yield None
        elif found[0] == "changed":
            yield Done("changed", {"reason": found[1], "wanted": ctx.facts.wanted}, head=ctx.facts.head)
        else:
            yield Pending(found[1])


def delivery_checkout(ctx, target):
    """The checkout a local merge updates: the epic's worktree for a member of an epic (made when missing), else the repository's own checkout."""
    if not ctx.facts.in_epic_branch:
        return ctx.git.main_checkout()
    folder = repository_value(ctx, "epic_folder").format(number=ctx.facts.epic)
    return ctx.git.worktree(target, folder, targets.ref_of(repository_value(ctx, "remote"), target, "local"), fetch=False)


def merge_under_lock(ctx, step, target, head):
    git, checkout = ctx.git, delivery_checkout(ctx, target)
    plan = git.prepare_merge(target, head, merge_text(ctx), ctx.loaded.repository_value(ctx.engine.repository, "require_up_to_date"), checkout)
    if plan.outcome == "already":
        return already_merged(ctx, step, target, head, plan.old, checkout)
    if plan.outcome == "busy":
        notice(ctx, f"{step}: {CHECKOUT_BUSY}")
        return Pending(f"{checkout} is not on {target} or has changes")
    if plan.outcome == "behind":
        return Done("behind", {"target": target, "old": plan.old}, head=head)
    if plan.outcome == "conflict":
        return Aborted(f"{head[:12]} conflicts with {target}: nothing was merged")
    ctx.journal.append({"started": step, "target": target, "old": plan.old, "new": plan.new, "checkout": checkout, "head": head,
                        "branch": ctx.branch, "source": "engine", **marks_token(ctx)})
    return settled_merge(ctx, target, head, plan.old, plan.new, git.apply_merge(target, plan.old, plan.new, checkout))


def settled_merge(ctx, target, head, old, new, found):
    if found == "moved":
        return Done("behind", {"target": target, "old": old}, head=head)
    if found == "applied":
        return merged_locally(ctx, target, new, head)
    return Done("checkout not updated", {"target": target, "old": old, "merged": new, "head": head,
                                         "reason": f"the target is {new} but the files of the checkout are not: reconcile them by hand, then retry"}, head=head)


def already_merged(ctx, step, target, head, now, checkout):
    """The head is in the target already (merged by an earlier run whose entry was lost, or by hand): `ok` when the checkout shows the target (or is
    not on it); else the last merge of this journal that began is settled; with none the owner is asked, nothing is overwritten."""
    if ctx.git.checkout_state(target, checkout) is not False:
        return merged_locally(ctx, target, now, head)
    begun = next((e for e in reversed(ctx.entries) if e.get("started") == step and "new" in e and e.get("target") == target), None)
    if begun is None:
        return settled_merge(ctx, target, head, now, now, "checkout not updated")
    return settled_merge(ctx, target, head, begun["old"], begun["new"], ctx.git.recover_merge(target, begun["old"], begun["new"], checkout))


def git_recover(ctx, step, started):
    """A `merge locally` found started: the last `{old, new}` it recorded is looked at under the lock (`recover_merge`); `not applied` runs the step again."""
    begun = [e for e in started if "new" in e]
    if ctx.do != "merge locally" or not begun:
        return None
    info = begun[-1]
    try:
        with ctx.git.integration_lock(ctx.loaded.value("daemon.lock_wait")):
            found = ctx.git.recover_merge(info["target"], info["old"], info["new"], info["checkout"])
    except LockTimeout:
        return Pending("the integration lock is held")
    if found == "not applied":
        return None
    return settled_merge(ctx, info["target"], info["head"], info["old"], info["new"], found)


def git_push_target(ctx, step):
    """The local target published to the remote: the commit the owner's yes approved (the local target head when its ask is not listed), as that exact
    commit, over the remote head just read. The target head must still be the approved one (another local merge since: `changed`), the remote head must be
    in it (else `diverged`: a question); a remote that moved meanwhile is `moved`."""
    target = ctx.facts.wanted or ctx.facts.target
    local = ctx.git.branch_head(target, "local")
    answer = approval(ctx, step)
    approved = answer["commit"] if answer is not None and answer.get("commit") else local
    if not local or approved != local:
        return Done("changed", {"approved": approved, "local": local}, head=ctx.facts.head)
    ctx.git.fetch(target)
    remote = ctx.git.branch_head(target, "remote")
    if remote is not None and remote != approved and not ctx.git.contains(remote, approved, False):
        return Done("diverged", {"target": target, "remote": remote, "local": approved,
                                 "reason": f"the remote {target} has commits the local one lacks: bring them in, then retry"}, head=ctx.facts.head)
    try:
        ctx.git.push_branch(target, approved, remote)
    except RemoteMoved as error:
        return Done("moved", {"reason": str(error)}, head=ctx.facts.head)
    except PushRefused as error:
        return Done("refused", {"target": target, "reason": str(error)}, head=ctx.facts.head)
    return Done("ok", {"remote_before": remote, "pushed": approved}, head=ctx.facts.head)


GIT = {"checkout target": git_checkout_target, "review checkout": git_review_checkout, "branch": git_branch, "pr branch": git_branch, "merge base": git_merge_base, "push": git_push, "cleanup": git_cleanup,
       "merge locally": git_merge_locally, "push target": git_push_target, "epic branch": git_epic_branch}


def git_run(ctx, step):
    return GIT[step](ctx, step)


# ---- code host actions

def checks_from(loaded, repository, workflow):
    """Where the checks of `workflow` come from: its own `checks_from`, else the repository's."""
    return loaded.workflow_value(repository, workflow, "checks_from") or loaded.repository_value(repository, "checks_from")


def command_runner(engine):
    if engine.command is None:
        from .adapters.command_check import CommandCheck
        engine.command = CommandCheck(launch_wait=engine.loaded.value("daemon.launch_wait", 30),
                                      launch_grace=engine.loaded.value("daemon.launch_grace", 5))
    return engine.command


def command_check(ctx):
    return command_runner(ctx.engine)


def host_checks(ctx, step):
    """`checks_from`: the code host's result (`codehost`); the repository's `check` command run in the task's worktree
    (`command`); both: the host first, a failed or pending host result ends the step, else the command decides."""
    head, source = ctx.facts.head, checks_from(ctx.loaded, ctx.engine.repository, ctx.flow.name)
    if not head:
        return Done("none", head=head)
    if source != "command":
        result = ctx.host.checks(head)
        if result == "pending":
            return Pending("checks are pending")
        if source == "codehost" or result == "failed":
            return Done(result, head=head)
    command = ctx.loaded.value(f"repositories.{ctx.engine.repository}.check")
    if not command and source == "command":
        return Done("none", head=head)                  # nothing ran: there is no command to run
    if not command:
        return Aborted(f"checks_from is {source!r} but [repositories.{ctx.engine.repository}] has no `check` command")
    folder = workspace(ctx)
    commit = ctx.facts.commit
    if ctx.works.exact_head and commit != head:
        return Done("changed", {"reason": f"the worktree is at {commit}, the head to check is {head}", "commit": commit}, head=head)
    if (why := unbound(ctx, folder, commit)) is not None:
        return Done("changed", {"reason": why, "commit": commit}, head=head)
    handle = uuid.uuid4().hex
    ctx.journal.append({"started": step, "handle": handle, "runs": "command", "folder": folder, "head": head, "commit": commit,
                        "branch": ctx.branch, "source": "engine", **marks_token(ctx)})   # known before the process exists
    command_check(ctx).start(handle, folder, command)
    return Pending(f"command {handle}", started=True)


def unbound(ctx, folder, commit):
    """Why a command's result would not be bound to the files it ran on, else None: the worktree's HEAD is not `commit` or the worktree has
    modified, staged or untracked files (ignored ones, `.venv`, do not count)."""
    now = ctx.git.commit(ctx.branch) if ctx.branch else run_git(folder, "rev-parse", "HEAD").strip()
    if now != commit:
        return f"HEAD is {now}, not {commit}"
    changes = run_git(folder, "status", "--porcelain").strip()
    return f"the worktree has uncommitted changes: {changes[:300]}" if changes else None


def command_recover(ctx, step, started):
    """The run a started entry names: still going (wait) or ended (its result, for the head it was started on)."""
    begun = [e for e in started if e.get("handle")]
    if not begun:
        return None
    if stopping_of(ctx.entries):
        return Pending("stopping")          # the owner stopped the round: no result is recorded for a run being stopped
    info, runner = begun[-1], command_check(ctx)
    state = runner.poll(info["handle"])
    if state == "unknown":
        return None             # the engine died before the process was started: nothing runs under this handle
    if state != "finished":
        return Pending(f"command {info['handle']} is running")
    found = runner.result(info["handle"])
    data = {"command": ctx.loaded.value(f"repositories.{ctx.engine.repository}.check"), **found}
    if found["exit"] is None:
        data["reason"] = "the command was killed or lost"
    if info.get("commit") is not None and (why := unbound(ctx, info["folder"], info["commit"])) is not None:
        return Done("changed", {**data, "reason": why}, info.get("head"))      # the files changed under it: never `passed`
    return Done("passed" if found["exit"] == 0 else "failed", data, info.get("head"))


def pr_body(ctx):
    """The PR's body from the settings' template and the journal of the current head."""
    value = lambda key: ctx.loaded.repository_value(ctx.engine.repository, key)
    number = subject_id(ctx.subject)
    closing = "" if ctx.facts.in_epic_branch or not number.isdigit() else ctx.tracker.closing_reference(int(number))       # what makes the tracker close the task on merge: not into an epic branch
    folder = ctx.works.folder(ctx.engine, ctx.facts) if ctx.works.folder else ctx.git.folder(ctx.task)
    return pr_body_text.render(value("pr_body"), ctx.entries, ctx.facts.head, ctx.subject, closing, value("pr_body_check_lines"), folder, str(Path.home()), ctx.flow)


def host_open_pr(ctx, step):
    body = pr_body(ctx)
    pr = ctx.host.open_pr(ctx.branch, ctx.facts.base, ctx.subject.title, body)
    ctx.journal.append({PR_BODY: pr_body_text.digest(body), "head": pr.head, "source": "engine"})
    return Done("ok", head=pr.head)


def merged_pr(number, pull):
    """`data` of a merge entry: the PR's number and URL (the report reads them)."""
    return {"pr": number, "pr_url": pull.url if pull is not None else None}


def sync_pr_body(ctx):
    """A PR that is open gets its body written again when the text changed (a new head, checks, a review): once per text."""
    if ctx.facts.pr is None or ctx.facts.head is None or ctx.facts.closed \
            or flow_module.tagged(ctx.flow, ctx.entries, "delivers", "ok"):
        return None
    body = pr_body(ctx)
    known = [e[PR_BODY] for e in ctx.entries if PR_BODY in e]
    if known and known[-1] == pr_body_text.digest(body):
        return None
    try:
        ctx.host.edit_pr(ctx.facts.pr, body)
    except guard.Forbidden as error:
        return refuse(ctx, "update PR body", error)
    ctx.journal.append({PR_BODY: pr_body_text.digest(body), "head": ctx.facts.head, "source": "engine"})
    return None


MERGE_SHAPE = {"merge": lambda pull: 1, "squash": lambda pull: 1, "rebase": lambda pull: pull.commits}      # the merge method -> how many first parents back from the merge commit the old target head is


def repository_value(ctx, key):
    return ctx.loaded.repository_value(ctx.engine.repository, key)


def host_merge(ctx, step):
    """The PR is merged into its base only over an up-to-date head (`require_up_to_date`: the target's head must be in the PR's head, else `behind`),
    by the code host's merge (`merge_via = host`; the target is checked after it) or by a merge commit the engine pushes over the exact target head (`push`)."""
    if ctx.facts.pr is None:
        return Aborted("there is no PR to merge")
    with epic_delivery(ctx) as stopped:
        return stopped if stopped is not None else host_merge_now(ctx, step)


def host_merge_now(ctx, step):
    with merge_lock(ctx.engine, ctx.facts.base):        # one merge into a target at a time: the next reads the target the last one left
        return merge_one(ctx, step)


def merge_one(ctx, step):
    pull = ctx.host.pr_for_branch(ctx.branch)           # read before the merge: its URL goes into the journal
    target, head = ctx.facts.base, ctx.facts.head
    fetch = ctx.source()[1]
    if repository_value(ctx, "merge_via") == "push":
        return host_push_merge(ctx, step, pull, target, head, fetch)
    old = ctx.host.branch_head(target)
    if repository_value(ctx, "require_up_to_date") and old and not ctx.git.contains(old, head, fetch):
        return Done("behind", {"target": target, "old": old}, head=head)
    ctx.journal.append({"started": step, "via": "host", "old": old, "target": target, "head": head, "branch": ctx.branch, "source": "engine", **marks_token(ctx)})
    try:
        ctx.host.merge(ctx.facts.pr, ctx.facts.head)
    except StaleHead as error:                          # the head moved: the owner's yes no longer counts
        return Aborted(str(error))
    return host_merged(ctx, ctx.facts.pr, pull, old, target, head)


def host_merged(ctx, number, pull, old, target, head):
    """`ok` when the merge commit is exactly `old` plus the PR (walking the shape of the merge method back from it lands on `old`), else `unchecked`:
    the target moved or was rewound meanwhile, or the host does not say what it made. The history is read from the host, not fetched."""
    merged = ctx.host.pr(number)
    data = {**merged_pr(number, pull), "target": target, "merged": merged.merge_commit or None}
    if old is None:
        return Done("ok", data, head=head)
    count = MERGE_SHAPE[repository_value(ctx, "merge_method")](merged)
    found = ctx.host.first_parents(merged.merge_commit, count) if merged.merge_commit and count > 0 else []
    if len(found) == count and count > 0 and found[-1] == old:
        return Done("ok", data, head=head)
    return Done("unchecked", {**data, "old": old, "found": found, "reason": f"the target was {old} when the merge began; the merge commit does not sit on it"}, head=head)


def host_push_merge(ctx, step, pull, target, head, fetch):
    """`merge_via = push`: the merge commit of exactly the target head just read and the approved head, pushed over that head (a lease on it: a target that
    moved anywhere, even to an ancestor of the merge commit, rejects the push). The PR is read right before and after the push."""
    if fetch:
        ctx.git.fetch(target, head)
    base = ctx.git.branch_head(target, "remote")
    if base is None:
        return Aborted(f"the remote has no branch {target}")
    if repository_value(ctx, "require_up_to_date") and not ctx.git.contains(base, head, False):
        return Done("behind", {"target": target, "old": base}, head=head)
    new = ctx.git.build_merge(base, head, merge_text(ctx))
    if new is None:
        return Aborted(f"{head[:12]} conflicts with {target}: nothing was merged")
    now = ctx.host.pr(ctx.facts.pr)
    if now.state != "open":
        return Done("closed", head=now.head)
    if now.head != head or now.base != target:
        return Done("changed", {"approved": head, "head": now.head, "base": now.base}, head=head)
    ctx.journal.append({"started": step, "via": "push", "base": base, "new": new, "approved": head, "target": target, "branch": ctx.branch, "source": "engine", **marks_token(ctx)})
    try:
        ctx.git.push_merge(target, base, new)
    except RemoteMoved as error:
        return Done("behind", {"target": target, "old": base, "reason": str(error)}, head=head)
    except PushRefused as error:
        return Done("refused", {"target": target, "reason": f"{error}: set repositories.{ctx.engine.repository}.merge_via = \"host\", or let this engine push to {target}"}, head=head)
    return pushed_merge(ctx, ctx.facts.pr, pull, target, new, head)


def pushed_merge(ctx, number, pull, target, new, approved):
    """The PR read back after the push: merged with the approved head -> `ok`; open still, or another head (it advanced during the push) -> `unchecked`."""
    now = ctx.host.pr(number)
    data = {**merged_pr(number, pull), "target": target, "merged": new}
    if now.state == "merged" and now.head == approved:
        return Done("ok", data, head=approved)
    return Done("unchecked", {**data, "approved": approved, "head": now.head, "state": now.state,
                              "reason": f"{new} was pushed to {target}, but the PR is {now.state} at {now.head} and the approved head is {approved}"}, head=approved)


def host_retarget(ctx, step):
    ctx.host.retarget(ctx.facts.pr, ctx.facts.wanted)
    return Done("ok", head=ctx.facts.head)


def generation(ctx, field):
    """`(index, result entry, snapshot)` of the round's last role result whose `data` carries `field` (`replies`): the index of the entry in
    the journal names the generation; the snapshot is the one its role's started entry recorded. None when no role result carries it."""
    roles, start = ctx.loaded.names("roles"), last_ended(ctx.entries) + 1
    for index in range(len(ctx.entries) - 1, start - 1, -1):
        entry = ctx.entries[index]
        if entries_module.role_of(entry, roles) in roles and field in (entry.get("data") or {}):
            started = next((e for e in reversed(ctx.entries[:index]) if e.get("started") == entry["step"]), {})
            return index, entry, started.get("snapshot") or {}
    return None


def target_head(ctx, step):
    """The head a write of `step` is bound to: the one its listed ask approved, else the head the round's last `push: ok` published
    (`pr comments`) or its checkout read (`pr review`)."""
    answer = approval(ctx, step)
    if answer is not None:
        return answer.get("head")
    made = next(iter(reversed(flow_module.tagged(ctx.flow, ctx.round, "head_made", "ok"))), None)
    return made.get("head") if made else None


def refused_write(ctx, step):
    """The PR is read right before a write: closed or merged -> `closed`, a head other than the round's target -> `stale`; else None (write)."""
    pull = ctx.host.pr(ctx.facts.pr)
    if pull.state != "open":
        return Done("closed", head=pull.head)
    target = target_head(ctx, step)
    if target is not None and pull.head != target:
        return Done("stale", {"target": target, "head": pull.head}, head=pull.head)
    return None


def pushed_commit(ctx):
    """The commit the round published (the last `push: ok`), else the worktree's HEAD."""
    pushed = next(iter(reversed(flow_module.tagged(ctx.flow, ctx.round, "publishes", "ok"))), None)
    return ((pushed.get("data") or {}).get("commit") if pushed else None) or ctx.facts.commit or ""


def marker_of(ctx, step, index=None, number=0):
    """The line every review and reply ends with: how an uncertain earlier write is found again (a review: the round counts the `ended` entries)."""
    if index is None:
        index = sum("ended" in e for e in ctx.entries)
    return f"<!-- singlepane {ctx.ref.text()} {step} {index} {number} -->"


def host_reply(ctx, step):
    """One reply per thread of the generation (the last role result with `replies`), each recorded right after it is posted: a retry of the
    same generation skips the threads already `replied`, and the marker in the text finds one posted but not recorded."""
    found = generation(ctx, ctx.flow.consumes(step))
    if found is None:
        return Aborted("no role result of this round carries replies")
    index, result, snapshot = found
    template = ctx.loaded.repository_value(ctx.engine.repository, "reply_template")
    commit = pushed_commit(ctx)[:7]
    for thread_id, text in result["data"]["replies"].items():
        if any(e.get("gen") == index and e.get("replied") == thread_id for e in ctx.entries):
            continue
        if (refused := refused_write(ctx, step)) is not None:
            return refused
        marker = marker_of(ctx, step, index, thread_id)
        body = template.format(text=text, commit=commit) + "\n\n" + marker
        comment = ctx.host.reply(ctx.facts.pr, thread_id, body, marker)
        ctx.journal.append({"replied": thread_id, "gen": index, "comment": comment, "head": ctx.facts.head, "source": "engine"})
    return Done("ok", {"gen": index, "handled": snapshot}, head=ctx.host.pr(ctx.facts.pr).head)


def host_resolve(ctx, step):
    """Resolve the threads of the generation that were replied to; a thread already resolved is left (the port says so)."""
    found = generation(ctx, ctx.flow.consumes(step))
    if found is None:
        return Aborted("no role result of this round carries replies")
    index, result, snapshot = found
    for thread_id in result["data"]["replies"]:
        if (refused := refused_write(ctx, step)) is not None:
            return refused
        ctx.host.resolve(ctx.facts.pr, thread_id)
        ctx.journal.append({"resolved": thread_id, "gen": index, "head": ctx.facts.head, "source": "engine"})
    return Done("ok", {"gen": index}, head=ctx.host.pr(ctx.facts.pr).head)


def consumed(ctx, field):
    """`field` of `data` of the round's last role entry that has it, else None."""
    return next(((e.get("data") or {})[field] for e in reversed(ctx.round) if entries_module.role_of(e, ctx.loaded.names("roles")) in ctx.loaded.names("roles")
                 and (e.get("data") or {}).get(field)), None)


def host_post_review(ctx, step):
    """The drafted review, posted for the head of the round only: the PR is read right before, a closed one or another head posts nothing."""
    pull = ctx.host.pr(ctx.facts.pr)
    if pull.state != "open":
        return Done("closed", head=ctx.facts.head)
    if pull.head != target_head(ctx, step):
        return Done("stale", {"head": pull.head}, head=ctx.facts.head)
    try:
        review = ctx.host.post_review(ctx.facts.pr, pull.head, consumed(ctx, ctx.flow.consumes(step)), marker_of(ctx, step))
    except ValueError as error:         # the draft is not a valid review: nothing was called
        return Aborted(str(error))
    return Done("ok", {"review": review}, head=pull.head)


HOST = {"post review": host_post_review, "checks": host_checks, "open PR": host_open_pr, "merge": host_merge, RETARGET_STEP: host_retarget,
        "reply in threads": host_reply, "resolve threads": host_resolve}


def host_run(ctx, step):
    return HOST[step](ctx, step)


def host_recover(ctx, step, started):
    if ctx.do == "checks":
        return command_recover(ctx, step, started)
    if ctx.do == "open PR" and ctx.facts.pr is not None:
        return Done("ok", head=ctx.facts.head, note=f"found PR #{ctx.facts.pr}")
    if ctx.do == "post review":
        marker = marker_of(ctx, step)
        mine = next((r for r in ctx.host.reviews_by(ctx.facts.pr, ctx.host.me()) if marker in r["body"]), None)
        return Done("ok", {"review": str(mine["id"])}, head=mine["commit"], note="found the review") if mine else None
    if ctx.do == "merge":
        return merge_recover(ctx, step, started)
    return None


def merge_recover(ctx, step, started):
    """A `merge` found started: one that pushed (`via push`) is settled by the remote target (`new`: it landed, read the PR back; `base`: not pushed,
    run again; else unchecked); one by the host's button by the PR: merged -> checked against the target read before it."""
    info = next((e for e in reversed(started) if e.get("via") and "target" in e), None)
    pr = ctx.host.pr_for_branch(ctx.branch)
    if info and info["via"] == "push":
        if ctx.source()[1]:
            ctx.git.fetch(info["target"])
        now = ctx.git.branch_head(info["target"], "remote")
        if now == info["base"]:
            return None
        if now != info["new"]:
            return Done("unchecked", {"target": info["target"], "old": info["base"], "now": now, "reason": f"the target is neither {info['base']} nor {info['new']}"},
                        head=info["approved"])
        return pushed_merge(ctx, pr.number if pr else ctx.facts.pr, pr, info["target"], info["new"], info["approved"])
    if pr is not None and pr.state == "merged":
        if info:
            return host_merged(ctx, pr.number, pr, info["old"], info["target"], info["head"])
        return Done("ok", merged_pr(pr.number, pr), head=pr.head, note=f"PR #{pr.number} is merged")
    return None


# ---- the owner

def approved_commit(flow, engine, facts, step):
    """The commit a question of `step` records and its answer counts for: the local commit of the task, or for a step that approves the target
    (`approves = "target"`) the local head of the target."""
    if flow.approves(step) == "target":
        return engine.git.branch_head(facts.wanted or facts.target, "local")
    return facts.commit


def question(ctx, step, options, source="engine", **more):
    """Record a question for the owner once: not again while its token has taken no step since the same one."""
    entry = {"asked": step, "options": options, "head": ctx.facts.head, "commit": approved_commit(ctx.flow, ctx.engine, ctx.facts, step), **marks_token(ctx), **more}
    if per := {fact: PER[fact](ctx.facts, ctx.round) for fact in ctx.flow.per_facts() if fact != "head" and PER[fact].applies(ctx.facts)}:
        entry["per"] = per
    own = [e for e in ctx.entries if entries_module.closing_token(e) == getattr(ctx, "token", "")]
    asked = [i for i, e in enumerate(own) if "asked" in e]
    if asked:
        last = own[asked[-1]]
        if {key: last.get(key) for key in entry} == entry and not any("step" in e for e in own[asked[-1] + 1:]):
            return
    ctx.journal.append({**entry, "source": source})


def shown(ctx, step):
    """What the owner is shown with the question of `step`: the draft it approves (its event, body and number of comments)."""
    field = ctx.flow.consumes(step)
    draft = consumed(ctx, field) if field else None
    if not isinstance(draft, dict):
        return {}
    count = len(draft.get("comments") or ())
    return {"shows": f"{draft.get('event')}: {draft.get('body')} ({count} comment{'' if count == 1 else 's'})"}


def ask_run(ctx, step):
    """The question of an ask node: a scheme's records the node's options (a list), text and recommended option."""
    node = ctx.flow.scheme.nodes.get(step) if isinstance(ctx.flow, SchemeFlow) else None
    more = {"text": node.text, "recommended": node.recommended} if node else {}
    question(ctx, step, list(node.options) if node else {}, **more, **shown(ctx, step))
    return Pending("waiting for the owner")


# ---- roles

PROMPT = """{brief}

You are run by the singlepane engine, not by a board: where the instructions above speak of boards, cards or
metadata, the task and the answer below are what count.

{about}

Your folder is {folder}, on the branch {branch}; the base is {base_ref}. {work}
{history}{skills}{live_check}{qa}
When you have finished, write the file {result} in the folder (create .singlepane/) with exactly
{{"verdict": "<one of: {verdicts}>", "data": {{...}}}} and nothing else in it. Never commit that file.{split}"""
MERGE = ("The worktree holds an unfinished merge of the base with conflicts: resolve it. Edit the conflicting files so the "
         "task's change and the base's both stay, `git add` them and commit the merge (`git commit --no-edit`); do not "
         "abort the merge. ")
DETACHED = "(none: a detached checkout of the PR's head)"
WORKS = "Commit your work in the folder; do not push it and do not touch the tracker."
READS = "Change nothing: the change is the commits of the branch against the base (git diff {base_ref}...HEAD)."


SPLIT_NOTE = (' With the verdict "split" the data is {{"tasks": [{{"title": "...", "body": "...", "needs": [0]}}, ...]}}: the parts, each a '
              "task of its own (\"needs\" is optional: the 0-based indices in this list of the parts it waits for; a part without it can run at once); the owner is asked, "
              "and on yes they are created as sub-tasks of this one.")


REPLIES_NOTE = (' The data also holds "summary" (what you changed and why, for the owner) and "replies": {"<thread id>": "<your reply>"}, one text '
                "for each thread listed above; a reply to another thread is dropped.")


def marks_token(ctx):
    """`{"token": ...}` when the step is for a branch's token; nothing for the main token."""
    token = getattr(ctx, "token", "")
    return {"token": token} if token else {}


def marks(ctx, step):
    """What the entries of a scheme's step say besides its node: the `role` of a role node, the `via` of an excursion."""
    token = marks_token(ctx)
    if not isinstance(ctx.flow, SchemeFlow):
        return token
    role = ctx.flow.role_of_node(step)
    return {**({"role": role} if role else {}), **({"via": ctx.via} if ctx.via else {}), **token}


def history(journal, role):
    """What was recorded since this role last ran (its last entry of `source: role`): the other steps' findings and
    reasons, and the owner's answers, with their text, to this role's own questions."""
    mine = [i for i, e in enumerate(journal) if entries_module.role_of(e, [role]) == role and e.get("source") in entries_module.ROLE_SOURCES]
    seen = journal[mine[-1] + 1:] if mine else journal
    lines = [f"- {e['step']}: {e.get('result') or e.get('answer')}" + (f" {json.dumps(e['data'], ensure_ascii=False)}" if e.get("data") else "")
             for e in seen if e.get("step") and (e.get("data") or e.get("source") == "owner")]
    return "Recorded since you last ran:\n" + "\n".join(lines) + "\n" if lines else ""


def role_skills(loaded, role):
    return loaded.value(f"roles.{role}.skills", [])


class LiveCheckError(Exception):
    """A `live_check` setting cannot be handed to a role: the message names its key (never a value)."""


def live_check_roles(ctx):
    return ctx.loaded.repository_value(ctx.engine.repository, "live_check.roles") or []


def live_check_text(ctx, role):
    """The instructions file of the live check as `{live_check}` of the prompt of `role` (empty for a role not in `live_check.roles`).
    The file is in the settings repository or the machine folder; one anywhere else is refused."""
    loaded = ctx.loaded
    name = loaded.repository_value(ctx.engine.repository, "live_check.instructions")
    if role not in live_check_roles(ctx) or not name:
        return ""
    key = "live_check.instructions"
    roots = [Path(root).resolve() for root in (loaded.repo, loaded.files[settings.MACHINE].parent) if root is not None]
    own = Path(name).expanduser()
    candidates = [own] if own.is_absolute() else [root / name for root in roots]
    for file in candidates:
        file = file.resolve()
        if file.is_file() and any(file.is_relative_to(root) for root in roots):
            try:
                return "\nHow to make the live check:\n" + file.read_text().rstrip("\n") + "\n"
            except (OSError, UnicodeDecodeError):
                break
        if file.is_file():
            raise LiveCheckError(f"{key}: {name} is outside the settings repository and the machine folder")
    raise LiveCheckError(f"{key}: cannot read {name}")


def live_check_env(ctx, role):
    """The variables of `live_check.env` for `role`, read from their files now: one trailing newline stripped, another newline or an
    unreadable file is a `LiveCheckError` naming the key."""
    if role not in live_check_roles(ctx):
        return {}
    found = {}
    table = {**ctx.loaded.table("repository_defaults.live_check.env"), **ctx.loaded.table(f"repositories.{ctx.engine.repository}.live_check.env")}
    for name, reference in table.items():
        path = reference[len("{file:"):-1]
        key = f"live_check.env.{name}"
        try:
            text = Path(path).expanduser().read_text()
        except (OSError, UnicodeDecodeError) as error:
            raise LiveCheckError(f"{key}: cannot read {path}: {error.__class__.__name__}") from None
        text = text.removesuffix("\n")
        if "\n" in text:
            raise LiveCheckError(f"{key}: the value in {path} has more than one line")
        found[name] = text
    return found


NO_SCENARIO = "no scenario"       # a role of `qa.roles` was not started: there is nothing to walk, or the scenarios cannot be read
QA_TAIL_LINES = 40
QA_VERDICT = """The "data" of your result file reports the walk:
{"scenarios": [{"scenario": str, "steps": [{"step": str, "result": "pass"|"fail"|"not run", "evidence": str}]}], "findings": [{"title": str, "body": str, "scenario": str, "step": str}]}
It is valid when:
- every scenario above appears once, under its name;
- every `Then` step of it has a result and non-empty evidence;
- the verdict `pass` allows no step with `fail` or `not run`;
- every `Then` step with `fail` or `not run` has a finding with that `scenario` and `step`.
"""


def qa_value(ctx, key):
    """`repositories.<r>.qa.<key>`, else `qa.<key>`."""
    return ctx.loaded.value(f"repositories.{ctx.engine.repository}.qa.{key}", ctx.loaded.value(f"qa.{key}"))


def feature_files(folder, patterns):
    """`({path: text}, errors)` of the files in `folder` that match `patterns`; nothing outside the folder is read."""
    root, found, errors = Path(folder).resolve(), {}, []
    for pattern in patterns:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            errors.append(f"{pattern}: a feature path stays inside the worktree")
            continue
        try:
            matches = sorted(Path(folder).glob(pattern))
        except ValueError as error:
            errors.append(f"{pattern}: not a usable pattern: {error}")
            continue
        for file in matches:
            name = file.relative_to(folder).as_posix()
            if not file.is_file():
                continue
            if not file.resolve().is_relative_to(root):
                errors.append(f"{name}: links outside the worktree")
                continue
            try:
                found[name] = file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as error:
                errors.append(f"{name}: cannot be read: {error.__class__.__name__}")
    return found, errors


def qa_selection(ctx, role, folder):
    """The scenarios `role` walks, read from the subject's body and the worktree `folder`; None for a role not in `qa.roles`."""
    if role not in qa_value(ctx, "roles"):
        return None
    works_on = ctx.loaded.workflow_value(ctx.engine.repository, ctx.flow.name, "works_on")
    template = qa_value(ctx, f"subject_tags.{works_on}")       # none for what has no scenarios of its own in the feature files
    features, errors = feature_files(folder, qa_value(ctx, "feature_paths")) if template else ({}, [])
    tag = template.format(number=subject_id(ctx.subject)) if template else ""
    found = qa_scenarios.select(ctx.subject.body if ctx.subject else "", features, tag, qa_value(ctx, "live_tag"))
    found.errors[:0] = errors
    return found


def gherkin_text(scenario):
    steps = ("\n".join(f"{'  ' if i == 0 else '    '}{line}" for i, line in enumerate(f"{step.keyword} {step.text}".split("\n")))
             for step in scenario.steps)
    return "\n".join([f"# from {scenario.source}", f"Scenario: {scenario.name}", *steps])


def walk_of(selection, hidden):
    """The scenarios a role is started with, as its start journals them: its report is checked against these. The `hidden` values are
    masked in the names, sources and step texts only: the keys and keywords are what `walked` and the check read."""
    def masked(text):
        return settings_view.redact_all(text, hidden)

    return {"scenarios": [{"name": masked(s.name), "source": masked(s.source),
                           "steps": [{"keyword": step.keyword, "text": masked(step.text)} for step in s.steps]}
                          for s in selection.scenarios]}


def walked(walk):
    """The scenarios of a journalled `walk_of`."""
    return [qa_scenarios.Scenario(s["name"], s["source"], [qa_scenarios.Step(**step) for step in s["steps"]])
            for s in walk["scenarios"]]


def preview_address(ctx):
    """`qa.preview_url` filled in, or "no preview": it is empty, or a field it names has no value yet."""
    template = qa_value(ctx, "preview_url")
    values = {"pr": ctx.facts.pr, "branch": ctx.branch, "head": ctx.facts.head}
    named = {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
    if not template or any(values[name] is None for name in named):
        return "no preview"
    return template.format(**values)


def qa_text(ctx, role, selection):
    """The `{qa}` part of the prompt of `role` (empty without a `selection`)."""
    if selection is None:
        return ""
    entry = pr_body_text.last(ctx.flow, ctx.entries, "pr_checks", ctx.facts.head) if ctx.facts.head else {}
    data = entry.get("data") or {}
    checks = f"Checks of this head: {entry.get('result') or 'none recorded'}\n"
    if data.get("command"):
        tail = "\n".join(str(data.get("tail") or "").splitlines()[-QA_TAIL_LINES:])
        checks += f"Command: {data['command']}\nLast lines of its output:\n{tail}\n"
    scenarios = "\n\n".join(map(gherkin_text, selection.scenarios))
    return f"\nScenarios to walk:\n\n{scenarios}\n\n{checks}Preview: {preview_address(ctx)}\n\n{QA_VERDICT}"


def role_prompt(ctx, role, folder, answers=False, selection=None):
    loaded = ctx.loaded
    remote = loaded.repository_value(ctx.engine.repository, "remote")
    words = {"remote": remote, "base": ctx.facts.base, "base_ref": targets.ref_of(remote, ctx.facts.base, ctx.source()[0])}
    writes = loaded.value(f"roles.{role}.writes_code")
    work = ((MERGE if ctx.facts.conflict else "") + WORKS if writes else READS).format(**words)
    return PROMPT.format(brief=probe.brief_text(role, loaded), about=ctx.works.describe(ctx.engine, ctx.facts),
                         folder=folder, branch=ctx.branch or DETACHED, work=work, history=history(ctx.entries, role),
                         result=RESULT_FILE, verdicts=", ".join(loaded.value(f"roles.{role}.verdicts", ["done"])),
                         skills=skills.connect(loaded).prompt(role_skills(loaded, role)), live_check=live_check_text(ctx, role),
                         qa=qa_text(ctx, role, selection),
                         split=(SPLIT_NOTE.format() if "split" in loaded.value(f"roles.{role}.verdicts", []) else "") + (REPLIES_NOTE if answers else ""),
                         **words)


def role_ready(ctx, step):
    pick = ctx.engine.choose(ctx.flow.role_of_node(step), ctx.loaded, ctx.engine.now())
    if isinstance(pick, providers.Wait):
        until = f"; reopens {providers.when(pick.until)}" if pick.until else ""
        return Pending("no model is open: " + "; ".join(pick.reasons) + until)
    ctx.model = pick.model
    return skills_missing(ctx, step)


def skills_missing(ctx, step):
    """The role's skills that the agent adapter of its model has not installed: nothing starts, the owner is told which and how."""
    role = ctx.flow.role_of_node(step)
    port, names = skills.connect(ctx.loaded), role_skills(ctx.loaded, role)
    adapter = agents.adapter_name(ctx.loaded, ctx.model.partition(":")[0])
    missing = port.ready(adapter, names)
    if not missing:
        return None
    how = port.install(adapter)
    reason = f"{role} needs skills the {adapter} agent has not installed: {', '.join(missing)}." + (f" Install: {how}" if how else "")
    question(ctx, f"{step}: missing skills", {}, source="skills", reason=reason)
    return Pending(reason)


def keep_result_out_of_git(folder):
    exclude = Path(folder) / run_git(folder, "rev-parse", "--git-path", "info/exclude")
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    if ".singlepane/" not in text.split():
        exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".singlepane/\n")


def replying(ctx):
    """Whether the workflow lists a step that posts what a role answers per thread (`consumes` replies)."""
    return ctx.flow.replies()


def snapshot_of(ctx, role):
    """`{thread id: {comment id: updated}}` of the comments needing work that the prompt of `role` shows: taken by a role that writes code
    in a workflow that replies (a reviewer reads the change and answers no thread, so it takes none)."""
    if not ctx.facts.needs_work or not replying(ctx) or not ctx.loaded.value(f"roles.{role}.writes_code"):
        return {}
    found = {}
    for thread_id, comment_id, updated in ctx.facts.needs_work:
        found.setdefault(thread_id, {})[comment_id] = updated
    return found


def role_run(ctx, step):
    role = ctx.flow.role_of_node(step)
    folder = workspace(ctx)
    keep_result_out_of_git(folder)
    remote = remote_head(ctx) if ctx.branch else None
    handle = uuid.uuid4().hex
    snapshot = snapshot_of(ctx, role)
    try:
        env = live_check_env(ctx, role)
        selection = qa_selection(ctx, role, folder)
        if selection is not None and (selection.errors or not selection.scenarios):       # nothing is started
            errors = selection.errors or [f"no scenario found: none under `## QA` and none in the feature files for {ctx.ref.text()}"]
            return Done(NO_SCENARIO, {"errors": errors}, ctx.facts.head)
        prompt = role_prompt(ctx, role, folder, bool(snapshot), selection)
    except LiveCheckError as error:        # nothing is started: the role would run without what the live check needs
        return Done("failed", {"reason": str(error)})
    bound = {fact: recorded_value(fact, ctx.facts, ctx.round) for fact in ctx.flow.per_of(step)      # what its result counts for,
             if fact != "head" and not PER[fact].at_end and PER[fact].applies(ctx.facts)}             # however long it runs
    ctx.journal.append({"started": step, "handle": handle, "runs": "agent", "model": ctx.model, "folder": folder, "remote": remote,
                        "head": ctx.facts.head, "branch": ctx.branch, "source": "engine",
                        **untouched_start(ctx, role, folder),
                        **marks(ctx, step),
                        **({"snapshot": snapshot} if snapshot else {}),
                        **({"walk": walk_of(selection, list(env.values()))} if selection else {}),
                        **({"per": bound} if bound else {})})        # known before the agent exists
    try:
        ctx.agent.start(role, ctx.model, folder, prompt,
                        ctx.loaded.value(f"roles.{role}.effort", "medium"), handle=handle, **({"env": env} if env else {}))
    except AgentError as error:
        return Done("failed", {"reason": str(error)})
    return Pending(f"agent {handle} on {ctx.model}", started=True)


def answered(data, snapshot):
    """`data` with the `replies` of threads outside the role's snapshot (and the ones that are no text) dropped, listed in `dropped`."""
    replies = data["replies"]
    kept = {thread_id: text for thread_id, text in replies.items() if thread_id in snapshot and isinstance(text, str)}
    dropped = [thread_id for thread_id in replies if thread_id not in kept]
    return {**data, "replies": kept, **({"dropped": dropped} if dropped else {})}


WITHHELD_REASON = "the live-check values changed before the result was read; the output is withheld"


def scrub_folder(ctx, handle, values):
    """Whether the agent folder of `handle` is scrubbed of the live-check `values` (a dict of name -> value, None when they cannot be
    read: the files are deleted); an agent without `scrub` has nothing to do."""
    scrub = getattr(ctx.agent, "scrub", None)
    return True if scrub is None else bool(scrub(handle, hidden=list(values.values()) if values else None))


def untouched_start(ctx, role, folder):
    """What a role that writes no code finds in its worktree (journalled with its start): the local head and the paths git lists
    outside `.singlepane/`, which the role is not blamed for."""
    if ctx.loaded.value(f"roles.{role}.writes_code") or not Path(folder).is_dir():
        return {}
    return {"local": ctx.git.commit(ctx.branch), "dirty": ctx.git.status_outside(folder, MARKER_DIR)}


def untouched(ctx, info):
    """What a role that writes no code left in its worktree, as `{"head", "paths"}`: the head moved, or git lists paths outside
    `.singlepane/` that the role did not find; `{}` when it left the worktree as it got it (the folder gone: nothing to check)."""
    folder = info["folder"]
    now = ctx.git.commit(ctx.branch)
    paths = [p for p in ctx.git.status_outside(folder, MARKER_DIR) if p not in info.get("dirty", [])] if Path(folder).is_dir() else []
    return {"head": now, "paths": paths} if now != info["local"] or paths else {}


def role_recover(ctx, step, started):
    begun = [e for e in started if e.get("handle")]
    if not begun:
        return None
    if stopping_of(ctx.entries):
        return Pending("stopping")          # the owner stopped the round: no result is recorded for an agent being stopped
    info, role = begun[-1], ctx.flow.role_of_node(step)
    state = ctx.agent.poll(info["handle"])
    if state == UNKNOWN:
        return None             # the engine died before the agent was started: nothing runs under this handle
    if state != FINISHED:
        return Pending(f"agent {info['handle']} is running")
    try:
        values = live_check_env(ctx, role)        # read again on every read of the result, also after a restart
    except LiveCheckError:
        values = None
    home = getattr(ctx.agent, "home", None)
    if values is None or (home is not None and not processes.hidden_unchanged(home(info["handle"]), values)):
        if not scrub_folder(ctx, info["handle"], None):
            return Pending(f"agent {info['handle']} is being scrubbed")
        return Done("failed", {"reason": WITHHELD_REASON}, info.get("head"), entries_module.source_of(role), None, None, info.get("model"))     # nothing of the output is read
    if values and not scrub_folder(ctx, info["handle"], values):        # the role's own result file is redacted before it is read
        return Pending(f"agent {info['handle']} is being scrubbed")
    try:
        found = ctx.agent.result(info["handle"], hidden=list(values.values())) if values else ctx.agent.result(info["handle"])
    except AgentError as error:
        return Done("failed", {"reason": str(error)}, info.get("head"), entries_module.source_of(role), None, None, info.get("model"))
    if values and not scrub_folder(ctx, info["handle"], values):        # the raw files and result.json: the result is journalled after
        return Pending(f"agent {info['handle']} is being scrubbed")
    verdict, data, head = found["verdict"], found["data"], info.get("head")
    moved = {}
    if ctx.loaded.value(f"roles.{role}.writes_code"):       # nothing is pushed: the step `push` publishes what the role committed
        data = {**(data if isinstance(data, dict) else {}), **changed(ctx, info["folder"], info.get("remote"))}
    elif "local" in info:
        moved = untouched(ctx, info)
        if moved:
            verdict, data = "changed", moved
    if isinstance(info.get("snapshot"), dict) and isinstance(data, dict) and isinstance(data.get("replies"), dict):
        data = answered(data, info["snapshot"])
    if "walk" in info and not moved and verdict != processes.FAILED and (wrong := qa_verdict.problems(verdict, data, walked(info["walk"]))):
        verdict, data = qa_verdict.INVALID, {"problems": wrong}
    if verdict != processes.FAILED and isinstance(data, dict) and data.get("findings"):
        _, problems = findings_module.enter_all(ctx.engine, data["findings"])      # once: a finding already entered is not entered again
        for problem in problems:
            ctx.journal.append({"note": f"a finding of {role} was not entered: {problem}", "source": "engine"})
    return Done(verdict, data, head, entries_module.source_of(role), found.get("session"), found.get("usage"), info.get("model"))


SETUP, MARKER_DIR = "setup", ".singlepane"      # the step, and the folder of the worktree whose file `setup` holds the digest of the command that ran


def setup_run(ctx, step):
    """The repository's `setup` command, run in the worktree as a process of its own (journalled by its handle before it starts, as the `check` command)."""
    command = repository_value(ctx, "setup")
    folder = workspace(ctx)
    keep_result_out_of_git(folder)
    handle = uuid.uuid4().hex
    ctx.journal.append({"started": step, "handle": handle, "runs": "command", "folder": folder, "head": ctx.facts.head, "branch": ctx.branch,
                        "digest": setup_digest(command), "source": "engine", **marks(ctx, step)})
    command_check(ctx).start(handle, folder, command)
    return Pending(f"command {handle}", started=True)


def setup_recover(ctx, step, started):
    """The run a started entry names: going (waited for; killed after `daemon.setup_timeout`) or ended: exit 0 writes the marker and is `ok`, else `failed` with the tail of its output."""
    begun = [e for e in started if e.get("handle")]
    if not begun:
        return None
    if stopping_of(ctx.entries):
        return Pending("stopping")          # the owner stopped the round: no result is recorded for a run being stopped
    info, runner = begun[-1], command_check(ctx)
    state = runner.poll(info["handle"])
    if state == "unknown":
        return None             # the engine died before the process was started: nothing runs under this handle
    timeout = ctx.loaded.value("daemon.setup_timeout")
    if state != "finished":
        if runner.age(info["handle"]) > timeout:
            runner.kill(info["handle"])
        return Pending(f"command {info['handle']} is running")
    found = runner.result(info["handle"])
    if found.get("timeout") and runner.kill(info["handle"]) != "gone":
        return Pending(f"command {info['handle']} is being killed")      # no result while a process of its group runs
    if found["exit"] == 0:
        marker = Path(info["folder"]) / MARKER_DIR / SETUP
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(info.get("digest") or setup_digest(repository_value(ctx, "setup")))
        return Done("ok", head=info.get("head"))
    lines = ctx.loaded.value("daemon.output_tail_lines")
    data = {"tail": "\n".join(found["tail"].splitlines()[-lines:])}
    if found.get("timeout"):
        data["reason"] = f"timeout: the command ran longer than daemon.setup_timeout ({timeout} s) and was killed"
    elif found["exit"] is None:
        data["reason"] = "the command was killed or lost"
    return Done("failed", data, info.get("head"))


def command_node_of(ctx, step):
    """The `command` node of a scheme `step` names, else None (the kind `command` is also that of `setup`)."""
    found = ctx.flow.scheme.nodes.get(step) if isinstance(ctx.flow, SchemeFlow) else None
    return found if found is not None and found.kind == "command" else None


def command_step_run(ctx, step):
    from . import command_node          # it imports this module
    node = command_node_of(ctx, step)
    return command_node.run(ctx, node) if node else setup_run(ctx, step)


def command_step_recover(ctx, step, started):
    from . import command_node
    node = command_node_of(ctx, step)
    return command_node.recover(ctx, node, started) if node else setup_recover(ctx, step, started)


KINDS = {
    "command": Kind(command_step_run, command_step_recover),
    "role": Kind(role_run, role_recover, role_ready),
    "git": Kind(git_run, git_recover),
    "codehost": Kind(host_run, host_recover),
    "tracker": Kind(tracker_run),
    "ask": Kind(ask_run),
}
STEPS = {      # the only place step names live in code; a role is no entry (its kind is `role`)
    "take task": StepSpec("tracker", takes=True),
    "branch": StepSpec("git"),
    SETUP: StepSpec("command", skip_if="no_setup", before_conflict=True, retries_failed=True),
    REVIEW_CHECKOUT: StepSpec("git"),
    "owner yes on review": StepSpec("ask", consumes="draft"),
    "post review": StepSpec("codehost", approved_by="owner yes on review", consumes="draft", needs_host=("post_review",)),
    "merge base": StepSpec("git", redo_while="base_ahead", until_delivered=True),
    "push": StepSpec("git", approved_by="owner yes on push"),
    "owner yes on push": StepSpec("ask"),
    "inbox entry": StepSpec("ask"),         # a question with no answer to act on: the owner reads it and answers `seen`
    "pr branch": StepSpec("git"),
    "reply in threads": StepSpec("codehost", approved_by="owner yes on reply", consumes="replies", needs_host=("reply",)),
    "resolve threads": StepSpec("codehost", approved_by="owner yes on resolve", consumes="replies", needs_host=("resolve",)),
    "owner yes on reply": StepSpec("ask"),
    "owner yes on resolve": StepSpec("ask"),
    "checks": StepSpec("codehost", wait_while="checks_pending", needs_host=("checks",)),
    "open PR": StepSpec("codehost", skip_if="pr", needs_host=("open_pr",)),
    "merge": StepSpec("codehost", delivers=True, final=True, needs_host=("merge",)),
    "merge locally": StepSpec("git", delivers=True, final=True, wait_while=CHECKOUT_BUSY),
    "push target": StepSpec("git", approved_by="owner yes on push target"),
    "owner yes on push target": StepSpec("ask", approves="target"),
    "owner yes on merge": StepSpec("ask", auto_yes="merge_without_owner"),
    "task status: done": StepSpec("tracker", skip_if="in_epic_branch"),
    CLOSE: StepSpec("tracker", skip_if="in_epic_branch", closes_task=True),
    "epic branch": StepSpec("git", skip_if="epic_branch_ready"),
    "tasks status: done": StepSpec("tracker"),
    "close tasks": StepSpec("tracker", closes_task=True),
    **ENGINE_OWN,
}


@dataclass(frozen=True)
class Action:
    kind: str                   # the Kind of KINDS that readies it
    run: object                 # (ctx, node) -> Done | Pending | Aborted; reads ctx.args
    recover: object = None      # (ctx, node, started) -> Done | Pending | None
    needs_host: tuple = ()
    approved_by: str = ""
    consumes: str = ""
    results: frozenset = frozenset()


def action(kind, run, name, *results, recover=None):
    """An entry of `ACTIONS`: what STEPS says of the step of the same name (`needs_host`, `approved_by`, `consumes`) is copied, not written twice."""
    spec = STEPS.get(name)
    return Action(kind, run, recover, spec.needs_host if spec else (), spec.approved_by if spec else "", spec.consumes if spec else "", frozenset(results))


def git_action(name, *results):
    return action("git", GIT[name], name, *results, recover=git_recover)


def host_action(name, *results):
    return action("codehost", HOST[RETARGET_STEP if name == "retarget" else name], name, *results, recover=host_recover)


_MERGE_BEHIND = ("behind", "changed")       # `epic_delivery` stops a delivering step with `changed`
ACTIONS = {      # the actions a node's `do` names; `results` are the literals of every `Done` the function (and its helpers) can return
    "set status": action("tracker", run_set_status, "set status", "ok"),
    "close task": action("tracker", run_close, CLOSE, "ok"),
    "split task": action("tracker", run_split, "split task", "ok"),
    SETUP: action("command", setup_run, SETUP, "ok", "failed", recover=setup_recover),
    "members": action("tracker", run_members, "members", "ok", "partial"),
    "add tasks": action("tracker", run_add_tasks, "add tasks", "ok", "partial", "none"),
    "branch": git_action("branch", "ok", "no target"),
    "pr branch": git_action("pr branch", "ok", "no target"),
    "checkout target": git_action("checkout target", "ok", "no target"),
    "review checkout": git_action(REVIEW_CHECKOUT, "ok"),
    "merge base": git_action("merge base", "ok"),
    "push": git_action("push", "ok", "changed", "moved"),
    "push target": git_action("push target", "ok", "changed", "diverged", "moved", "refused"),
    "merge locally": git_action("merge locally", "ok", *_MERGE_BEHIND, "checkout not updated"),
    "epic branch": git_action("epic branch", "ok", "no target"),
    "cleanup": git_action("cleanup", "ok", KEPT),
    "checks": host_action("checks", "none", "changed", "passed", "failed"),
    "open PR": host_action("open PR", "ok"),
    "merge": host_action("merge", "ok", "unchecked", "closed", "refused", *_MERGE_BEHIND),
    "retarget": host_action("retarget", "ok"),
    "post review": host_action("post review", "ok", "closed", "stale"),
    "reply in threads": host_action("reply in threads", "ok", "closed", "stale"),
    "resolve threads": host_action("resolve threads", "ok", "closed", "stale"),
}


def kind_of(ctx, step):
    kind = ctx.flow.node_kind(step)
    if kind is None:
        raise ValueError(f"engine: no step kind for {step!r}")
    return kind


# ---- one step

@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def unfinished(entries):
    """`{(node, token): its started entries}` of the starts begun and neither finished nor aborted, in the order they began (`""` is the main
    token). An entry of the node and the token pops it. The stop of the owner (`{action: stop, aborted: [node, ...]}`) aborts every start of
    each node it lists, whatever its token."""
    begun = {}
    for entry in entries:
        token = entries_module.token_of(entry)
        if "started" in entry:
            begun.setdefault((entry["started"], token), []).append(entry)
        elif isinstance(entry.get("aborted"), list):
            for key in [key for key in begun if key[0] in entry["aborted"]]:
                del begun[key]
        elif entry.get("step") or entry.get("aborted"):
            begun.pop((entry.get("step") or entry.get("aborted"), token), None)
    return begun


def runs_of(entries, step, handle):
    """What the `started` entry of `handle` launched: `agent` or `command` (an entry from before `runs` is an agent unless it is `checks`)."""
    for entry in reversed(entries):
        if entry.get("started") == step and entry.get("handle") == handle:
            return entry.get("runs") or ("command" if step == "checks" else "agent")
    return "command" if step == "checks" else "agent"


STOPPERS = {"agent": lambda engine, handle, force: engine.agent.stop(handle, force),
            "command": lambda engine, handle, force: command_runner(engine).stop(handle, force)}


def running_handles(entries):
    """`[{step, handle}]` of every process started and not finished in `entries`: what a `stopping` entry lists."""
    return [{"step": step, "handle": handles[-1]} for (step, _token), started in unfinished(entries).items()
            if (handles := [e["handle"] for e in started if e.get("handle")])]


def stop_handles(engine, entries, stopping, force):
    """`Stopped` of each handle the `stopping` entry lists, by the stopper its `started` entry names."""
    return [STOPPERS[runs_of(entries, item["step"], item["handle"])](engine, item["handle"], force) for item in stopping["stopping"]]


def scrub_stopped(engine, entries, stopping):
    """Whether the agent folders of the handles a stop lists are scrubbed (the live-check values read as the step's role would have them);
    the output of a command node's run is scrubbed here too."""
    from . import command_node          # it imports this module
    scrub = getattr(engine.agent, "scrub", None)
    found = True
    for item in stopping["stopping"]:
        if runs_of(entries, item["step"], item["handle"]) != "agent":
            state = getattr(command_runner(engine), "state", None)
            if state is not None:
                command_node.scrub_stopped(engine.loaded, state / item["handle"])
            continue
        if scrub is None:
            continue
        role = next((e["role"] for e in reversed(entries) if e.get("handle") == item["handle"] and "role" in e), item["step"])
        try:
            values = live_check_env(types.SimpleNamespace(loaded=engine.loaded, engine=engine), role)
        except LiveCheckError:
            values = None
        found = bool(scrub(item["handle"], hidden=list(values.values()) if values else None)) and found
    return found


def redacted(ctx, role, data):
    """`data` of a step with the live-check values of its role masked: the adapter did it already, this is the journal's own check."""
    if not isinstance(data, dict):
        return data
    try:
        values = [text for text in live_check_env(ctx, role).values() if text]
    except LiveCheckError:
        return data
    return settings_view.redact_all(data, values) if values else data


def record(ctx, step, done):
    head = done.head if done.head is not None else ctx.fresh_head()
    entry = {"step": step, "result": done.result, "head": head, "source": done.source}
    if done.commit is not None:
        entry["commit"] = done.commit
    begun = unfinished(ctx.journal.read()).get((step, getattr(ctx, "token", "")), ())
    last = next((e for e in reversed(begun) if "target" not in e), {})      # a merge's own entries (with `target`) say `via` of another thing
    entry.update({key: last[key] for key in ("role", "via") if key in last})
    if token := getattr(ctx, "token", ""):
        entry["token"] = token
    bound = {fact: value for started in begun for fact, value in started.get("per", {}).items()}
    if per := {**ctx.per(head), **bound}:        # what a role was started with, read from the journal: it survives a restart
        entry["per"] = per
    if done.data:
        entry["data"] = redacted(ctx, entry.get("role", step), done.data)
    if done.session:
        entry["session"] = done.session
    if done.usage:
        entry["usage"] = done.usage
    if done.model:
        entry["model"] = done.model
    ctx.journal.append(entry)
    return Outcome(Step(step), done.result, done.note)


def settle(ctx, step, found):
    """The outcome of a step's `Done`, `Pending` or `Aborted`, journalled."""
    if isinstance(found, Done):
        return record(ctx, step, found)
    if isinstance(found, Aborted):
        ctx.journal.append({"aborted": step, "reason": found.reason, "source": "engine", **marks_token(ctx)})
        return Outcome(Step(step), None, found.reason)
    if found.started:
        return Outcome(Step(step), "started", found.note)
    journal_waiting(ctx, step, found.note)
    return Outcome(Wait(step), None, found.note)


def journal_waiting(ctx, step, note):
    """A step held back with a `note` (a wait for a model, a busy lock) is journalled once per change of the note."""
    last = next((e for e in reversed(ctx.journal.read()) if e.get("waiting") == step), None)
    if note and (last is None or last["reason"] != note):
        ctx.journal.append({"waiting": step, "reason": note, "source": "engine"})


def refuse(ctx, step, error):
    """A write was refused for a forbidden word (guard.py): nothing was written; the step is recorded aborted and the owner asked."""
    ctx.journal.append({"aborted": step, "reason": str(error), "source": "engine", **marks_token(ctx)})
    ctx.journal.append({"asked": f"{step}: {guard.ASK}", "options": {}, "head": ctx.facts.head, "reason": str(error),
                        "source": guard.SOURCE, **marks_token(ctx)})
    return Outcome(Step(step), None, str(error))


def action_of(flow, node):
    """`(do, args)` when `node` is run by the registry `ACTIONS`: an action node of a scheme, or its `on_end` (no node: no args); else None."""
    if not isinstance(flow, SchemeFlow):
        return None
    found = flow.scheme.nodes.get(node)
    if found is None:
        return (node, {}) if node == flow.on_end() and node in ACTIONS else None
    return (found.do or found.id, found.args) if found.kind == "action" else None


def executor(ctx, node):
    """The `Kind` that runs and recovers `node`, None when there is no such node; `ctx.do` and `ctx.args` are set for it.
    An action of the registry is readied as the kind its entry names."""
    ctx.do, ctx.args = node, {}
    if found := action_of(ctx.flow, node):
        ctx.do, ctx.args = found
        entry = ACTIONS[ctx.do]
        return Kind(entry.run, entry.recover, KINDS[entry.kind].ready)
    kind = ctx.flow.node_kind(node)
    return KINDS[kind] if kind else None


def run_step(ctx, step):
    kind = executor(ctx, step)
    if kind is None:
        raise ValueError(f"engine: no step kind for {step!r}")
    if kind.ready and (stop := kind.ready(ctx, step)):
        journal_waiting(ctx, step, stop.note)
        return Outcome(Wait(step), None, stop.note)
    ctx.journal.append({"started": step, "head": ctx.facts.head, "branch": ctx.branch, "source": "engine", **marks(ctx, step)})
    try:
        found = kind.run(ctx, step)
    except guard.Forbidden as error:
        return refuse(ctx, step, error)
    return settle(ctx, step, found)


@dataclass(frozen=True)
class Recovery:
    settled: Outcome | None = None      # the outcome of the first unfinished start the facts settled (recorded), else None
    pending: Pending | None = None      # an agent that still runs was noted and skipped
    running: tuple = ()                 # the `(node, token)` of those, oldest first (`pending` is the first's); None is run again


def recover(ctx):
    """Look at every `(node, token)` found started and not finished. A `Pending` (its agent still runs) is noted and skipped; the first start
    the facts settle (`Done`, `Aborted`) is recorded and returned in `settled`."""
    if stopping_of(ctx.entries):
        return Recovery(Outcome(Wait("stopping"), None, "the owner stopped the task: its processes are being stopped"))
    pending, running = None, []
    for (node, token), started in unfinished(ctx.entries).items():
        ctx.token = token
        kind = executor(ctx, node)
        try:
            found = kind.recover(ctx, node, started) if kind and kind.recover else None
        except guard.Forbidden as error:
            return Recovery(refuse(ctx, node, error), pending, tuple(running))
        if isinstance(found, Pending):
            journal_waiting(ctx, node, found.note)
            pending = pending or found
            running.append((node, token))
        elif found is not None:
            return Recovery(settle(ctx, node, found), pending, tuple(running))
    ctx.token = ""
    return Recovery(None, pending, tuple(running))


def read(engine, ref, entries=None):
    """The facts of reference `ref` now, read as the registry entry its workflow works on says (`entries`: its journal, when it has been read)."""
    works = works_on_of(engine, ref)
    facts = works.facts(engine, ref, entries or [])
    flow = workflow_of(engine, ref)
    used = flow.reads("no_setup") if isinstance(flow, SchemeFlow) else SETUP in flow.steps
    if not used or not setup_command(engine):
        return facts
    return replace(facts, no_setup=False, setup_mark=setup_mark(engine, works, facts))


def setup_command(engine):
    return engine.loaded.repository_value(engine.repository, "setup") or ""


def setup_digest(command):
    return hashlib.sha256(command.encode()).hexdigest()


def setup_folder(engine, works, facts):
    """The worktree `setup` runs in, else None while there is none: a reference with a `folder` setting has the one its branch is checked out in."""
    if not works.folder:
        return engine.git.folder(facts.task)
    branch = works.branch(engine, facts)
    return engine.git.worktree_of(branch) if branch else None


def setup_mark(engine, works, facts):
    """The sha256 of the current `setup` command when the worktree's marker holds exactly that, else "" (no marker, or another command's)."""
    folder = setup_folder(engine, works, facts)
    if folder is None:
        return ""
    marker = Path(folder) / MARKER_DIR / SETUP
    try:
        held = marker.read_text()
    except OSError:
        return ""
    return held if held == setup_digest(setup_command(engine)) else ""


def wait_for_chat(engine, ref):
    """A role is about to start: the owner's messages admitted before it are sent first (with the session the last role recorded)."""
    from . import chat          # chat imports inbox, which imports this module
    if chat.pending(engine, ref):
        chat.flush(engine, ref)


# ---- who uses a branch (C9)

def run_entry(entries, branch):
    """The latest `{branch, run}` entry of `entries` for `branch`, else None."""
    return next((e for e in reversed(entries) if e.get("branch") == branch and "run" in e), None)


def holds(entries, branch):
    """Whether the journal `entries` runs on `branch` now: its latest run entry is `taken`, or a step started on it is not finished."""
    latest = run_entry(entries, branch)
    return bool(latest and latest["run"] == TAKEN) or any(
        e.get("branch") == branch for started in unfinished(entries).values() for e in started)


def journals_of(engine):
    """`[(Ref, entries)]` of every reference of the engine's repository that has a journal."""
    found = []
    for repository, name in Journal.all(engine.state):
        if repository != engine.repository:
            continue
        try:
            found.append((refs.of_name(engine.loaded, repository, name), Journal(repository, name, engine.state).read()))
        except ValueError:      # a journal of no workflow of the settings
            continue
    return found


def branch_users(engine, branch):
    """The references of the repository running on `branch` now: from the first step of a round until it ends, except while the
    reference waits on an ask or a fact of its workflow's `waits` (it journals `{branch, run: released}` then)."""
    return [ref for ref, entries in journals_of(engine) if holds(entries, branch)]


def worktree_keepers(engine, branch):
    """The references whose round on `branch` has begun and not ended: they keep its worktree, waiting included."""
    return [ref for ref, entries in journals_of(engine)
            if begun(live := entries[last_ended(entries) + 1:]) and any(e.get("branch") == branch for e in live)]


@contextmanager
def branch_lock(engine, branch):
    """A mutex over taking `branch` (a file lock, no state): `<state>/locks/<repository>/<branch>.lock`, "/" as "%2F"."""
    root = engine.state if engine.state is not None else state_root()
    path = Path(root) / "locks" / engine.repository / (branch.replace("/", "%2F") + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def merge_lock(engine, target):
    """A mutex over merging into `target`: the read of its head, the up-to-date check, the merge and the check of its result are one span."""
    return branch_lock(engine, f"merge:{target}")


def take_branch(ctx):
    """Take the branch for the step about to start: an `Outcome` waiting on whoever else runs on it, else None with `{branch, run: taken}` journalled."""
    if not ctx.branch:
        return None
    with branch_lock(ctx.engine, ctx.branch):
        others = [ref for ref in branch_users(ctx.engine, ctx.branch) if ref != ctx.ref]
        if others:
            return Outcome(Wait(f"branch busy: {others[0].text()}"), None, f"{ctx.branch} is used by {', '.join(r.text() for r in others)}")
        if not holds(ctx.journal.read(), ctx.branch):
            ctx.journal.append({"branch": ctx.branch, "run": TAKEN, "source": "engine"})
    return None


def release_branch(ctx):
    """Give the branch back (the round waits on the owner or on a fact, or has ended): `{branch, run: released}`, once."""
    latest = run_entry(ctx.journal.read(), ctx.branch) if ctx.branch else None
    if latest and latest["run"] == TAKEN:
        ctx.journal.append({"branch": ctx.branch, "run": RELEASED, "source": "engine"})


def journal_target(engine, ref, journal, entries):
    """The entries of a reference whose workflow has `needs_epic_branch` false, with its `{target}` journalled once at its first step: resolved as a task's is
    (the `base` setting), then kept, so that a newer release branch never moves it. Unresolvable: left to the steps."""
    loaded = engine.loaded
    if not works_on_of(engine, ref).branchless_target or loaded.workflow_value(ref.repository, ref.workflow, "needs_epic_branch", True) \
            or epics.recorded_target(entries) is not None:
        return entries
    try:
        target = targets.of_settings(loaded, engine.repository, ref.workflow, engine.git, engine.host)
    except targets.NoTarget:
        return entries
    journal.append({"target": target, "source": "engine"})
    return journal.read()


def step(engine, ref):
    """One step of reference `ref`; returns an `Outcome`."""
    journal = Journal(engine.repository, ref.name(), engine.state, first={"workflow": ref.workflow, "source": "engine"})
    with locked(journal.path.with_suffix(".lock")) as free:
        if not free:
            return Outcome(Wait("busy"), None, "another step of this reference is running", tokens=0)     # 0: not counted
        entries = journal.read()
        workflow = flow_of(engine, ref, entries, journal)
        if isinstance(workflow, Outcome):
            return workflow
        if isinstance(workflow, SchemeFlow):        # the pin goes in before the first entry of a round
            journal = PinnedJournal(journal, lambda: workflow.scheme)
        if engine.workflow is None and entries and (why := refs.idle(engine.loaded, engine.repository, ref, entries)):
            return Outcome(Wait(why), None, "nothing is started or stepped on it")
        entries = journal_target(engine, ref, journal, entries)
        facts = read(engine, ref, entries)
        ctx = Ctx(engine, ref, journal, entries, facts, workflow)
        found = recover(ctx)
        if found.settled is not None:       # counted after the record: the caller goes on with the other branches
            after = journal.read()
            if (stopped := stop_at_end(ctx, after, workflow.decisions(read(engine, ref, after), after))) is not None:
                return stopped      # the recorded result led a branch to an end while another branch's agent runs
            return replace(found.settled, tokens=len(workflow.active_tokens(facts, after)))
        busy_tokens = {token for _node, token in found.running}      # a token with a running agent is one branch: it goes on when the agent ends
        if "" in busy_tokens:       # no fork: nothing is decided, written or ended under the live agent
            return Outcome(Wait(found.running[0][0]), None, found.pending.note)
        if ctx.works.before and (refused := ctx.works.before(ctx)) is not None:
            return refused
        decisions = workflow.decisions(facts, entries)
        tokens = len(workflow.active_tokens(facts, entries))
        launchable = [d for d in decisions if isinstance(d, Step) and d.token not in busy_tokens]
        if engine.hold:
            begun_before = unfinished(entries)
            launchable = [d for d in launchable if (d.name, d.token) in begun_before]
        for ask in decisions:       # a question of one branch is recorded while another branch launches
            if isinstance(ask, Ask) and launchable:
                ctx.token = ask.token
                idle(ctx, ask, record_only=True)
        ctx.token = ""
        if launchable:
            decision = launchable[0]
            if (busy := take_branch(ctx)) is not None:
                return replace(busy, tokens=tokens)
            if kind_of(ctx, decision.name) == "role":
                wait_for_chat(engine, ref)
            ctx.via, ctx.token = decision.via, decision.token
            return replace(run_step(ctx, decision.name), more=len(launchable) > 1, tokens=tokens)
        for decision in decisions:
            if isinstance(decision, End):
                return stop_at_end(ctx, entries, decisions) or ended(ctx, decision)
        outcomes = []
        for decision in decisions:
            if isinstance(decision, (Ask, Wait)):
                ctx.token = decision.token
                outcomes.append(idle(ctx, decision))
        ctx.token = ""
        if found.pending is not None:
            return Outcome(Wait(found.running[0][0]), None, found.pending.note, tokens=tokens)
        if outcomes:
            return replace(outcomes[0], tokens=tokens)
        if engine.hold and isinstance(decisions[0], Step):      # a wait with a note: tried again at a later poll
            return Outcome(Wait(decisions[0].name), None, "nothing new starts now", tokens=tokens)
        return Outcome(decisions[0], tokens=tokens)


def stop_at_end(ctx, entries, decisions):
    """An `end` reached in a branch while another branch's agent runs: the same `stopping` entry as the owner's Stop writes (the daemon then
    signals the processes and writes the stop); the `Outcome` of the wait for it, else None."""
    end = next((d for d in decisions if isinstance(d, End)), None)
    if end is None or not (handles := running_handles(entries[last_ended(entries) + 1:])):
        return None
    ctx.journal.append({"stopping": handles, "source": "engine", "reason": end.reason})
    return Outcome(Wait("stopping"), None, f"{end.reason}: the processes of the other branches are being stopped", tokens=1)


def idle(ctx, decision, record_only=False):
    """A decision that launches nothing: the question of an ask is recorded (`record_only`: nothing else), an `auto_yes` is passed, a wait on a
    fact notices and releases the branch; the `Outcome` of it."""
    workflow, facts = ctx.flow, ctx.facts
    if record_only:
        if workflow.node_kind(decision.step) == "ask" and isinstance(workflow, SchemeFlow):
            ask_run(ctx, decision.step)
        else:
            question(ctx, decision.step, decision.options, **shown(ctx, decision.step))
        return None
    if isinstance(decision, Wait) and (auto := workflow.auto_yes(decision.step)) \
            and ctx.engine.loaded.repository_value(ctx.engine.repository, auto):
        return pass_owner_yes(ctx, decision.step)
    if isinstance(decision, Wait) and workflow.waits_on_fact(decision) and not workflow.waiting(decision):      # a holding gate has its row's note instead
        notice(ctx, decision.step)
        release_branch(ctx)
        return Outcome(decision)
    options = decision.options if isinstance(decision, Ask) else {}
    if isinstance(workflow, SchemeFlow) and workflow.node_kind(decision.step) == "ask":
        ask_run(ctx, decision.step)
    elif isinstance(decision, Ask) or workflow.node_kind(decision.step) == "ask":
        question(ctx, decision.step, options, **shown(ctx, decision.step))
    if isinstance(decision, Ask) or workflow.node_kind(decision.step) == "ask" or workflow.waiting(decision):
        release_branch(ctx)
    note = "options: " + ", ".join(options) if options else (facts.wait_note if workflow.waiting(decision) else "")
    return Outcome(decision, None, note)


def pass_owner_yes(ctx, step):
    """The step's `auto_yes` setting: the review and the checks are done on this head, so the owner's yes is
    recorded by the setting, for this head only (`per.head` asks for it again on a new one)."""
    return record(ctx, step, Done("yes", head=ctx.facts.head, source="setting", commit=ctx.facts.commit))


def ended(ctx, decision):
    """The reference's round has ended: the engine's own work on it is cleaned up, once per round (nothing to clean when it never worked on it).
    A workflow with `again_when` records what the round worked on (`again`), for the next round to compare."""
    if not ctx.entries:
        return Outcome(decision)
    last = last_ended(ctx.entries)
    on_end = ctx.flow.on_end()
    if ctx.flow.again_when():
        worked = begun(ctx.entries[last + 1:], on_end or None)
    else:
        worked = last < 0                                   # the report reads it: once per task
    if worked:
        ctx.journal.append({"ended": decision.reason, "again": again_value(ctx), "source": "engine"})
    release_branch(ctx)
    entries = ctx.journal.read()
    if not on_end or any(e.get("step") == on_end and e.get("result") in ("ok", KEPT) for e in entries[last_ended(entries) + 1:]):
        return Outcome(decision)
    keepers = [ref for ref in worktree_keepers(ctx.engine, ctx.branch) if ref != ctx.ref] if ctx.branch else []
    if keepers:                 # another reference's round still works in this worktree: its cleanup, the last, removes it
        kept = record(ctx, on_end, Done(KEPT, {"kept_for": [r.text() for r in keepers]}))
        return Outcome(decision, kept.result, kept.note)
    done = run_step(ctx, on_end)
    return Outcome(decision, done.result, done.note)


def again_value(ctx):
    """What the round worked on: the `again_when` fact as recorded on the entry of its last step listed under it, else its value now."""
    fact = ctx.flow.again_when()
    if not fact:
        return None
    first = ctx.flow.per_first(fact)
    entry = next((e for e in reversed(ctx.round) if e.get("step") == (first or None)), None)
    return entry_value(entry, fact) if entry else PER[fact](ctx.facts, ctx.round)


def render(outcome):
    decision, tail = outcome.decision, f" ({outcome.note})" if outcome.note else ""
    if isinstance(decision, Step):
        return f"step {decision.name}: {outcome.result or 'not done'}{tail}"
    if isinstance(decision, Wait):
        return f"wait {decision.step}{tail}"
    if isinstance(decision, Ask):
        return f"ask {decision.step}{tail}"
    return f"end: {decision.reason}"


def connect(loaded, repository):
    """The engine of `repository` on its real adapters, all built from the settings."""
    from . import trackers
    from .adapters import git
    from . import agents
    settings.require_handed_over(loaded, repository)
    tracker, host = trackers.connect(loaded, repository)
    engine = Engine(loaded, repository, tracker, host, git.connect(loaded, repository, host), agents.connect(loaded))
    return guard.protect(engine) if loaded.value(f"repositories.{repository}.public", False) else engine
