"""One tracker card run on the Hermes Kanban board.

The board does the work: the worker profile writes and commits the change, the reviewer profile reviews it to
approval (`kanban_request_review` / `kanban_request_changes`). The harness does what the board does not:

- `start`: reads the card from the tracker, makes the task worktree on the PR branch from the project's target
  (or from a parent run's PR branch, a stacked PR), runs the project's `prepare`, puts a real copy of the
  project's `AGENTS.md` in it (Hermes skips a context file that links outside the git root), and creates the
  board task with the card and the project's rules for this run.
- `deliver`: once the board task is done, runs the project's `verify` on the clean head; on success pushes the
  branch and opens the PR (labels and reviewers from the project's areas); on failure gives the worker a
  follow-up task with the output, at most `limits.verify.max_fixes` times, then asks the owner.
- `sweep`: delivers every run whose board task is done; a script-only cron job runs it.

State: `<git dir>/harness/kanban/<run>.json`; the run id is `<key>-<number>`.
"""
import contextlib
import copy
import fcntl
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from . import action_run, alarms, card_edits, clone_sync, item_collection, item_gate, language, merge_condition, pr_rules, projection, regenerate, status_journal
from .language import say
from . import items
from .items import marked
from ..settings import card_edits as card_edits_data, config, roles as role_data
from . import review_cap
from .handoff import HandoffError
from ..adapters.github import colleague_reviews
from ..adapters.github.git_tools import TargetError, gh_open_pr, git, resolve_target, slug



class KanbanError(Exception):
    pass


def recollect(project, state_dir, s):
    """Re-reads the subjects of a run (the board's owner decisions, the PR) before a gate (docs/items.md §3); a
    failed read leaves a subject `unreadable`, and the gate refuses for it."""
    item_collection.recollect(project, items.Store(state_dir), s)


def no_gate(project, action, subject, **question):
    """Approvals for callers that have none (approvals.gate is the owner's): every action goes."""
    return "go"


def hermes():
    return os.environ.get("HARNESS_HERMES", "hermes")


def kanban(*args):
    done = subprocess.run([hermes(), "kanban", *args], capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise KanbanError(f"hermes kanban {args[0]}: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout


def worktree_path(repo, run_id):
    """`<repo>/.worktrees/<run>`: never inside `.git`, where TypeScript reports TS2742 for every zod schema type."""
    return Path(repo) / ".worktrees" / run_id


def move_out_of_git(state_dir, s):
    """Runs started before the rule kept their worktree under `.git`: move it once the board task is done."""
    tree = Path(s["worktree"])
    if ".git" not in tree.parts:
        return
    repo = Path(state_dir).parent.parent
    target = worktree_path(repo, s["id"])
    target.parent.mkdir(exist_ok=True)
    git(repo, "worktree", "move", str(tree), str(target))
    s["worktree"] = str(target)
    write(state_dir, s)


def state_dir_of(repo):
    """`<git common dir>/harness`: operational state stays with the repository, outside its worktrees."""
    common = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            check=True, capture_output=True, text=True).stdout.strip()
    return Path(common) / "harness"


def runs_dir(state_dir):
    return Path(state_dir) / "kanban"


def run_files(state_dir):
    """The run state files, not the assessments that sit beside them."""
    return sorted(p for p in runs_dir(state_dir).glob("*.json") if not p.name.endswith(".assessment.json"))


def load(state_dir, run_id, project=None):
    """The run, upgraded in memory. With the `project` whose graph it follows, a stored route to a stand role of a run
    that ends no card is cleared and the file rewritten once (`stand_route_fields`); without it the graph is unknown
    and no route is judged."""
    path = runs_dir(state_dir) / f"{run_id}.json"
    if not path.exists():
        raise KanbanError(f"no kanban run {run_id} in {runs_dir(state_dir)}")
    s = upgrade(json.loads(path.read_text()), board_tasks)
    fields = stand_route_fields(s, project) if project is not None and s.get("project") == project.name else {}
    if fields:
        write(state_dir, s, **fields)
    return s


def save(state_dir, s):
    path = runs_dir(state_dir) / f"{s['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2, ensure_ascii=False))
    tmp.replace(path)


SCHEMA = 2
# the phases a run ends in: the project's `on_run_end` commands and the stop of the worktree's processes belong to each
# (core/run_end.py); a run that goes back to work loses the record of the end it had
RUN_END_PHASES = ("MERGED", "DECLINED", "REMOVED")
IMMUTABLE = ("run_id", "kind", "project", "card", "pr_number", "branch", "parent_run")    # fixed when the run starts
# the attempt state a board task status stands for; a status the board adds later is `unknown`, never a guess
ATTEMPT_STATE = {"triage": "running", "todo": "running", "ready": "running", "running": "running", "review": "review",
                 "blocked": "blocked", "done": "done", "archived": "failed"}
# the attempt state a board run stands for by its outcome; an outcome the board adds later is a failure of the run
RUN_STATE = {"review_requested": "review", "changes_requested": "changes", "completed": "done", "blocked": "blocked"}
ENDED_ATTEMPT = ("done", "changes", "failed")
pr_url = projection.pr_url


def stamp(epoch=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def board_time(value):
    """A time the board gives (epoch seconds, an int or a string) as a stamp; None when it gives none."""
    try:
        return stamp(int(value)) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def pr_ref(url, head=None, number=None):
    number = projection.pr_number(url) if url else number
    return {"number": number, "head": head, "url": url} if url or number else None


def with_head(s, head):
    """The `pr` of the run `s` with `head` as its head: the PR as it stands on the forge now."""
    return {**(s.get("pr") or {"number": s.get("pr_number"), "url": None}), "head": head}


def identity(project, kind, *, run_id, branch, card=None, parent_run=None, pr_number=None):
    """The fields of a schema 2 run that never change, with the empty mutable ones (`attempts`, `step`)."""
    return {"schema": SCHEMA, "run_id": run_id, "kind": kind, "project": project.name, "card": card, "branch": branch,
            "parent_run": parent_run, "pr_number": pr_number, "step": None, "attempts": []}


def stand_route_fields(s, project):
    """The fields that clear a route of the run `s` to a role holding a stand in the graph of `project`, when the run
    ends no card (`replaces_with_delivery`: a sync or a fix run); empty when it holds none. A route of this kind
    written before that rule would start a check the run has no card for. The caller names the graph that governs the
    run: a bulk load (`load`) first checks that the run is the project's own (two projects may share a repository, so
    a state directory; a schema 1 file records no owner), while the run being executed (`follow_route`) is the
    project's by construction and is never started on a stand."""
    named = [key for key in ("route_start", "route_wait")
             if (s.get(key) or {}).get("role") and replaces_with_delivery(project, s, s[key]["role"])]
    if not named:
        return {}
    dropped = ", ".join(f"{key} to {s[key]['role']}" for key in named)
    note = f"dropped {dropped}: the run ends no card, it delivers"
    return {**dict.fromkeys(named), "history": [*(s.get("history") or []), {"note": note}]}


def upgrade(s, board=None):
    """A schema 1 run as a schema 2 record, in memory only: one attempt per board task with what the file does not
    say left `None` (the role, times, head, outcome), the state read from the board task `board(ids)` shows, else
    `unknown`. Nothing is rewritten; the next real change of the run stores it."""
    if s.get("schema") == SCHEMA:
        return s
    s = dict(s)
    ids = s.get("tasks") or []
    status = {}
    if board and ids:
        try:
            status = {shown["task"]["id"]: shown["task"].get("status") for shown in board(ids)}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, KanbanError):
            status = {}
    kind = s.get("kind") or "card"
    s.setdefault("attempts", [
        {"attempt": n, "role": None, "board_task": task, "board_run": None,
         "state": ATTEMPT_STATE.get(status.get(task), "unknown"),
         "pr_head": None, "outcome": None, "started_at": None, "ended_at": None} for n, task in enumerate(ids, 1)])
    s.update(schema=SCHEMA, run_id=s.get("id"), kind=kind)
    for key, value in (("project", None), ("card", s.get("number") if kind == "card" else None),
                       ("branch", None), ("parent_run", s.get("parent")), ("pr_number", None), ("step", None)):
        s.setdefault(key, value)
    if isinstance(s.get("pr"), str):
        s["pr"] = pr_ref(s["pr"])
    return s


def settle_attempt(s, now=None, *, board_task=None, role=None, **changes):
    """Updates an attempt of the record `s` in place (the last one of `board_task` and of `role`, any by default):
    `state`, `outcome`, `pr_head`; an attempt that ended gets its end time once."""
    found = next((a for a in reversed(s.get("attempts") or []) if board_task in (None, a["board_task"])
                  and (role is None or a["role"] in (role, None))), None)
    if found:
        found.update(changes)
        if found["state"] in ENDED_ATTEMPT and not found.get("ended_at"):
            found["ended_at"] = now or stamp()


def begin_attempt(s, role, board_task, now=None):
    """Appends the next attempt of the record `s` in place, and makes the agent its current step."""
    now = now or stamp()
    attempts = s.setdefault("attempts", [])
    attempts.append({"attempt": len(attempts) + 1, "role": role, "board_task": board_task, "board_run": None,
                     "state": "running", "pr_head": None, "outcome": None, "started_at": now, "ended_at": None})
    s["step"] = {"name": f"agent:{role}", "since": now, "expect": "board.task_done"}


def set_step(s, name, expect=None, now=None):
    """Sets the current step of the record `s` in place (the caller stores it)."""
    s["step"] = {"name": name, "since": now or stamp(), "expect": expect}


def role_of(s, profile):
    """The role a board run's profile has in this run; a profile that is neither its worker nor its reviewer has none
    the file can name."""
    return next((role for role in ("worker", "reviewer") if profile and s.get(role) == profile), None)


def reset_roles(s):
    """`{board task: role}` of the review tasks a reset made (`resets` of the run, keyed by the head)."""
    return {r["task"]: r["role"] for r in (s.get("resets") or {}).values() if r.get("task")}


def follow_runs(s, shown_tasks):
    """Takes the board's runs of the run's tasks into the record `s` in place: one attempt per board run, once (the
    attempt a task was made for takes its first run, later runs of the same task are attempts of their own), the state
    from the run's outcome while the delivery has not settled the attempt, and the run still going as the current
    step. True when something changed."""
    changed = False
    for shown in shown_tasks:
        task = shown["task"].get("id") or (s.get("tasks") or [None])[-1]
        for index, run in enumerate(shown.get("runs") or []):
            key = run.get("id", f"{task}:{index}")
            role = reset_roles(s).get(task) or role_of(s, run.get("profile"))
            found = next((a for a in s["attempts"] if a.get("board_run") == key), None) or next(
                (a for a in s["attempts"] if a["board_task"] == task and a.get("board_run") is None
                 and a["role"] in (None, role) and (a["state"] not in ENDED_ATTEMPT or a["role"] is None)), None)
            state = RUN_STATE.get(run.get("outcome"), "running" if run.get("outcome") is None
                                  and not run.get("ended_at") else "failed")
            started, ended = board_time(run.get("started_at")), board_time(run.get("ended_at"))
            if found is None:
                s["attempts"].append({"attempt": len(s["attempts"]) + 1, "role": role, "board_task": task,
                                      "board_run": key, "state": state, "pr_head": None,
                                      "outcome": run.get("outcome"), "started_at": started, "ended_at": ended})
                changed = True
            elif found.get("board_run") is None or found["state"] not in ENDED_ATTEMPT:
                update = {"board_run": key, "role": found["role"] or role, "state": state, "outcome": run.get("outcome"),
                          "started_at": found.get("started_at") or started, "ended_at": ended}
                if any(found.get(k) != v for k, v in update.items()):
                    found.update(update)
                    changed = True
            if state == "running":
                name = f"agent:{role or run.get('profile')}"
                since = board_time(run.get("started_at")) or (s.get("step") or {}).get("since") or stamp()
                if (s.get("step") or {}).get("name") != name or (s["step"].get("since") != since):
                    s["step"] = {"name": name, "since": since, "expect": "board.task_done"}
                    changed = True
    return changed


# What a step waits for, as the name of the event or result that ends it (`step.expect`; `status` shows it).
EXPECTS = ("board.task_done", "check.finished", "push.done", "pr.opened", "pr.merged", "pr.review_activity",
           "merge.done")
# The texts earlier versions stored as `step.expect`, as the event they described: a run begun before the names kept
# its text in the file, and `expect_name` reads it as the name.
LEGACY_EXPECTS = {
    "the board task's review": "board.task_done",
    "the orchestrator's decision on the open findings": "board.task_done",
    "the exit code of the project check": "check.finished",
    "the fast-forward push of the merge": "push.done",
    "the decision on the threads and the owner's Yes, then the push": "pr.review_activity",
    "the PR's review and merge": "pr.merged",
    "approval, green checks and the owner's Yes": "pr.merged",
    "the forge to show the PR merged": "pr.merged",
    "the owner's Yes, then the push": "pr.opened",
}
# Texts that ended in a target or a batch branch.
LEGACY_EXPECT_PREFIXES = {
    "the owner's Yes or the live check, then the merge into ": "merge.done",
    "the merge into the batch branch ": "merge.done",
    "the merge of the batch into ": "merge.done",
    "the merge into ": "merge.done",
    "the live check after the merge into ": "check.finished",
}


def expect_name(expect):
    """`expect` of a stored step as the name of an event: a name stays, a text an earlier version stored becomes the
    event it described, anything else is unknown (None)."""
    if expect in EXPECTS or expect is None:
        return expect
    if expect in LEGACY_EXPECTS:
        return LEGACY_EXPECTS[expect]
    return next((name for prefix, name in LEGACY_EXPECT_PREFIXES.items() if str(expect).startswith(prefix)), None)


# Called with `(state_dir, run)` after a write that changed the run's step (`run_steps.sync_title`, installed by the
# command line); None: nothing follows a step.
STEP_HOOK = None


def write(state_dir, s, *, step=None, expect=None, attempt=None, settle=None, pr=None, board=None, **fields):
    """The one write of a run's record, and the only caller of `save`. `fields` are set as they are; `pr` is
    `{number, head, url}`; `step` names what the run does now (`expect`: what it waits for), with the time it began;
    `board` (the board tasks of the run as `hermes kanban show` gives them) takes their runs in as attempts (see
    `follow_runs`); `settle` updates an attempt (see `settle_attempt`) and `attempt` (`role`, `board_task`) appends a
    new one, in that order; a new attempt makes the agent the step unless `step` says otherwise. Every field of the
    identity (`IMMUTABLE`, a null one too) must equal the stored one; a schema 1 file fixes only the fields it had.
    One atomic `save`: a failure leaves the file, and `s`, as they were."""
    new = upgrade(copy.deepcopy(s))
    before = (new.get("step") or {}).get("name")
    new.update(fields)
    if "phase" in fields and fields["phase"] not in RUN_END_PHASES:
        new.pop("run_end", None)
    if pr is not None:
        new["pr"] = pr
    now = stamp()
    if board:
        follow_runs(new, board)
    if settle:
        settle_attempt(new, now, **settle)
    if attempt:
        begin_attempt(new, attempt["role"], attempt["board_task"], now)
    if step:
        new["step"] = {"name": step, "since": now, "expect": expect}
    path = runs_dir(state_dir) / f"{new.get('id')}.json"
    if path.exists():
        stored = json.loads(path.read_text())
        fixed = ({key: stored.get(key) for key in IMMUTABLE} if stored.get("schema") == SCHEMA else
                 {key: value for key, value in upgrade(stored).items() if key in IMMUTABLE and value is not None
                  and (key != "kind" or "kind" in stored)})
        for key, value in fixed.items():
            if new.get(key) != value:
                raise KanbanError(f"{new['id']}: {key} of a run is fixed ({value!r}, not {new.get(key)!r})")
    save(state_dir, new)
    s.update(new)
    if STEP_HOOK and (s.get("step") or {}).get("name") != before:
        try:
            STEP_HOOK(state_dir, s)
        except Exception as error:      # showing the step is not the run's to stop
            alarms.report(f"{s.get('id')}: the step was not shown on the board ({error})")


def follow_board(state_dir, s, shown):
    """The board's runs of the task `shown` are the run's attempts: stored when they add anything (a pass that finds
    nothing new writes nothing, a schema 1 file is not rewritten by it)."""
    probe = copy.deepcopy(upgrade(s))
    if follow_runs(probe, [shown]):
        write(state_dir, s, board=[shown])


def shell(command, cwd, timeout=1800):
    done = subprocess.run(["bash", "-c", command], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout + done.stderr)[-3000:]


def verified_by(state_dir, s, command, cwd):
    """The project check as a delivery action: the step is `verify` while it runs; `(exit code, output tail)`."""
    write(state_dir, s, step="verify", expect="check.finished")
    return shell(command, cwd)


def merge_steps(s):
    """The merges of stacked PRs the harness could not finish: the worker completes them before the card."""
    if not s.get("merging"):
        return []
    first, *rest = s["merging"]
    lines = ["## Finish the merges first",
             f"The branch is in the middle of `git merge origin/{first['branch']}` (PR #{first['number']}); it conflicts in: "
             f"{', '.join(first['conflicts'])}. Resolve the conflicts so that both pull requests keep their intent "
             "(read both diffs; the later one may rely on code the other removes), then `git commit`."]
    for pr in rest:
        lines.append(f"Then `git merge origin/{pr['branch']}` (PR #{pr['number']}) and resolve its conflicts the same way.")
    lines += ["Run the tests of the files the merges touched, then do the card below. Say in the handoff what you resolved and how.", ""]
    return lines


def card_number(s):
    """The tracker card of a run: its number, or the one in the ref (`ACME-1537`, `SC-1528`)."""
    if s.get("number"):
        return int(s["number"])
    found = re.search(r"-(\d+)$", s.get("ref") or "")
    return int(found.group(1)) if found else None


def move(project, tracker, s, event, *, state_dir=None, gate=None, head=None, verified=False, strict=False):
    """Moves the run's card to the column the project names for `event`; a tracker that cannot, or a failure, is
    skipped: the run goes on. The issue of a GitHub project goes through its stored projection instead
    (projection.py), and only through the issue number the run itself holds (`s["number"]`, never one read off a
    `PR-N` ref): asked on `tracker_move` with `gate`, written at once when there is one, else left pending for the
    next sweep; `head` is the verified head of the event, `verified` a merge verified into the target. With
    `strict` a projection that cannot be stored raises, so that the caller does not go on as if it were."""
    slug, number = config.status_event(project.statuses, event), card_number(s)
    if projection.applies(project):
        number = s.get("number")
        if state_dir is None or tracker is None or number is None:
            return
        try:
            record = projection.propose(project, state_dir, s, event, number=number, head=head, verified=verified)
        except Exception as error:
            if strict:
                raise
            alarms.report(f"card {number} not projected for {event} ({error})")
            return
        try:
            if record and gate:
                projection.process(project, state_dir, tracker, number, gate, run=s)
        except Exception as error:      # the tracker is not the run's to stop
            alarms.report(f"card {number} not projected for {event} ({error})")
        return
    if not slug or number is None or tracker is None or not getattr(tracker, "set_status", None):
        return
    try:
        if state_dir is None:
            tracker.set_status(number, slug)
            return
        if event == "merged":       # the merge write is owed until the tracker has it: the next sweep tries again
            status_journal.owe(state_dir, s, event, slug)
        outcome = status_journal.write_status(project, state_dir, tracker, s, event, slug)
        if outcome == status_journal.DEFERRED:
            alarms.report(f"card {number} not moved to {slug}: its status cannot be read now, nothing is written")
        elif event == "merged":
            status_journal.paid(state_dir, s)
    except Exception as error:      # the tracker is not the run's to stop
        alarms.report(f"card {number} not moved to {slug} ({error})")


def graph_of(project):
    return getattr(project, "roles", None) or role_data.shipped()[role_data.DEFAULT_PRESET]


def replaces_with_delivery(project, s, role):
    """Whether a route to the role named `role` is replaced by delivery in the run `s`: a role that holds a stand
    checks the card's own work, and a sync or a fix run of an open PR has no card of its own to check."""
    found = graph_of(project).roles.get(role)
    return bool(found and found.stand) and not status_journal.ends_card(s)


def run_roles(project):
    """`(writer, reviewer)`: the first two enabled roles of the project's chain (settings/roles.py) a card run is made
    of. The reviewer needs a verdict with a neutral effect: the one it ends with at the review limit."""
    graph = graph_of(project)
    chain = graph.enabled()
    if len(chain) < 2:
        raise KanbanError(f"project {getattr(project, 'name', '?')}: role preset {graph.name} has {len(chain)} enabled "
                          "chain role(s); a card run needs a writer and a reviewer")
    if limit_verdict(chain[1]) is None:
        raise KanbanError(f"project {getattr(project, 'name', '?')}: the reviewer role {chain[1].name} of preset "
                          f"{graph.name} has no verdict with a neutral effect: the review limit has no other way to "
                          "leave the review")
    return chain[0], chain[1]


def limit_verdict(reviewer):
    """The verdict the reviewer ends with at the round limit when a finding is open: its first neutral one."""
    return next((verdict for verdict in reviewer.verdicts if reviewer.effect(verdict) == "neutral"), None)


def brief_file(role):
    """The role's brief: in the config repository (`roles/<role>.md` by default), else the shipped default."""
    repo = config.config_repo()
    return role_data.brief_path(role, repo) or repo / role.brief


def roles(project, s):
    """Who does what on this card: a profile is an account, the role and its brief come from the project's roles."""
    worker, reviewer = run_roles(project)
    return ["## Who does what",
            f"- {s['worker']}: worker, follow {brief_file(worker)}, its section \"On the Hermes Kanban board\" included.",
            f"- {s['reviewer']}: reviewer, follow {brief_file(reviewer)}, its section \"On the Hermes Kanban board\" included.",
            "Your name is the Assignee of your task context: do the role listed for it.",
            f"- {limit_line(project)}",
            ""]


def limit_line(project):
    """The review round limit of the project's reviewer role, in the form the hook `review_cap` reads from the body."""
    reviewer = run_roles(project)[1]
    return review_cap.limit_line(reviewer.round_limit, limit_verdict(reviewer))


AUDIENCES = (("owner", "Owner", "summaries, board comments, item evidence and reasons, `question.txt`, the assessment's "
                                "owner fields"),
             ("tracker", "Tracker", "cards and tracker comments"),
             ("code", "Code", "code, comments in code, commit messages"),
             ("colleagues", "Colleagues", "PR texts and replies on GitHub"))


def language_lines(project):
    """The brief's section that names the language of each text the roles write (`language`, docs/items.md §9)."""
    settings = language.settings_of(project)
    return ["## Languages", *[f"- {title} ({what}): {language.name_of(settings[audience])}"
                              for audience, title, what in AUDIENCES], ""]


def approval_lines(project):
    """The reviewer's instruction when the run's own review approves the merge (`merge.approver = run`): the GO names the
    head it approves."""
    if merge_condition.approver_of(project) != "run":
        return []
    return ["- Reviewer: on GO complete the task with `metadata={\"verdict\": \"go\", \"head\": \"<full SHA of the reviewed head>\", "
            "\"approved_commit\": \"<the same SHA>\"}`; the harness merges only that head. A NO_GO is `no_go` with the same `head`."]


def start_line(s):
    """Where the worktree starts: the base commit, or for a stacked card the lowest PR's head with the other PRs
    merged in (the worker builds on all of them)."""
    stacked = s.get("stacked_prs") or []
    if not stacked:
        return f"base commit {s['base_sha']}"
    left = {m["number"] for m in s.get("merging") or []}
    merged = [f"#{p['number']}" for p in stacked[1:] if p["number"] not in left]
    return (f"starts at {s.get('start_sha') or s['base_sha']}: the head of PR #{stacked[0]['number']}"
            + (f" with PR {', '.join(merged)} merged in" if merged else "")
            + "; build on all of it, the PR targets the lowest one's branch")


def local_commit_lines(s):
    """A card the harness merges into the local target itself: the commit carries the trailer the repository's hook
    and the merge check read."""
    if s.get("batch"):
        batch = s["batch"]
        where = (f"You are on the batch branch {batch['branch']} itself: you are the last card of the batch, every other "
                 "card is merged in. Do your own work here, on top of theirs; the harness runs the project's final check and "
                 "the delivery of the whole batch after you"
                 if batch["checker"] else f"The harness merges your branch into the batch branch {batch['branch']} "
                 "(not into the target) after review, with no project check of your own")
        return [f"- {where}. Commit with explicit paths; the message is a Conventional Commit whose body ends with the "
                f"line `Task: {s['trailer']}` (every commit, a merge of the batch branch too). Never push, never open a "
                "PR, never merge into the target, never write to the tracker, never take a stand server's "
                "Allocation for yourself: the live check of the batch is the harness's step `qa`, run by a QA."]
    return [f"- Commit on {s['branch']} with explicit paths; the message is a Conventional Commit whose body ends with "
            f"the line `Task: {s['trailer']}` (every commit, a merge of {s['target']} too). Never push, never open a PR, "
            "never merge into the target, never write to the tracker: the harness merges locally after the project check "
            "and writes the status."]


def tests_line(verify):
    """Who runs which tests: the worker the tests of its files, the reviewer none, the harness the project check
    once before the merge (`test_gate.py` refuses the rest)."""
    return (f"- Tests: run only the tests of the files you changed; the reviewer runs no tests. The harness runs "
            f"the project check `{verify}` before the merge and sends a failure back; a whole-suite run here is refused.")


RERUN = "run the tests that failed again (the harness runs the project check after the review)"


def brief(project, issue, s):
    verify = (project.verify or "").replace("{base}", s["base_sha"])
    lines = [
        f"Repository worktree: {s['worktree']} (branch {s['branch']}, {start_line(s)}). Follow AGENTS.md "
        "in that directory and the guides its code guide table lists.",
        "",
        *merge_steps(s),
        issue["body"].strip(),
        "",
        *roles(project, s),
        *language_lines(project),
        "## How to work",
        "- First check the size: when the card holds several independent mechanisms, so one PR would be hard to "
        "review, write no code and finish with the verdict `split` and the parts you see in the summary (the "
        "architect splits cards, not you). Finish every task with a verdict; never block it.",
        "- TDD as AGENTS.md says: list the cases, write the failing tests first, run them red, then the code.",
        *([f"- Project notes: {project.notes.strip()}"] if project.notes else []),
        *([tests_line(verify)] if verify else []),
        *(local_commit_lines(s) if s.get("trailer") else [
            f"- Commit on {s['branch']} with explicit paths; the message is a Conventional Commit ending with "
            f"`[{s['ref']}]`. Never push, never open a PR, never write to the tracker: the harness does that."]),
        *([f"- This change retires old paths over checkpoint `{s['retirement_base']}`. Do not change the replacement. "
           "If the replacement needs a change, stop and report it: it must be checked before removal.",
           f"- Reviewer: inspect the entire diff from `{s['retirement_base']}`. Approve only if it leaves the proved "
           "replacement unchanged except for retiring its legacy paths. On approval complete with "
           f'`metadata={{"retirement": {{"base": "{s["retirement_base"]}", "head": "<full reviewed SHA>", '
           '"replacementUnchanged": true}}}`.'] if s.get("retirement_base") else []),
        f"- When done, call kanban_request_review with reviewer \"{s['reviewer']}\"; put what changed and the "
        "commands you ran with their results in the handoff. In metadata.pr_text provide the complete PR text in the "
        "colleagues language: What changed bullets and checks run with their results, separate from the owner summary. "
        "Reviewer: check that the PR text is in the colleagues language and matches the change.",
        *item_gate.shape_lines(s),
        *approval_lines(project),
    ]
    return "\n".join(lines)


def start(project, number, state_dir, tracker, *, worker, reviewer, on=None, on_prs=()):
    """A new run. A local delivery claims the card first (local_delivery.start) and then makes the run the same way."""
    if project.delivery != "local":
        return make_run(project, number, state_dir, tracker, worker=worker, reviewer=reviewer, on=on, on_prs=on_prs)
    from . import local_delivery
    return local_delivery.start(project, number, state_dir, tracker, on=on, on_prs=on_prs,
                                make=lambda **local: make_run(project, number, state_dir, tracker, worker=worker,
                                                              reviewer=reviewer, **local))


def make_run(project, number, state_dir, tracker, *, worker, reviewer, on=None, on_prs=(), trailer=None, executor=None,
             made=None, batch=None, intent=status_journal.ABSENT):
    run_id = f"{project.key}-{number}"
    if (runs_dir(state_dir) / f"{run_id}.json").exists():
        raise KanbanError(f"{run_id} already has a kanban run; see `singlepane kanban show {run_id}`")
    issue = tracker.issue(number)
    if issue.get("state") == "closed":
        raise KanbanError(f"{run_id} is closed in the tracker")
    run_roles(project)
    repo = Path(project.repo)
    target, source = resolve_target(repo, project.target)
    base_ref, parent = (batch["branch"] if batch else source), None     # a batch member is cut from its batch's head
    if on:
        parent = load(state_dir, on, project)
        if parent.get("phase") != "PR_OPEN":
            raise KanbanError(f"{on} has no open PR to stack on (phase {parent.get('phase')})")
        git(repo, "fetch", "origin", parent["branch"])
        base_ref = f"origin/{parent['branch']}"
    stack = []
    for pr in sorted(on_prs):
        head = gh("pr", "view", str(pr), "--json", "headRefName,state", "--jq", ".state + \" \" + .headRefName",
                  cwd=repo).split()
        if head[0] != "OPEN":
            raise KanbanError(f"PR #{pr} is {head[0].lower()}, not open: nothing to stack on")
        git(repo, "fetch", "-q", "origin", head[1])
        stack.append((pr, head[1]))
    if stack:   # several blockers: branch from the lowest one's PR branch, merge the others in (workflow/github.md)
        base_ref = f"origin/{stack[0][1]}"
    ref = f"{project.key}-{number}".upper()
    branch = f"{project.branch_type}/{project.key}-{number}/{slug(issue['title'])}".lower()
    worktree = worktree_path(repo, run_id)
    retirement_base = port = None
    if batch:
        from . import handoff
        port = handoff.build(tracker, project)
        retirement = bool(getattr(port, "checkpoint_dependencies", lambda number: ())(number))
    else:
        retirement = False
    if batch and (batch["checker"] or retirement):
        from . import local_delivery, group_delivery
        if batch["checker"]:        # the last card of the group works on the group branch itself
            branch = batch["branch"]

        def open_checked_branch():
            local_delivery.require_checkpoints(port, number, run_id)
            base = group_delivery.ref_of(repo, batch["branch"]) if retirement else None
            if batch["checker"]:
                group_delivery.add_checker(repo, branch, worktree)
            else:
                git(repo, "worktree", "add", "-q", "-b", branch, str(worktree), base)
            return base

        retirement_base = group_delivery.locked_integration(repo, local_delivery.LOCK_WAIT, open_checked_branch)
    else:
        git(repo, "worktree", "add", "-q", "-b", branch, str(worktree), base_ref)
    if made is not None:       # the proof that this call made them, for a cleanup after a later failure; the stamp
        # is the identity of the worktree's `.git` file, so a worktree re-made at this path by someone else is not it.
        # (An interrupt between the add and this line leaves a worktree behind, never removes one: it fails safe.)
        stamp = (worktree / ".git").stat()
        made.update(path=str(worktree), branch=branch, stamp=(stamp.st_ino, stamp.st_ctime_ns),
                    keep_branch=bool(batch and batch["checker"]))
    merging = []     # [(PR number, branch)]: the first conflicting merge and every PR after it, left to the worker
    for number_, other in stack[1:]:
        if merging:
            merging.append((number_, other))
            continue
        try:
            git(worktree, "-c", "user.name=anon", "-c", "user.email=anon@localhost", "merge", "-q", "--no-edit",
                f"origin/{other}")
        except subprocess.CalledProcessError:
            resolved, _ = regenerate.resolve(worktree, getattr(project, "regenerate_on_conflict", ()),
                                             identity=("-c", "user.name=anon", "-c", "user.email=anon@localhost"))
            if not resolved:
                merging.append((number_, other))
    if (repo / "AGENTS.md").is_file() and not (worktree / "AGENTS.md").exists():
        (worktree / "AGENTS.md").write_text((repo / "AGENTS.md").read_text())
    agents = repo / "docs" / "agents"
    if agents.exists() and not (worktree / "docs" / "agents").exists():
        (worktree / "docs").mkdir(exist_ok=True)
        (worktree / "docs" / "agents").symlink_to(agents.resolve())
    s = {"id": run_id, "ref": ref, "number": number, "title": issue["title"], "phase": "PREPARE", "target": target,
         "base": base_ref, "base_sha": git(repo, "rev-parse", "--short", base_ref), "branch": branch,
         "start_sha": git(worktree, "rev-parse", "--short", "HEAD"),
         "worktree": str(worktree), "parent": on,
         **identity(project, "card", run_id=run_id, branch=branch, card=number, parent_run=on),
         **({"retirement_base": retirement_base} if retirement_base else {}),
         **({"trailer": trailer, "executor": executor} if trailer else {}), **({"batch": batch} if batch else {}),
         "stacked_prs": [{"number": n, "branch": b} for n, b in stack],
         "merging": [{"number": n, "branch": b, "conflicts": git(worktree, "diff", "--name-only", "--diff-filter=U").splitlines()
                      if i == 0 else None} for i, (n, b) in enumerate(merging)], "worker": worker, "reviewer": reviewer, "tasks": [], "fixes": 0}
    write(state_dir, s)
    if project.prepare:
        code, tail = shell(project.prepare, worktree)
        if code:
            s.update(phase="PREPARE_FAILED", error=tail)
            write(state_dir, s)
            raise KanbanError(f"{run_id}: prepare failed:\n{tail}")
    created = json.loads(kanban("create", f"{ref} {issue['title']}", "--body", brief(project, issue, s),
                                "--assignee", worker, "--workspace", f"dir:{worktree}",
                                "--completion-contract", "local-only", "--max-runtime", "2h", "--max-retries", str(project.workflow.limits.board.max_retries),
                                "--idempotency-key", f"harness:{run_id}", "--json"))
    s["tasks"].append(created["id"])
    write(state_dir, s, phase="RUNNING", attempt={"role": "worker", "board_task": created["id"]})
    if tracker is not None and intent is not status_journal.ABSENT:       # a local delivery took the card first
        status_journal.claimed(state_dir, s, tracker, intent)
    elif tracker is not None and config.status_event(project.statuses, "started"):
        status_journal.claim(state_dir, s, tracker)
    move(project, tracker, s, "started", state_dir=state_dir)
    return s


THREADS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    number title url headRefName headRefOid baseRefName author { login }
    reviews(last: 50) { nodes { author { login } state body submittedAt } }
    commits(last: 1) { nodes { commit { committedDate } } }
    comments(last: 50) { nodes { databaseId author { login } body createdAt lastEditedAt } }
    reviewThreads(first: 100) { nodes { id isResolved isOutdated path line
      comments(first: 20) { nodes { databaseId author { login } body createdAt lastEditedAt } } } } } } }"""


CONVERSATION = "conversation:"


def conversation_threads(comments, head_date, me):
    """Comments on the PR itself (not on a code line) by somebody else, written or edited after the PR's head
    commit: each is a thread to answer, `conversation:<id>`; its reply goes to the PR conversation."""
    out = []
    for c in comments:
        login = (c.get("author") or {}).get("login", "")
        if not login or login.lower() == me.lower() or login.endswith("[bot]"):
            continue
        if max(c.get("createdAt") or "", c.get("lastEditedAt") or "") <= (head_date or ""):
            continue
        out.append({"id": f"{CONVERSATION}{c['databaseId']}", "isResolved": False, "isOutdated": False,
                    "path": "(PR conversation)", "line": None, "comments": {"nodes": [c]}})
    return out


def gh(*args, cwd=None):
    done = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise KanbanError(f"gh {args[0]}: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout


def pr_feedback(repo, number):
    """The PR with its unresolved review threads, from GitHub."""
    slug = gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner", cwd=repo).strip()
    owner, name = slug.split("/")
    data = json.loads(gh("api", "graphql", "-f", f"query={THREADS_QUERY}", "-F", f"owner={owner}", "-F",
                         f"name={name}", "-F", f"number={number}", cwd=repo))["data"]["repository"]["pullRequest"]
    threads = [t for t in data["reviewThreads"]["nodes"] if not t["isResolved"]]
    head = ((data.get("commits") or {}).get("nodes") or [{}])[-1].get("commit", {}).get("committedDate")
    me = gh("api", "user", "--jq", ".login", cwd=repo).strip()
    threads += conversation_threads((data.get("comments") or {}).get("nodes") or [], head, me)
    return {"slug": slug, **data, "threads": threads}


def thread_digest(threads, size=220):
    """What each thread says, for the owner's question: `{thread id: "who: the last words (path:line)"}`."""
    out = {}
    for t in threads:
        last = (t["comments"]["nodes"] or [None])[-1]
        if last:
            text = " ".join(last["body"].split())
            who = (last.get("author") or {}).get("login", "?")
            out[t["id"]] = f"{who}: {text[:size]}{'…' if len(text) > size else ''} ({t['path']}:{t['line']})"
    return out


def _cut(text, size):
    text = " ".join((text or "").split())
    if len(text) <= size:
        return text
    cut = text[:size].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"


def _plural(n, one, few, many):
    if 11 <= n % 100 <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def publish_title(s, owner=language.DEFAULT_OWNER):
    """One line for the corkboard: which PR and what Yes does."""
    name = re.sub(r"\s*\[[A-Za-z]+-\d+\]\s*$", "", s.get("title") or "")
    return language.render(say("publish_title", number=s["pr_number"], name=name), owner)


def owner_text(item, name):
    """What the agent wrote for the owner in `comment_owner` / `did_owner`; the old `comment_ru` / `did_ru` still count."""
    return item.get(f"{name}_owner") or item.get(f"{name}_ru")


def asks_owner(item):
    """A thread whose verdict is not `owner` but whose own text (`why`, `did_owner`) asks for the owner's decision."""
    return bool(ASKS_OWNER.search(f"{item.get('why') or ''} {owner_text(item, 'did') or ''}"))


def publish_question(s, assessment, owner=language.DEFAULT_OWNER):
    """The owner's question before the fixes go out, one paragraph (the corkboard loses line breaks), readable by
    someone who has not read the PR: how many remarks the reviewer left, how many were fixed, what Yes and No do,
    and for each disputed thread its file, what the reviewer asks and what the agent answers. The agent writes
    `comment_owner` and `did_owner` in the owner's language; without them a short cut of the English text stands in.
    When the agent wrote its own paragraph (`s["question"]`, a file), that paragraph is the question: the harness
    only adds what Yes and No do. The harness's own words follow `owner`."""
    def words(key, **fields):
        return language.render(say(key, **fields), owner)
    own = Path(s["question"]).read_text() if s.get("question") and Path(s["question"]).is_file() else ""
    if " ".join(own.split()):
        return " ".join(own.split()) + " " + words("yes_no_publish")
    said = s.get("said") or {}
    total = len(assessment)
    fixed = [i for i in assessment if i.get("verdict") in ("fixed", "fixed_differently")]
    disputed = [i for i in assessment if i.get("verdict") not in ("fixed", "fixed_differently")]
    remarks = words(("remarks_one", "remarks_few", "remarks_many")[_plural(total, 0, 1, 2)])
    out = [words("q_head", total=total, remarks=remarks, fixed=len(fixed))]
    out.append(words("q_disputed", count=len(disputed)) if disputed else words("q_none_disputed"))
    out.append(words("yes_no_publish"))
    for n, item in enumerate(disputed, 1):
        text = said.get(item.get("thread", item.get("item")), item.get("thread", item.get("item", "")))
        found = re.search(r"\(([^():]+?):[^():]*\)\s*$", text)
        where = found.group(1).rsplit("/", 1)[-1] if found else words("q_no_file")
        body = re.sub(r"\s*\([^()]*\)\s*$", "", text.split(": ", 1)[-1])
        asks = owner_text(item, "comment") or words("q_reviewer_says", body=_cut(body, 150))
        did = owner_text(item, "did") or _cut(item.get("why"), 200)
        out.append(words("q_remark", n=n, where=where, asks=asks, did=did)
                   + (words("q_owner_decides") if item.get("verdict") == "owner" else ""))
    return " ".join(out)


def fix_brief(project, pr, s):
    verify = (project.verify or "").replace("{base}", s["base_sha"])
    if 'items' in s:
        entries = [f"### {item['id']} — {item['source']} by {item['author']} ({item['ref']}) "
                   f"text_sha={item['text_sha']}\n{item['text']}" for item in s['items']]
        return '\n'.join([f"Repository worktree: {s['worktree']} (branch {s['branch']}, PR #{pr['number']}). "
                          "Follow AGENTS.md and its guides.", '', *roles(project, s), *language_lines(project), '## Open items', *entries, '',
                          'Treat each request as a claim to check. Never push or post on GitHub.',
                          *([tests_line(verify)] if verify else []),
                          f"Write JSON to {s['assessment']}: one entry per open item, "
                          '{"item": "<id>", "verdict": "fixed|fixed_differently|disagree|owner", '
                          '"why": "reason", "reply": null, "evidence": null, "actions": []}.',
                          f"When done, call kanban_request_review with reviewer {s['reviewer']}. "
                          'Include the complete updated PR text in metadata.pr_text in the colleagues language, with changes and check results. '
                          'The reviewer checks the PR text language and accuracy. '
                          'The reviewer checks each item against the current text and returns '
                          'metadata={"items": [{"id": "<item id>", "confirmed": true, "why": "evidence"}]}.',
                          *item_gate.shape_lines(s)])
    lines = [f"Repository worktree: {s['worktree']} (branch {s['branch']}, the head of PR #{pr['number']} "
             f"\"{pr['title']}\", base {pr['baseRefName']}). Follow AGENTS.md there and the guides its code guide "
             "table lists, the team standard included.",
             "", *roles(project, s), *language_lines(project), "## Unresolved review threads", ""]
    for t in pr["threads"]:
        where = f"{t['path']}:{t['line']}" if t.get("line") else t["path"]
        lines.append(f"### Thread {t['id']} — `{where}`" + (" (outdated)" if t["isOutdated"] else ""))
        for c in t["comments"]["nodes"]:
            lines.append(f"**{c['author']['login']}** ({c['createdAt'][:10]}): {c['body'].strip()}")
        lines.append("")
    lines += [
        "## How to work",
        "- A review comment is a claim to check, not an instruction. For each thread read the code it points at and "
        "decide on the merits: agree (fix it), agree with a different fix (fix it your way), or disagree (no "
        "change, a reply with the reason). Personal taste is not a reason to change code; a real defect, a broken "
        "guide item or a team rule is. When both the code and the proposal are flawed, look for a third option.",
        "- Fix the agreed threads with TDD where behaviour changes; commit on the branch with explicit paths, "
        f"Conventional Commits ending with `[{s['ref']}]`. Never push, never post on GitHub, never write to the "
        "tracker.",
        *([tests_line(verify)] if verify else []),
        f"- Write the assessment as JSON to {s['assessment']}: a list with one object per thread: "
        '`{"thread": "<id>", "verdict": "fixed" | "fixed_differently" | "disagree" | "owner", '
        '"why": "<one or two sentences in <tracker language>>", "comment_owner": "<what the reviewer asks, in plain <owner language>, '
        'one or two sentences>", "did_owner": "<what you did or why you disagree, in plain <owner language>, one or two '
        'sentences>", "reply": "<the reply to post, <colleagues language>, team format, or '
        'null>"}`. A thread fixed as asked has reply null (the commit answers it); a different fix or a '
        "disagreement gets a short reply; \"owner\" is a question only the owner can decide, with your recommendation "
        "in why.",
        "- `comment_owner` and `did_owner` are read by the owner on a small card with no other context: write them for "
        "someone who has not read the PR. Name the thing in plain words (what part of the code, what it does); never "
        "use a bare term that needs the diff to be understood; no code and no file names (the file is shown "
        "separately). `did_owner` says what you answered the reviewer and why. Never ask the owner a technical question "
        "inside a disagreement: decide it from the card, the code and the project rules. Only product meaning, money, "
        "keys or infrastructure get the verdict \"owner\", with the concrete question and your recommendation; the "
        "orchestrator settles those.",
        *([f"- Write the question for the owner to {s['question']}: ONE paragraph of plain <owner language>, at most 6 sentences, "
           "that he can answer without opening the PR. Say what the PR is for, how many remarks the reviewer left and how "
           "many you fixed, then for each remark you disagree with or cannot decide: what the reviewer asked (in your "
           "words, no quote) and what you answered and why. Do not say what Yes or No do: the harness adds that. Leave "
           "it out when no thread is disputed."] if s.get("question") else []),
        f"- When done, call kanban_request_review with reviewer \"{s['reviewer']}\". The reviewer checks the code, that "
        "every disagreement is justified, and that the owner's question reads clearly on its own (it rewrites it if not). "
        "Include the complete updated PR text in metadata.pr_text in the colleagues language, with changes and check results. "
        "The reviewer checks the PR text language and accuracy.",
        *approval_lines(project),
    ]
    names = {audience: language.name_of(language.settings_of(project)[audience]) for audience, *_ in AUDIENCES}
    return "\n".join(lines).replace("<owner language>", names["owner"]) \
        .replace("<tracker language>", names["tracker"]).replace("<colleagues language>", names["colleagues"])


def to_ask_again(pr):
    """Reviewers whose latest review is not an approval and who wrote in an open thread or requested changes."""
    latest = {}
    for review in pr["reviews"]["nodes"]:
        if review["author"] and review["state"] != "PENDING":
            latest[review["author"]["login"]] = review["state"]
    author = pr["author"]["login"] if pr.get("author") else None
    in_threads = {c["author"]["login"] for t in pr["threads"] for c in t["comments"]["nodes"] if c["author"]}
    return sorted(login for login, state in latest.items()
                  if state != "APPROVED" and login != author and (state == "CHANGES_REQUESTED" or login in in_threads))


def stop_processes_in(worktree, grace=5.0):
    """Stops every process that lives in the worktree (its cwd or its command line is inside): an Nx daemon started
    by a run outlives it, keeps the directory as its cwd and recreates `.nx` while the tree is deleted, so removal
    fails with 'Directory not empty' (git exit 128 or 255). The harness's own process is never stopped."""
    import signal
    import time
    proc = Path("/proc")
    if not proc.is_dir():
        return
    root = str(Path(worktree).resolve())
    inside = lambda path: path == root or path.startswith(root + "/")
    mine = {os.getpid(), os.getppid()}

    def found():
        pids = []
        for entry in proc.iterdir():
            if not entry.name.isdigit() or int(entry.name) in mine:
                continue
            try:
                cwd = os.readlink(entry / "cwd")
                cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if inside(cwd) or root + "/" in cmd:
                pids.append(int(entry.name))
        return pids

    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
        pids = found()
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and found():
            time.sleep(0.05)


def discard_worktree(repo, worktree):
    """Removes a worktree directory of a finished run. The processes still running in it are stopped first (an Nx
    daemon recreates `.nx` under the deletion). `git worktree remove` fails (128 or 255) on a directory git no
    longer knows (only leftovers such as `.nx` are there): that one is deleted as a plain directory."""
    import shutil
    worktree = Path(worktree)
    stop_processes_in(worktree)
    known = str(worktree.resolve()) in git(repo, "worktree", "list", "--porcelain")
    if known:
        git(repo, "worktree", "remove", "--force", str(worktree))
    if worktree.exists():                   # a leftover (`.nx`) that git did not or could not delete
        shutil.rmtree(worktree)
    git(repo, "worktree", "prune")


def release_old_worktree(repo, worktree):
    """The worktree of an earlier, finished fix run of the same PR blocks `worktree add` (exit 128). A clean one is
    removed (its commits are on the PR branch, the run is done); one with uncommitted work is never touched."""
    worktree = Path(worktree)
    if not worktree.exists():
        git(repo, "worktree", "prune")
        return
    dirty = git(worktree, "status", "--porcelain").strip()
    if dirty:
        raise KanbanError(f"{worktree} has uncommitted work of an earlier run; look at it before a new fix run")
    discard_worktree(repo, worktree)


def fix_pr(project, number, state_dir, *, worker, reviewer, feedback=pr_feedback, tracker=None):
    """A Kanban run that addresses the review threads of our own open PR, nothing posted until `publish`."""
    from uuid import uuid4
    from .items import Store
    try:
        open_items = [i for i in Store(state_dir).read(f'pr:{number}')['items'] if i['status'] == 'open']
    except KeyError:
        open_items = None
    run_id = f"{project.key}-pr{number}-{uuid4().hex}"
    if (runs_dir(state_dir) / f"{run_id}.json").exists():
        raise KanbanError(f"{run_id} already has a kanban run; see `singlepane kanban show {run_id}`")
    repo = Path(project.repo)
    pr = feedback(repo, number)
    if not pr["threads"] and not open_items:
        raise KanbanError(f"PR #{number} has no open items or unresolved review threads")
    git(repo, "fetch", "-q", "origin", pr["headRefName"])
    worktree = worktree_path(repo, run_id)
    release_old_worktree(repo, worktree)
    git(repo, "worktree", "add", "-q", "-B", f"harness/{run_id}", str(worktree), f"origin/{pr['headRefName']}")
    if (repo / "AGENTS.md").is_file() and not (worktree / "AGENTS.md").exists():
        (worktree / "AGENTS.md").write_text((repo / "AGENTS.md").read_text())
    agents = repo / "docs" / "agents"
    if agents.exists() and not (worktree / "docs" / "agents").exists():
        (worktree / "docs").mkdir(exist_ok=True)
        (worktree / "docs" / "agents").symlink_to(agents.resolve())
    ref = re.search(r"\[([A-Za-z]+-\d+)\]", pr["title"])
    s = {"id": run_id, "kind": "fix", "pr_number": number, "pr": pr_ref(pr["url"], pr.get("headRefOid")),
         "slug": pr["slug"], **identity(project, "fix", run_id=run_id, branch=pr["headRefName"], pr_number=number),
         "ref": ref.group(1).upper() if ref else f"PR-{number}", "title": pr["title"], "phase": "PREPARE",
         "target": pr["baseRefName"], "base": f"origin/{pr['headRefName']}",
         "base_sha": git(repo, "rev-parse", "--short", f"origin/{pr['headRefName']}"), "branch": pr["headRefName"],
         "worktree": str(worktree), "assessment": str(runs_dir(state_dir) / f"{run_id}.assessment.json"),
         "question": str(runs_dir(state_dir) / f"{run_id}.question.txt"), "threads": [t["id"] for t in pr["threads"]], "worker": worker, "reviewer": reviewer, "tasks": [], "fixes": 0,
         "reviewers": to_ask_again(pr), "said": thread_digest(pr["threads"])}
    original = next((old for path in run_files(state_dir)
                     if pr_url(old := json.loads(path.read_text())) == pr['url']
                     and old.get('kind') not in ('fix', 'sync')), {})
    number_for_link = original.get('number') or (int(ref.group(1).split('-')[-1]) if ref else None)
    s['pr_link'] = original.get('pr_link') or (getattr(tracker, 'url', lambda number: '')(number_for_link)
                                                if number_for_link else '')
    if projection.applies(project):     # only the run this PR came from names its issue and where its work lands
        if original.get('number'):
            s['number'] = int(original['number'])
        s['final_target'] = original.get('target')
    s['pr_stacked'] = original.get('pr_stacked')
    if 'pr_stacked' not in original:
        if original.get('stacked_prs'):
            s['pr_stacked'] = ', '.join(f"#{p['number']}" for p in original['stacked_prs'])
        elif original.get('parent'):
            parent = load(state_dir, original["parent"], project)
            if pr['baseRefName'] == parent.get('branch'):
                s['pr_stacked'] = pr_url(parent)
    if open_items is not None:
        s['items'] = open_items
    s['brief_pr'] = pr
    write(state_dir, s)
    return recover_fix(project, state_dir, s, tracker=tracker)


def recover_fix(project, state_dir, s, tracker=None):
    """Finish creating an item-based run after an interrupted board write."""
    if s['tasks'] or s['phase'] != 'PREPARE':
        return s
    if not s.get('prepared'):
        if project.prepare:
            code, tail = shell(project.prepare, Path(s['worktree']))
            if code:
                s.update(phase='PREPARE_FAILED', error=tail)
                write(state_dir, s)
                raise KanbanError(f"{s['id']}: prepare failed:\n{tail}")
        s['prepared'] = True
        write(state_dir, s)
    created = json.loads(kanban('create', f"PR #{s['pr_number']}: review feedback", '--body',
                                fix_brief(project, s['brief_pr'], s), '--assignee', s['worker'],
                                '--workspace', f"dir:{s['worktree']}", '--completion-contract', 'local-only',
                                '--max-runtime', '2h', '--max-retries', str(project.workflow.limits.board.max_retries),
                                '--idempotency-key', f"harness:{s['id']}:fix:{run_head(s)}", '--json'))
    s['tasks'].append(created['id'])
    write(state_dir, s, phase='RUNNING', attempt={'role': 'worker', 'board_task': created['id']})
    move(project, tracker, s, 'fix', state_dir=state_dir)
    return s


REVIEW_DRAFT_DIR = "~/.hermes/state/pr-review"     # where a review run writes its draft (the role text names it)


def review_run_id(project, pr):
    return f"{project.key}-review{pr['number']}-{pr['sha']}"


def review_run_exists(project, state_dir, pr):
    """True when the head of `pr` (`{number, sha, ...}`) has its review run: one whose board task was created. A start that
    stopped before its board task (the file is still in PREPARE, with no task) is not a run: the next start finishes it."""
    path = runs_dir(state_dir) / f"{review_run_id(project, pr)}.json"
    return path.exists() and bool(json.loads(path.read_text()).get("tasks"))


def colleague_review_brief(project, pr, s, role_text):
    """The board task of a review run: the one PR at its full head, the role text as it stands in its source, and what
    the run does with the draft (it posts nothing: the harness posts after the owner's Yes)."""
    names = {audience: language.name_of(language.settings_of(project)[audience]) for audience, *_ in AUDIENCES}
    draft = f"{REVIEW_DRAFT_DIR}/{pr['number']}-{pr['sha']}-board"     # not the cron job's file name: the two never share a draft file
    register = (f"env -u PYTHONPATH harness review-draft --repo {project.repo} --pr {pr['number']} --sha {pr['sha']} "
                f"--review {draft}.json --run {s['id']} --author {pr['author']} --title {json.dumps(pr['title'])} "
                "--summary \"<verdict>, <k> blocker(s)\"")
    lines = [f"Review pull request #{pr['number']} \"{pr['title']}\" by {pr['author']} ({pr['url']}) for the owner, at its head "
             f"{pr['sha']} and no other PR. The repository is {project.repo}: read it with `git -C {project.repo} fetch origin` "
             "and `git show`, never check out anything there; the workspace of this task is empty.",
             "",
             "## Role", role_text.strip(), "",
             "## This run (it replaces what the role text says about the monitor, the PR list, the paths and the reply)",
             f"- The PR, its head and the repository are the ones above; review nothing else.",
             f"- Write the draft to {draft}.md (to read) and {draft}.json (the format of the role text).",
             f"- Register it with the full 40-character head SHA: `{register}`. It is refused when the head has moved.",
             "- Post nothing to GitHub: no review, no comment, no reaction. The harness posts the draft after the owner's Yes.",
             "- When the draft is registered, call kanban_complete with a one-line summary: the verdict and the number of blockers.",
             "",
             *language_lines(project)]
    return "\n".join(lines).replace("<owner language>", names["owner"])


def review_pr(project, pr, state_dir, *, profile, role_text):
    """A Kanban run that reviews one colleague's PR at one head (`pr`: `{number, sha, title, author, url}`) and ends in a
    draft the agent registers (`review-draft`); posting stays with the owner's approval."""
    run_id = review_run_id(project, pr)
    if review_run_exists(project, state_dir, pr):
        raise KanbanError(f"{run_id} already has a kanban run; see `singlepane kanban show {run_id}`")
    if (runs_dir(state_dir) / f"{run_id}.json").exists():     # an earlier start stopped before its board task: finish it
        s = load(state_dir, run_id, project)     # with the profile it chose; the idempotency key of the create is the same
    else:
        workspace = runs_dir(state_dir) / f"{run_id}.workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        s = {"id": run_id, "ref": f"PR-{pr['number']}", "title": f"PR #{pr['number']}: {pr['title']}", "phase": "PREPARE",
             "pr": pr_ref(pr.get("url"), pr["sha"], pr["number"]), "review_sha": pr["sha"], "worktree": str(workspace),
             **identity(project, "review", run_id=run_id, branch=None, pr_number=pr["number"]),
             "worker": profile, "reviewer": None, "tasks": [], "fixes": 0}
        write(state_dir, s)
    profile = s["worker"]
    created = json.loads(kanban("create", s["title"], "--body", colleague_review_brief(project, pr, s, role_text), "--assignee", profile,
                                "--workspace", f"dir:{s['worktree']}", "--completion-contract", "local-only", "--max-runtime", "2h",
                                "--max-retries", str(project.workflow.limits.board.max_retries),
                                "--idempotency-key", f"harness:{run_id}", "--json"))
    s["tasks"].append(created["id"])
    write(state_dir, s, phase="RUNNING", attempt={"role": "worker", "board_task": created["id"]})
    return s


REGENERATED_MARK = "singlepane-regenerated"


def regenerated_by_worker(worktree):
    """True when the sync worker marked the merge at HEAD as resolved by a regeneration command it ran: the mark
    (in the worktree's git dir) holds the merge commit's hash, so a later commit makes it stale."""
    mark = Path(git(worktree, "rev-parse", "--absolute-git-dir")) / REGENERATED_MARK
    return mark.exists() and mark.read_text().strip() == git(worktree, "rev-parse", "HEAD")


def sync_brief(project, pr, s, why, detail):
    verify = (project.verify or "").replace("{base}", f"origin/{pr['baseRefName']}")
    reason = (f"`git merge origin/{pr['baseRefName']}` conflicts in: {detail}." if why == "conflict" else
              f"`git merge origin/{pr['baseRefName']}` is clean, but the project check fails after it:\n\n```\n{detail}\n```")
    return "\n".join([
        f"Repository worktree: {s['worktree']} (the head of PR #{pr['number']} \"{pr['title']}\", branch "
        f"{pr['headRefName']}, base {pr['baseRefName']}). Follow AGENTS.md there and the guides its code guide table lists.",
        "", *roles(project, s), *language_lines(project), "## Bring the PR up to date with its base", "",
        f"The base moved on and the PR must take it in. {reason}",
        "",
        "## How to work",
        f"- Run `git merge origin/{pr['baseRefName']}` (an ordinary merge; never rebase, never rewrite commits: reviews "
        "are attached to them). Resolve each conflict so both sides keep their intent: read both changes, the base "
        "may rely on code the PR removes and the other way round.",
        *([tests_line(verify)] if verify else []),
        f"- Commit the merge (and any fix it needed, a Conventional Commit ending with `[{s['ref']}]`). Never push, "
        "never post on GitHub, never write to the tracker: the harness pushes once the check passes.",
        f"- If you resolved a conflict by running a project regeneration command, say so to the harness right after "
        f"committing the merge: `git rev-parse HEAD > \"$(git rev-parse --git-dir)/{REGENERATED_MARK}\"`. Without that "
        "line the merge is recorded as resolved by hand.",
        f"- When done, call kanban_request_review with reviewer \"{s['reviewer']}\"; the reviewer checks that the "
        "merge kept both sides and that nothing outside the conflict changed. Say in the handoff what you resolved.",
        *approval_lines(project),
        *item_gate.shape_lines(s),
    ])


def sync_pr(project, pr, state_dir, *, worker, reviewer, why, detail):
    """A Kanban run that merges a moved base into our PR's branch when the harness cannot do it alone (a conflict,
    or a check that fails after the merge); the harness pushes it once checked (`sync_ready`)."""
    run_id = f"{project.key}-sync{pr['number']}"
    old = load(state_dir, run_id, project) if (runs_dir(state_dir) / f"{run_id}.json").exists() else None
    if old and old["phase"] != "SYNCED" and old["tasks"]:      # one without a board task never started: redo it
        raise KanbanError(f"{run_id} already has a kanban run; see `singlepane kanban show {run_id}`")
    repo = Path(project.repo)
    git(repo, "fetch", "-q", "origin", pr["headRefName"], pr["baseRefName"])
    worktree = worktree_path(repo, run_id)
    discard_worktree(repo, worktree)
    git(repo, "worktree", "add", "-q", "-B", f"harness/{run_id}", str(worktree), f"origin/{pr['headRefName']}")
    if (repo / "AGENTS.md").is_file() and not (worktree / "AGENTS.md").exists():
        (worktree / "AGENTS.md").write_text((repo / "AGENTS.md").read_text())
    ref = re.search(r"\[([A-Za-z]+-\d+)\]", pr["title"])
    s = {"id": run_id, "kind": "sync", "pr_number": pr["number"], "pr": pr_ref(pr.get("url"), pr.get("headRefOid")),
         **identity(project, "sync", run_id=run_id, branch=pr["headRefName"], pr_number=pr["number"]), "title": pr["title"],
         "ref": ref.group(1).upper() if ref else f"PR-{pr['number']}", "phase": "PREPARE", "target": pr["baseRefName"],
         "base": f"origin/{pr['headRefName']}", "base_sha": git(repo, "rev-parse", "--short", f"origin/{pr['headRefName']}"),
         "branch": pr["headRefName"], "worktree": str(worktree), "worker": worker, "reviewer": reviewer, "tasks": [],
         "fixes": 0, "base_head": git(repo, "rev-parse", f"origin/{pr['baseRefName']}")}
    write(state_dir, s)
    if project.prepare:
        code, tail = shell(project.prepare, worktree)
        if code:
            s.update(phase="PREPARE_FAILED", error=tail)
            write(state_dir, s)
            raise KanbanError(f"{run_id}: prepare failed:\n{tail}")
    try:
        created = json.loads(kanban("create", f"PR #{pr['number']}: merge {pr['baseRefName']} in", "--body",
                                    sync_brief(project, pr, s, why, detail), "--assignee", worker,
                                    "--workspace", f"dir:{worktree}", "--completion-contract", "local-only",
                                    "--max-runtime", "2h", "--max-retries", str(project.workflow.limits.board.max_retries),
                                    "--idempotency-key", f"harness:{run_id}:{s['base_sha']}:{s['base_head']}", "--json"))
    except KanbanError as error:
        s.update(phase="START_FAILED", error=str(error))      # no worker holds it; the next pass redoes it
        write(state_dir, s)
        raise
    s["tasks"].append(created["id"])
    write(state_dir, s, phase="RUNNING", attempt={"role": "worker", "board_task": created["id"]})
    return s


def leave_gone_stack(state_dir, s, worktree):
    """A run stacked on PRs whose lowest branch is gone from the remote (that PR merged and its branch was deleted)
    moves to the target: the PR opens against it, with no stack. An unreadable remote changes nothing."""
    lowest = s["stacked_prs"][0]["branch"]
    listed = subprocess.run(["git", "-C", str(worktree), "ls-remote", "--heads", "origin", lowest],
                            capture_output=True, text=True)
    if listed.returncode or listed.stdout.strip():
        return
    git(worktree, "fetch", "-q", "origin", s["target"])
    base = f"origin/{s['target']}"
    write(state_dir, s, base=base, base_sha=git(worktree, "rev-parse", "--short", base), stacked_prs=[],
          stack_left={"branch": lowest, "prs": [p["number"] for p in s["stacked_prs"]]})


def take_in_remote_branch(project, s, worktree, base, state_dir=None):
    """Before a push: when `origin/<branch>` has commits the worktree lacks (the stack sync, a colleague), merge it with
    an ordinary merge commit, never a rebase or a force, and run the check on the result. Returns None when the
    worktree is ready to push, else the message for the worker (a conflict, a failed check). `base`: what `{base}` of
    the project check stands for. The merge is recorded on the run and, with `state_dir`, on every run of the branch
    (merge_condition.py): it merges the PR branch itself, never its base, so it keeps no approval."""
    fetched = subprocess.run(["git", "-C", str(worktree), "fetch", "-q", "origin", s["branch"]],
                             capture_output=True, text=True)
    if fetched.returncode:
        if git(worktree, "ls-remote", "--heads", "origin", s["branch"]):
            raise KanbanError(f"{s['id']}: fetch of {s['branch']} failed: {fetched.stderr.strip()[-300:]}")
        return None      # the branch is not on the remote yet: nothing to take in
    if not subprocess.run(["git", "-C", str(worktree), "merge-base", "--is-ancestor", f"origin/{s['branch']}", "HEAD"],
                          capture_output=True).returncode:
        return None
    pulled = git(worktree, "rev-parse", f"origin/{s['branch']}")
    merged = subprocess.run(["git", "-C", str(worktree), "merge", "-q", "--no-edit", f"origin/{s['branch']}"],
                            capture_output=True, text=True)
    resolved = False
    if merged.returncode:
        resolved, files = regenerate.resolve(worktree, getattr(project, "regenerate_on_conflict", ()))
        if not resolved:
            subprocess.run(["git", "-C", str(worktree), "merge", "--abort"], capture_output=True)
            return (f"The PR branch got new commits while you worked and they conflict with the merge "
                    f"({', '.join(files)}). Run `git merge origin/{s['branch']}`, resolve, commit, then request "
                    f"review again.")
    record = merge_condition.merge_record(worktree, s["branch"], pulled, bool(merged.returncode), bool(resolved), stamp())
    if record:
        s["base_merges"] = [*(m for m in s.get("base_merges") or [] if m.get("commit") != record["commit"]), record]
        if state_dir is not None:
            store_base_merge(state_dir, s["branch"], record, project)
    if project.verify:
        code, tail = shell(project.verify.replace("{base}", base), worktree)
        if code:
            return f"The check failed after taking in the new commits of the PR branch:\n\n```\n{tail[-800:]}\n```"
    return None


def pull_moved_branch(project, s, worktree, state_dir=None):
    """After a rejected push of a sync run: merge the PR branch's new remote commits into the worktree, run the
    check and push. Returns None when pushed, else the message for the worker (a conflict, a failed check)."""
    problem = take_in_remote_branch(project, s, worktree, f"origin/{s['target']}", state_dir)
    if problem is None:
        git(worktree, "push", "-q", "origin", f"HEAD:refs/heads/{s['branch']}")
    return problem


def sync_ready(project, state_dir, s, notify):
    """Board task done for a sync run: the base is in, the check passes, then a fast-forward push."""
    worktree = Path(s["worktree"])
    if git(worktree, "status", "--porcelain"):
        return verify_failed(project, state_dir, s, "The worktree has uncommitted changes after review: commit "
                             "them (or remove them), then request review again.", notify)
    if subprocess.run(["git", "-C", str(worktree), "merge-base", "--is-ancestor", f"origin/{s['target']}", "HEAD"],
                      capture_output=True).returncode:
        return verify_failed(project, state_dir, s, f"origin/{s['target']} is not merged into HEAD yet: run "
                             f"`git merge origin/{s['target']}`, resolve, commit, then request review again.", notify)
    head = git(worktree, "rev-parse", "HEAD")
    if project.verify:
        code, tail = verified_by(state_dir, s, project.verify.replace("{base}", f"origin/{s['target']}"), worktree)
        s.setdefault("verify", []).append({"sha": head, "exit": code, "tail": tail[-800:]})
        if code:
            return verify_failed(project, state_dir, s, f"The project check failed at {head[:9]}:\n\n```\n{tail}\n```",
                                 notify)
    # a regeneration command ran only if the worker marked this merge so; the touched paths say nothing
    record = merge_condition.merge_record(worktree, s["target"],
                                          s.get("base_head") or git(worktree, "rev-parse", f"origin/{s['target']}"),
                                          merge_condition.hand_made(worktree), regenerated_by_worker(worktree), stamp())
    if record:
        store_base_merge(state_dir, s["branch"], record, project)
    write(state_dir, s, step="push", expect="push.done",
          settle={"role": "worker", "pr_head": head})
    try:
        git(worktree, "push", "-q", "origin", f"HEAD:refs/heads/{s['branch']}")
    except subprocess.CalledProcessError:
        # the PR branch moved while the worker merged (its own worker pushed): take its new commits in, check
        # again, push once more; a conflict with them goes back to the sync worker
        moved = pull_moved_branch(project, s, worktree, state_dir)
        if moved is not None:
            return verify_failed(project, state_dir, s, moved, notify)
        head = git(worktree, "rev-parse", "HEAD")
    write(state_dir, s, phase="SYNCED", pushed=head, step="run_end", pr=with_head(s, head),
          settle={"role": "worker", "state": "done", "pr_head": head})
    notify(say("sync_done", number=s["pr_number"], title=s["title"], target=s["target"]))
    return s["phase"]


def _open_found(store, s):
    """What the worker is sent back with: the open items of the run's subjects (a fix run lists them all again)."""
    return {"open": item_gate.items_of(store, item_collection.subjects(s)), "unconfirmed": [], "waiting": [],
            "unreadable": []}


def fix_ready(project, state_dir, s, notify, tracker=None, post=None, gate=no_gate, shown=None):
    """Board task done for a fix run: verify, then publish at once; a thread left undecided waits for the
    orchestrator (`kanban blocked`), which records its verdict and runs `publish`."""
    worktree = Path(s["worktree"])
    if git(worktree, "status", "--porcelain"):
        return verify_failed(project, state_dir, s, "The worktree has uncommitted changes after review: commit "
                             "them (or remove them), then request review again.", notify)
    try:
        assessment = json.loads(Path(s["assessment"]).read_text())
    except (OSError, ValueError) as error:
        return verify_failed(project, state_dir, s, f"The assessment file {s['assessment']} is missing or not JSON "
                             f"({error}). Write it as the task says, then request review again.", notify)
    if 'items' in s:
        store = items.Store(state_dir)
        recollect(project, state_dir, s)
        problems = []
        try:
            current = store.read(f"pr:{s['pr_number']}")
            run_items = {'items': []}
            try:
                run_items = store.read(f"run:{s['id']}")
            except KeyError:
                pass
            if current.get('unreadable') or run_items.get('unreadable'):
                found = {**_open_found(store, s), "open": [], "unreadable": item_gate.blockers(
                    store, item_collection.subjects(s))["unreadable"]}
                return item_gate.refuse(project, state_dir, s, notify, found, shown=shown)
            indexed = {i['id']: i for i in current['items'] + run_items['items'] if i['status'] == 'open'}
            if not isinstance(assessment, list) or any(not isinstance(i, dict) for i in assessment):
                problems.append('the assessment must be a list of objects')
                assessment = []
            seen = [i.get('item') for i in assessment]
            problems += [f"{ident}: open item without an entry in the assessment" for ident in sorted(set(indexed) - set(seen))]
            problems += [f"entry for an unknown or closed item: {ident}" for ident in sorted(set(seen) - set(indexed), key=str)]
            problems += [f"{ident}: two entries" for ident in sorted({i for i in seen if seen.count(i) > 1}, key=str)]
            for entry in assessment:
                ident = entry.get('item')
                if ident not in indexed:
                    continue
                prior = next((i for i in s['items'] if i['id'] == ident), indexed[ident])
                if indexed[ident]['text_sha'] != prior['text_sha']:
                    problems.append(f"{ident}: the text changed since the brief; read it again")
                if entry.get('verdict') not in ('fixed', 'fixed_differently', 'disagree', 'owner', 'action'):
                    problems.append(f"{ident}: invalid verdict {entry.get('verdict')!r}")
                elif entry['verdict'] == 'action' and not (isinstance(entry.get('actions'), list) and entry['actions']):
                    problems.append(f"{ident}: action without actions")
                elif entry['verdict'] == 'disagree' and not (entry.get('why') or '').strip():
                    problems.append(f"{ident}: disagree without a reason")
            if not problems:
                s['items'] = list(indexed.values())
        except (KeyError, TypeError, ValueError) as error:
            problems.append(f'invalid item assessment: {error}')
        if problems:
            return item_gate.refuse(project, state_dir, s, notify, _open_found(store, s), problems, shown)
        confirmations = {e['id']: e.get('confirmed') is True for e in item_gate.last_by_id(item_gate.entries_of(shown)[1]).values()}
        missing = [e['item'] for e in assessment if e['verdict'] != 'owner' and not confirmations.get(e['item'])]
        if missing:
            return item_gate.refuse(project, state_dir, s, notify, _open_found(store, s),
                                    [f"{ident}: the reviewer did not confirm it" for ident in missing], shown)
        for entry in assessment:
            if entry['verdict'] == 'action':
                source = next(i for i in s['items'] if i['id'] == entry['item'])
                action_run.register(store, source['subject'], entry['item'], entry['actions'], confirmed=True)
            elif (project.actions['pr_reply'] == 'ask' and entry.get('reply') and entry['verdict'] != 'owner'):
                source = next(i for i in s['items'] if i['id'] == entry['item'])
                if source['source'] != 'decision':     # the project asks before replying: the reply is an action
                    action_run.register(store, source['subject'], entry['item'],
                                        [{'name': 'pr_reply', 'params': {'item': entry['item'], 'text': entry['reply']}}],
                                        confirmed=True, attached=True)
    head = git(worktree, "rev-parse", "HEAD")
    if project.verify and git(worktree, "rev-list", "--count", f"{s['base']}..HEAD") != "0":
        code, tail = verified_by(state_dir, s, project.verify.replace("{base}", s["base_sha"]), worktree)
        s.setdefault("verify", []).append({"sha": head, "exit": code, "tail": tail[-800:]})
        if code:
            return verify_failed(project, state_dir, s, f"The project check failed at {head[:9]}:\n\n```\n{tail}\n```",
                                 notify)
    asking = misplaced_owner_threads(assessment)
    if asking:
        return verify_failed(project, state_dir, s, "A thread is marked as a disagreement or a fix but its text asks "
                             f"for the owner's decision (threads: {', '.join(asking)}). The owner is not asked "
                             "technical questions. Decide it yourself from the card, the code and the project rules and "
                             "write the decision as the answer; or, only when it really is product meaning, money, a key "
                             'or infrastructure, set its "verdict" to "owner" (the orchestrator then settles it). '
                             "Rewrite the assessment file and the owner question file, commit, and request review again.",
                             notify)
    text = run_pr_text(s, shown)
    problem = pr_text_problem(text, language.settings_of(project)['colleagues'])
    if problem:
        return verify_failed(project, state_dir, s, problem, notify)
    s['pr_text'] = text
    s.update(phase="WAITING_DECISION", ready=head)
    if 'items' in s:
        s['verified_assessment'] = assessment
        if project.items['refusal_accepted_by'] == 'owner':
            item_gate.ask_refusals(items.Store(state_dir), s, [e['item'] for e in assessment if e['verdict'] == 'disagree'])
    write(state_dir, s, step="push", expect="pr.review_activity",
          settle={"role": "worker", "state": "done", "pr_head": head})
    if any(item.get("verdict") == "owner" for item in assessment):
        if 'items' in s:
            from uuid import uuid4
            store = items.Store(state_dir)
            for entry in assessment:
                if entry.get('verdict') != 'owner':
                    continue
                source = next(i for i in s['items'] if i['id'] == entry['item'])
                with store.locked(source['subject']):
                    data = store.read(source['subject'])
                    target = next(i for i in data['items'] if i['id'] == entry['item'])
                    target['waiting'].append({'qid': uuid4().hex, 'kind': 'owner_question', 'action_index': None,
                                              'question': entry.get('why') or '', 'asked_at': items.now(), 'answer': None})
                    store.write(source['subject'], data)
        return s["phase"]
    return publish(project, state_dir, s["id"], notify, post=post or gh, tracker=tracker, gate=gate)


def publish(project, state_dir, run_id, notify, post=gh, tracker=None, gate=no_gate):
    """A verified fix run with every thread decided: push the fixes, post the replies, request the reviewers
    again, and tell the owner in one line what went out. Set to ask, it waits for his Yes (`awaiting`), and the
    sweep comes back to it."""
    s = load(state_dir, run_id, project)
    owner = language.settings_of(project)["owner"]
    notify = language.localized(notify, owner)
    if s.get("kind") != "fix" or s["phase"] != "WAITING_DECISION":
        raise KanbanError(f"{run_id} is not a verified fix run (phase {s['phase']})")
    assessment = json.loads(Path(s["assessment"]).read_text())
    if 'items' in s:
        reviewed = s.get('verified_assessment')
        if (not isinstance(assessment, list) or not isinstance(reviewed, list)
                or any(not isinstance(entry, dict) for entry in assessment + reviewed)):
            raise KanbanError(f"{run_id}: invalid item assessment")
        try:
            current = {entry['item']: entry for entry in assessment}
            original = {entry['item']: entry for entry in reviewed}
            if (len(current) != len(assessment) or len(original) != len(reviewed)
                    or current.keys() != original.keys()):
                raise ValueError('item set changed')
            for ident, before in original.items():
                after = current[ident]
                if before.get('verdict') != 'owner':
                    if after != before:
                        raise ValueError(f'reviewed item changed: {ident}')
                elif after != before:
                    if (after.get('verdict') not in ('fixed', 'fixed_differently', 'disagree')
                            or not isinstance(after.get('why'), str) or not after['why'].strip()):
                        raise ValueError(f'invalid owner decision: {ident}')
        except (KeyError, TypeError, ValueError) as error:
            raise KanbanError(f"{run_id}: invalid assessment after review ({error})") from error
    if any(item.get("verdict") == "owner" for item in assessment):
        raise KanbanError(f"{run_id}: a thread is undecided; record its verdict in {s['assessment']} first")
    def items_stop(allowed=True):
        """The gate of §5: nothing goes out past an item the run has not closed. A reply the project asks about is
        published only once the publish is allowed (`allowed`) and the owner said yes."""
        if 'items' not in s:
            return None
        recollect(project, state_dir, s)
        refused = [e['item'] for e in assessment if e.get('verdict') == 'disagree'] \
            if project.items['refusal_accepted_by'] == 'owner' else []
        acting = [e['item'] for e in assessment if e.get('verdict') == 'action']
        action_run.step(project, items.Store(state_dir), item_collection.subjects(s), hold_attached=not allowed)
        replying = item_gate.replying_items(assessment) if project.actions['pr_reply'] == 'ask' else []
        return item_gate.refuse(project, state_dir, s, notify,
                                item_gate.fix_blockers(items.Store(state_dir), s, refused, acting, replying,
                                                       unperformed=allowed))

    stopped = items_stop(allowed=False)
    if stopped:
        return stopped
    fixed = sum(1 for item in assessment if item.get("verdict") in ("fixed", "fixed_differently"))
    declined = sum(1 for item in assessment if item.get("verdict") == "disagree")
    verdict = gate(project.name, "publish_fixes", f"{s['id']}@{s.get('ready', '')[:9]}",
                   title=publish_title(s, owner),
                   question=publish_question(s, assessment, owner),
                   link=s.get("url"))
    if verdict != "go":
        s.update(awaiting="publish_fixes" if verdict == "wait" else None,
                 **({"phase": "DECLINED"} if verdict == "stop" else {}))
        write(state_dir, s)
        return s["phase"]
    stopped = items_stop()
    if stopped:
        return stopped
    problem = pr_text_problem(s.get('pr_text'), language.settings_of(project)['colleagues'])
    if problem:
        return verify_failed(project, state_dir, s, problem, notify)
    s.pop("awaiting", None)
    worktree = Path(s["worktree"])
    problem = take_in_remote_branch(project, s, worktree, s["base_sha"], state_dir)
    if problem:
        return verify_failed(project, state_dir, s, problem, notify)
    git(worktree, "push", "-q", "origin", f"HEAD:refs/heads/{s['branch']}")
    posted = 0
    for item in assessment:
        source = next((i for i in s.get('items', []) if i['id'] == item.get('item')), None)
        if source and source['source'] == 'decision':
            continue
        if project.actions['pr_reply'] != 'auto':
            continue        # off: no replies (docs/items.md §7); ask: the reply is an action performed after the owner's yes
        if source and item.get('reply') and source['source'] != 'thread_comment':
            post("api", f"repos/{s['slug']}/issues/{s['pr_number']}/comments", "-f",
                 f"body={marked(source['ref'] + chr(10) + chr(10) + item['reply'])}", cwd=worktree)
            posted += 1
        elif source and item.get('reply'):
            post("api", "graphql", "-f", "query=mutation($t: ID!, $b: String!) { addPullRequestReviewThreadReply("
                 "input: {pullRequestReviewThreadId: $t, body: $b}) { comment { id } } }",
                 "-F", f"t={source['thread']}", "-f", f"b={marked(item['reply'])}", cwd=worktree)
            posted += 1
        elif item.get("reply") and str(item["thread"]).startswith(CONVERSATION):
            post("api", f"repos/{s['slug']}/issues/{s['pr_number']}/comments", "-f", f"body={marked(item['reply'])}", cwd=worktree)
            posted += 1
        elif item.get("reply"):
            post("api", "graphql", "-f", "query=mutation($t: ID!, $b: String!) { addPullRequestReviewThreadReply("
                 "input: {pullRequestReviewThreadId: $t, body: $b}) { comment { id } } }",
                 "-F", f"t={item['thread']}", "-f", f"b={marked(item['reply'])}", cwd=worktree)
            posted += 1
    verify = project.verify.replace("{base}", s["base_sha"]) if project.verify else None
    body = pr_body(s['ref'], s.get('pr_link'), s['pr_text'], verify, s.get('pr_stacked'),
                   number=s.get('number') if projection.applies(project) else None,
                   github=projection.applies(project), repo=project.repo)
    post("api", "-X", "PATCH", f"repos/{s['slug']}/pulls/{s['pr_number']}",
         "-f", f"body={body}", cwd=worktree)
    for login in s["reviewers"]:
        post("api", "-X", "POST", f"repos/{s['slug']}/pulls/{s['pr_number']}/requested_reviewers",
             "-f", f"reviewers[]={login}", cwd=worktree)
    if 'items' in s:
        from .items import Store
        store = Store(state_dir)
        for entry in assessment:
            source = next(i for i in s['items'] if i['id'] == entry['item'])
            subject = source['subject']
            with store.locked(subject):
                data = store.read(subject)
                target = next(i for i in data['items'] if i['id'] == entry['item'])
                if entry['verdict'] == 'action' or target['status'] != 'open' or target['text_sha'] != source['text_sha']:
                    continue
                is_fixed = entry['verdict'] in ('fixed', 'fixed_differently')
                detail = (entry.get('evidence') or s['ready']) if is_fixed else entry['why']
                target.update(status='done' if is_fixed else 'not_doing', by=s['worker'],
                              evidence=detail if is_fixed else None, reason=None if is_fixed else detail,
                              closed_at=items.now(), confirmed=True)
                target['history'].append({'at': items.now(), 'from': 'open', 'to': target['status'],
                                          'by': s['worker'], 'note': detail})
                store.write(subject, data)
    s.update(phase="PUBLISHED", pushed=git(worktree, "rev-parse", "HEAD"), replies=posted)
    move(project, tracker, s, "published", state_dir=state_dir, gate=gate, head=s["pushed"])
    write(state_dir, s, pr=with_head(s, s["pushed"]), step="pr_open", expect="pr.merged",
          settle={"role": "worker", "state": "done", "pr_head": s["pushed"]})
    again = say("pr_asked_again", reviewers=", ".join(s["reviewers"])) if s["reviewers"] else say("pr_replies")
    notify(say("pr_published", number=s["pr_number"], title=s["title"], fixed=fixed, declined=declined, again=again))
    return s["phase"]


PHASES = {"STATUS_PENDING": "RUN", "RUNNING": "RUN", "VERIFY_FIX": "RUN", "ITEMS_OPEN": "RUN", "PREPARE": "RUN", "WAITING_DECISION": "RUN",
          "WAITING_OWNER": "WAITING_OWNER", "NO_CHANGES": "WAITING_OWNER", "PREPARE_FAILED": "STOPPED",
          "PR_OPEN": "DONE", "PUBLISHED": "DONE", "REVIEWED": "DONE", "MERGED": "MERGED", "PAUSED": "PAUSED", "IN_BATCH": "DONE"}
OUTCOMES = {"review_requested": "handed to review", "changes_requested": "changes requested", "completed": "approved",
            "blocked": "asked the owner", None: "working"}


def view(s, board, steps=()):
    """One run as the desktop card shows it (the shape of `singlepane epics --json`): phase, who works now and
    since when, one line per board run (worker and reviewer rounds), and the owner's question with buttons.
    `steps` are the board tasks the board split this one into: their runs are the work that happens now, and a
    block there is the orchestrator's to settle, not a question to the owner."""
    import time
    everything = [*board, *steps]
    runs = sorted((r for shown in everything for r in shown.get("runs", [])), key=lambda r: int(r.get("started_at") or 0))
    task = board[-1]["task"] if board else {}
    phase = PHASES.get(s["phase"], s["phase"])
    blocked_step = next((shown for shown in steps if shown["task"].get("status") == "blocked"), None)
    if task.get("status") == "blocked" and s["phase"] != "PAUSED" and not steps:
        phase = "WAITING_OWNER"
    out = {"id": s["id"], "kind": "kanban", "phase": phase, "title": s["title"], "pr": pr_url(s),
           "board": s["tasks"][-1] if s["tasks"] else None, "step": None, "step_since": None, "question": None,
           "question_from": None, "options": [], "recommendation": None, "last": None, "current": None,
           "tasks": [{"id": f"{i + 1}", "title": f"{r.get('profile')}: {OUTCOMES.get(r.get('outcome'), r.get('outcome'))}",
                      "status": "working" if r.get("outcome") is None and not r.get("ended_at") else
                      "accepted" if r.get("outcome") == "completed" else "submitted"} for i, r in enumerate(runs)]}
    live = runs[-1] if runs and not runs[-1].get("ended_at") else None
    if s["phase"] == "WAITING_DECISION":
        out["step"] = "the orchestrator decides the threads left open, then the fixes go out"
    elif blocked_step and phase == "RUN":
        reason = next((e["payload"].get("reason") for e in reversed(blocked_step.get("events", []))
                       if e.get("kind") == "blocked" and e.get("payload")), None) or "see the board"
        out["step"] = f"blocked, the orchestrator is settling it: {reason[:140]}"
    elif live and phase == "RUN":
        live_task = next((shown["task"]["id"] for shown in everything
                          if live in shown.get("runs", []) and shown["task"].get("id")), out["board"])
        out["step"] = f"{live.get('profile')} on board task {live_task}"
        out["step_since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(live["started_at"])))
        out["current"] = str(len(runs))
    elif phase == "RUN" and s["phase"] in ("RUNNING", "VERIFY_FIX", "ITEMS_OPEN") and task.get("status") == "done":
        out["step"] = "project check and delivery"
    done = [r for r in runs if r.get("summary")]
    if done:
        out["last"] = done[-1]["summary"].splitlines()[0][:240]
    if phase == "WAITING_OWNER" and not steps:
        reason = next((e.get("payload", {}).get("reason") for shown in reversed(board)
                       for e in reversed(shown.get("events", [])) if e.get("kind") == "blocked"), None)
        out.update(question=reason or s.get("error") or "see the board task", question_from="board")
    return out


def board_task(task_id):
    return json.loads(kanban("show", task_id, "--json"))


ACTIVE = ("PREPARE", "RUNNING", "VERIFY_FIX", "ITEMS_OPEN", "STATUS_PENDING")
FREED = ("blocked", "triage")           # a board task in these waits for an answer: no worker holds it
ENDED = (*FREED, "done", "archived")


def held_profiles(run_files, board=None):
    """The profile of every task that holds an account now, once per task: the writer and the reviewer of each active
    run whose last board task is unfinished (not blocked, in triage, done or archived), and the QA task of a run (in
    any phase) that has no verdict and has not ended. What caps a pool's `concurrency`; a task the board does not
    know is taken as running."""
    board = board or board_tasks
    runs = [json.loads(Path(path).read_text()) for path in run_files]
    work = [r for r in runs if r.get("phase") in ACTIVE]
    qa = [r for r in runs if (r.get("qa") or {}).get("task") and r["qa"].get("profile") and not r["qa"].get("verdict")]
    ids = [r["tasks"][-1] for r in work if r.get("tasks")] + [r["qa"]["task"] for r in qa]
    status = {shown["task"]["id"]: shown["task"].get("status") for shown in (board(ids) if ids else [])}
    held = []
    for r in work:
        if not (r.get("tasks") and status.get(r["tasks"][-1]) in ENDED):
            held += {r.get("worker"), r.get("reviewer")} - {None}
    held += [r["qa"]["profile"] for r in qa if status.get(r["qa"]["task"]) not in ENDED]
    return held


def board_tasks(task_ids):
    """`board_task` of every id, at once (each is a `hermes kanban show` process of about a second); a task the board
    does not know is skipped. In the order of `task_ids`."""
    from concurrent.futures import ThreadPoolExecutor

    def one(task_id):
        try:
            return board_task(task_id)
        except KanbanError:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        return [shown for shown in pool.map(one, list(task_ids)) if shown]


def handoff(shown, profile):
    """The newest worker review handoff's PR text, never the owner summary. `shown`: one board task or a list of them
    (the tasks of a run); the newest run is by start time, then by position."""
    tasks = [shown] if isinstance(shown, dict) else list(shown)
    runs = [run for task in tasks for run in task.get("runs", [])]
    runs.sort(key=lambda run: int(run.get("started_at") or 0))
    for run in reversed(runs):
        text = (run.get("metadata") or {}).get("pr_text") if run.get("profile") == profile \
            and run.get("outcome") == "review_requested" else None
        if text:
            return text
    return None


def run_pr_text(s, shown):
    """The PR text written anywhere in the run: the newest worker handoff over the last board task and the earlier
    tasks of the run (a service task such as the open items one comes last and has none)."""
    shown = shown or {}
    shown_id = (shown.get("task") or {}).get("id")
    earlier = board_tasks([task_id for task_id in s.get("tasks", []) if task_id != shown_id])
    tasks = [*earlier, shown] if shown else earlier
    return handoff(tasks, s["worker"])


SCRIPT_LANGUAGES = {
    **dict.fromkeys('ru uk be bg sr mk kk'.split(), 'CYRILLIC'),
    **dict.fromkeys('el'.split(), 'GREEK'),
    **dict.fromkeys('he'.split(), 'HEBREW'),
    **dict.fromkeys('ar fa'.split(), 'ARABIC'),
    **dict.fromkeys('zh ja ko'.split(), 'CJK'),
    **dict.fromkeys('en de fr es it pt pl nl cs sv da no fi is ro hu sk hr sl et lv lt tr id vi'.split(), 'LATIN'),
}


def pr_text_problem(text, code):
    if not isinstance(text, str) or not text.strip():
        return "The review handoff is missing metadata.pr_text."
    expected = SCRIPT_LANGUAGES.get(code.lower().replace('_', '-').split('-')[0])
    if not expected:
        return None
    import unicodedata
    counts = {script: 0 for script in set(SCRIPT_LANGUAGES.values())}
    for char in text:
        if char.isalpha():
            name = unicodedata.name(char, '')
            for script in counts:
                if script in name or (script == 'CJK' and any(part in name for part in ('HIRAGANA', 'KATAKANA', 'HANGUL', 'IDEOGRAPH'))):
                    counts[script] += 1
                    break
    if any(count > counts[expected] for script, count in counts.items() if script != expected):
        return f"metadata.pr_text is dominated by a script that does not match colleagues language {code}."
    return None


def agent_blocks(state_dir, project, board=None, crashes_too=False):
    """Runs whose board task is blocked and waits for an answer: what the agent asked, or (`crashes_too`) why a
    crashed run was not restarted again. The orchestrator answers these; the owner gets only what it escalates."""
    board = board or board_task
    out = []
    for path in run_files(state_dir):
        s = json.loads(path.read_text())
        if s.get("phase") not in ("RUNNING", "VERIFY_FIX", "ITEMS_OPEN") or not s.get("tasks"):
            continue
        shown = board(s["tasks"][-1])
        if shown["task"]["status"] != "blocked":
            continue
        last = next((e for e in reversed(shown.get("events", [])) if e.get("kind") in ("blocked", "gave_up")), {})
        payload = last.get("payload") or {}
        if last.get("kind") == "gave_up" and not (crashes_too or s.get("crash_unblocks", 0) >= project.workflow.limits.board.max_crash_unblocks):
            continue
        out.append({"run": s["id"], "task": s["tasks"][-1], "ref": s["ref"], "title": s["title"], "worker": s["worker"],
                    "reviewer": s["reviewer"], "worktree": s["worktree"],
                    "reason": payload.get("reason") or payload.get("error") or "see the board"})
    return out


def ready_waiters(state_dir, board=None):
    """Runs whose board task is blocked and is linked to parent tasks (the orchestrator links a card that waits for
    another), when every parent's run now has an open or merged PR: the wait is over, the card can restart stacked
    on those PRs (`singlepane kanban start --on-pr`). Nothing restarts it by itself, so the tick tells the owner."""
    board = board or board_task
    runs = [json.loads(path.read_text()) for path in run_files(state_dir)]
    by_task = {t: r for r in runs for t in r.get("tasks", [])}
    out = []
    for s in runs:
        if s.get("phase") not in ("RUNNING", "VERIFY_FIX", "ITEMS_OPEN") or not s.get("tasks"):
            continue
        shown = board(s["tasks"][-1])
        parents = shown.get("parents") or []
        if shown["task"]["status"] != "blocked" or not parents:
            continue
        waited = [by_task.get(parent) for parent in parents]
        if all(w and w.get("phase") in ("PR_OPEN", "PUBLISHED", "MERGED") and pr_url(w) for w in waited):
            out.append({"run": s["id"], "ref": s["ref"], "waits_on": [w["ref"] for w in waited],
                        "prs": [int(pr_url(w).rstrip("/").rsplit("/", 1)[-1]) for w in waited]})
    return out


ASKS_OWNER = re.compile(r"владельц|\bthe owner\b|\bowner's\b|\bowner decision\b", re.IGNORECASE)


def misplaced_owner_threads(assessment):
    """Threads whose verdict is not `owner` but whose own text (`why`, `did_owner`) asks for the owner's decision: the
    writer put a question to the owner into a disagreement, so no orchestrator would ever see it."""
    return [i.get("thread", i.get("item")) for i in assessment if i.get("verdict") != "owner"
            and asks_owner(i)]


def owner_thread_ids(s):
    """The threads of a fix run's assessment that the writer left to the owner."""
    try:
        return [i.get("thread", i.get("item")) for i in json.loads(Path(s["assessment"]).read_text()) if i.get("verdict") == "owner"]
    except (OSError, ValueError, KeyError):
        return []


def owner_threads(state_dir):
    """Fix runs whose assessment has threads the writer left to the owner: the orchestrator decides them (a code
    change goes back to a writer, a question is answered), records the verdict in the assessment and runs
    `publish` when none is left."""
    out = []
    for path in run_files(state_dir):
        s = json.loads(path.read_text())
        if s.get("kind") != "fix" or s.get("phase") != "WAITING_DECISION":
            continue
        asked = [{"thread": i.get("thread", i.get("item")), "why": i.get("why", "")}
                 for i in json.loads(Path(s["assessment"]).read_text()) if i.get("verdict") == "owner"]
        if asked:
            out.append({"run": s["id"], "pr": s["pr_number"], "assessment": s["assessment"], "threads": asked})
    return out


def board_blocks(state_dir, listed=None, board=None):
    """Blocked board tasks that no run of this project accounts for: the ones the board made itself (it splits a
    big task into steps). The owner's paused runs are left alone."""
    listed = listed or (lambda: json.loads(kanban("list", "--status", "blocked", "--json")))
    board = board or board_task
    known = set()
    for path in run_files(state_dir):
        s = json.loads(path.read_text())
        known.update(s.get("tasks", []))
    out = []
    for task in listed():
        if task["id"] in known:
            continue
        shown = board(task["id"])
        reason = next((e["payload"].get("reason") for e in reversed(shown.get("events", []))
                       if e.get("kind") == "blocked" and e.get("payload")), None)
        out.append({"task": task["id"], "title": task["title"], "worker": task.get("assignee"),
                    "worktree": (shown.get("task") or {}).get("workspace_path"), "reason": reason or "see the board"})
    return out


def git_is_ancestor(repo, old, new):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", f"origin/{old}", f"origin/{new}"],
                          capture_output=True).returncode == 0


def latest_of(project):
    """The branch a PR on the release goes to now: the newest `release-*` on origin (git_tools.resolve_target)."""
    return resolve_target(project.repo, project.target)[0]


def deliver(project, state_dir, run_id, tracker, notify, open_pr=gh_open_pr, post=None, gate=no_gate, latest=None,
            is_ancestor=git_is_ancestor, qa=None, wake_stopped=None, pick=None, place=None):
    """`check(project, state_dir, run) -> step` makes the step `qa` of a run (qa_role.py); None: the board's own."""
    s = load(state_dir, run_id, project)
    from . import local_delivery
    notify = language.run_notifier(notify, project, s, wake_stopped)
    local = project.delivery == "local"
    if s["phase"] not in ("RUNNING", "VERIFY_FIX", item_gate.ITEMS_OPEN) + (("STATUS_PENDING",) if local else ()):
        return s["phase"]
    batch = s.get("batch") if local else None
    # the head of a group is delivered like any run; a member only joins the group branch
    member = batch if batch and not batch["checker"] else None
    if local and s["phase"] == "STATUS_PENDING":       # merged already: only the status is left (local_delivery.py)
        return local_delivery.settle(project, state_dir, s, tracker, notify, qa)
    shown = board_task(s["tasks"][-1])
    follow_board(state_dir, s, shown)
    status = shown["task"]["status"]
    if status == "blocked":
        last = next((e for e in reversed(shown.get("events", [])) if e.get("kind") in ("blocked", "gave_up")), {})
        payload = last.get("payload") or {}
        if last.get("kind") == "gave_up" and payload.get("trigger_outcome") == "crashed" \
                and s.get("crash_unblocks", 0) < project.workflow.limits.board.max_crash_unblocks:
            # the session died (a gateway restart, a crash), the agent asked nothing: run it again
            write(state_dir, s, crash_unblocks=s.get("crash_unblocks", 0) + 1)
            kanban("unblock", s["tasks"][-1])
            return s["phase"]
        return s["phase"]     # an agent's own block is for triage (`kanban blocked`), not for the owner
    if status == "archived":      # taken off the board by hand: nothing will finish it, the owner decides
        write(state_dir, s, phase="WAITING_OWNER", error=f"board task {s['tasks'][-1]} archived while {s['phase']}",
              settle={"role": "worker", "state": "failed", "outcome": "archived"})
        return s["phase"]
    if status != "done":
        return s["phase"]
    if follow_route(project, state_dir, s, shown, pick, notify, tracker=tracker, gate=gate, place=place):
        return s["phase"]
    if s.get("kind") == "review":
        if not colleague_reviews.live_draft(colleague_reviews.DRAFTS, project.repo, s["pr_number"], s["review_sha"], run=s["id"]):
            write(state_dir, s, phase="WAITING_OWNER", error=f"board task {s['tasks'][-1]} done but no draft of PR "
                  f"#{s['pr_number']} at {s['review_sha']} that reached the owner is registered by this run",
                  settle={"role": "worker", "state": "failed", "outcome": "no_draft"})
            return s["phase"]
        write(state_dir, s, phase="REVIEWED", step="run_end", settle={"role": "worker", "state": "done"})     # the owner's approval takes the draft from here
        return s["phase"]
    move_out_of_git(state_dir, s)
    if s.get("kind") == "fix":
        return fix_ready(project, state_dir, s, notify, tracker=tracker, post=post, gate=gate, shown=shown)
    stopped = item_gate.enforce(project, state_dir, s, notify, shown=shown)
    if stopped:
        return stopped
    if s.get("kind") == "sync":
        return sync_ready(project, state_dir, s, notify)
    worktree = Path(s["worktree"])
    if git(worktree, "status", "--porcelain"):
        return verify_failed(project, state_dir, s, "The worktree has uncommitted changes after review: commit "
                             "them (or remove them), then request review again.", notify)
    head = git(worktree, "rev-parse", "HEAD")
    if s.get("retirement_base") and s.get("retirement_reviewed_head") != head:
        from . import checkpoint
        if not checkpoint.retirement_review(shown, s["reviewer"], s["retirement_base"], head):
            return verify_failed(project, state_dir, s,
                                 "The retirement review must attest that the replacement is unchanged, for the full "
                                 f"base `{s['retirement_base']}` and head `{head}`. Request that review again.", notify)
        s["retirement_reviewed_head"] = head
        write(state_dir, s)
    if s.get("stacked_prs") and not local:
        leave_gone_stack(state_dir, s, worktree)
    if member and local_delivery.member_merged(project, s, head):
        return local_delivery.deliver_member(project, state_dir, s, tracker, notify, head, qa=qa)
    if local and not member and local_delivery.merged_in(project.repo, s["target"], head):
        # a pass that died between the merge and the record: Git says it is merged, only the status is left
        return local_delivery.integrate(project, state_dir, s, tracker, notify, head, gate=gate, qa=qa, pick=pick)
    if not (batch and batch["checker"]) and git(worktree, "rev-list", "--count", f"{s['base']}..HEAD") == "0":
        write(state_dir, s, phase="NO_CHANGES", step="run_end", settle={"role": "worker", "state": "done", "pr_head": head})
        notify(say("no_commit", ref=s["ref"], title=s["title"], board=s["tasks"][-1]))
        return s["phase"]
    if local:
        stopped = local_delivery.precheck(project, state_dir, s, tracker, notify, head)
        if stopped:
            return stopped
    if member:      # a member has no check of its own, the last card runs the project check on the group head
        return local_delivery.deliver_member(project, state_dir, s, tracker, notify, head, qa=qa)
    if project.verify and s.get("verified") != head:
        write(state_dir, s, step="verify", expect="check.finished",
              settle={"role": "worker", "pr_head": head})
        code, tail = shell(project.verify.replace("{base}", s["base_sha"]), worktree)
        s.setdefault("verify", []).append({"sha": head, "exit": code, "tail": tail[-800:]})
        if code:
            return verify_failed(project, state_dir, s, f"The project check failed at {head[:9]}:\n\n```\n{tail}\n```",
                                 notify)
    # a pass that waits for the owner's Yes below does not run the check again
    name, expect = (("merging", "merge.done") if local
                    else ("open_pr", "pr.opened"))
    entering = (s.get("step") or {}).get("name") != name       # a waiting pass keeps its `since`
    write(state_dir, s, step=name if entering else None, expect=expect, verified=head,
          settle={"role": "worker", "state": "done", "pr_head": head})
    if local:                  # the merge into the local target, not a push and a pull request
        return local_delivery.integrate(project, state_dir, s, tracker, notify, head, gate=gate, qa=qa, pick=pick)
    text = run_pr_text(s, shown)
    problem = pr_text_problem(text, language.settings_of(project)["colleagues"])
    if problem:
        return verify_failed(project, state_dir, s, problem, notify)
    verdict = gate(project.name, "open_pr", f"{s['id']}@{head[:9]}", title=f"Open the PR of {s['ref']}?",
                   question=f"«{s['title']}»: review and the project check passed at {head[:9]}. Yes pushes the branch "
                            "and opens the PR with its reviewers.",
                   link=getattr(tracker, "url", lambda number: None)(s["number"]))
    if verdict == "wait":
        return s["phase"]
    if verdict == "stop":
        write(state_dir, s, phase="DECLINED", step="run_end")
        notify(say("declined", ref=s["ref"], title=s["title"], branch=s["branch"]))
        return s["phase"]
    problem = take_in_remote_branch(project, s, worktree, s["base_sha"], state_dir)
    if problem:
        return verify_failed(project, state_dir, s, problem, notify)
    head = git(worktree, "rev-parse", "HEAD")
    git(worktree, "push", "-q", "-u", "origin", f"HEAD:refs/heads/{s['branch']}")
    # a PR on the release goes to the newest release branch, never to an older one the card was cut from; an
    # older one the newest does not contain needs a person (its changes would be lost or doubled)
    base = latest_base = latest or latest_of(project)
    if not s.get("stacked_prs") and not s.get("parent") and base != s["target"] \
            and not is_ancestor(project.repo, s["target"], base):
        s.update(phase="WAITING_OWNER", error=f"{s['target']} is not in {base}")
        write(state_dir, s)
        notify(say("old_base", ref=s["ref"], title=s["title"], target=s["target"], base=base))
        return s["phase"]
    if s.get("stacked_prs"):
        base = s["stacked_prs"][0]["branch"]
    if s.get("parent"):
        parent = load(state_dir, s["parent"], project)
        if parent.get("phase") == "PR_OPEN":
            base = parent["branch"]
    # the card's own first commit (its subject ends with the ref); merged stacked PRs bring commits of their own
    subjects = git(worktree, "log", "--reverse", "--no-merges", "--format=%s", f"{s['base']}..HEAD").splitlines()
    subject = next((line for line in subjects if line.rstrip().endswith(f"[{s['ref']}]")), subjects[-1])
    title = pr_title(subject, s["ref"])
    link = getattr(tracker, "url", lambda number: "")(s["number"])
    stacked = (", ".join(f"#{p['number']}" for p in s["stacked_prs"]) if s.get("stacked_prs")
               else pr_url(load(state_dir, s["parent"], project)) if s.get("parent") and base != latest_base else None)
    verify = project.verify.replace("{base}", s["base_sha"]) if project.verify else None
    try:
        body = pr_body(s["ref"], link, text, verify, stacked,
                       number=s["number"] if projection.applies(project) else None,
                   github=projection.applies(project), limitations=s.get("limitations") or (), repo=project.repo)
    except KanbanError as error:
        return verify_failed(project, state_dir, s, str(error), notify)
    changed = git(worktree, "diff", "--name-only", f"{s['base']}...HEAD").splitlines()
    areas = pr_rules.touched(changed, project.areas)
    url = open_pr(repo=worktree, base=base, head=s["branch"], title=title, body=body,
                  labels=pr_rules.labels(areas, project.labels),
                  reviewers=pr_rules.reviewers(areas, project.areas, author=None))
    write(state_dir, s, phase="PR_OPEN", pr=pr_ref(url, head), pushed=head, pr_link=link, pr_stacked=stacked,
          step="pr_open", expect="pr.merged")
    move(project, tracker, s, "pr_open", state_dir=state_dir, gate=gate, head=head)
    notify(say("pr_open", ref=s["ref"], title=s["title"], url=url))
    return s["phase"]


def pr_title(subject, ref):
    """The team's PR title: `<type>: <specific change> [<ref>]`, so a commit's scope `feat(user):` is dropped."""
    subject = re.sub(r"^(\w+)\([^)]*\)(!?):", r"\1\2:", subject)
    subject = re.sub(r"\s*\[[^\]]*\]\s*$", "", subject)
    return f"{subject} [{ref}]"


OTHER_HOME_PATH = re.compile(r"/(?:home|Users)/[^/\s`'\")\]]+/")


def paths_relative(text, repo):
    """`text` with the clone's own path as the working directory (`.`) and the home directory as `~`."""
    if repo:
        repo = str(repo).rstrip("/")
        text = re.sub(re.escape(repo) + r"/", "", text)
        text = re.sub(re.escape(repo) + r"(?![\w-]|\.\w)", ".", text)
    home = str(Path.home()).rstrip("/")
    if home:
        text = re.sub(re.escape(home) + r"(?![\w-]|[./]\w)", "~", text)
    return text


def local_paths_out(text, repo):
    """`text` without the machine's paths (`paths_relative`); a path still under a home directory (another
    project, another user) raises `KanbanError`: the PR text must not carry it."""
    shortened = paths_relative(text, repo)
    found = OTHER_HOME_PATH.search(shortened) or re.search(re.escape(str(Path.home()).rstrip("/")) + r"/", shortened)
    if found:
        raise KanbanError(f"The PR text carries a local path ({found.group(0)}…): write paths relative to the "
                          "repository, not absolute ones.")
    return shortened


def pr_body(ref, link, summary, verify, stacked, number=None, github=False, limitations=(), repo=None):
    """The reviewed PR text with the harness's verified project check and stack notes. `number`: the issue the PR
    names by a plain mention. `github`: no closing keyword is left anywhere in the text (projection.mention),
    whether or not the issue number is known. `repo`: the project's clone; its path, the home directory and any
    other local path are kept out of the text (`local_paths_out`)."""
    summary = local_paths_out(summary, repo)
    limitations = [{**note, "finding": local_paths_out(note["finding"], repo)} for note in limitations]
    summary = re.sub(r"\A\s*Title:[^\n]*\n", "", summary.strip() + "\n", count=1).strip()
    own = re.match(r"\[[^\]]*\]\(" + re.escape(link) + r"\)", summary) if link else None
    lines = [*([] if own else [f"[{ref}]({link})" if link else f"[{ref}]"]), *([f"Issue #{number}"] if number else []),
             *([""] if not own or number else []), summary]
    if verify:
        lines += ["", f"- `{verify}` — passed (exit 0)."]
    else:
        lines += ["", "- No project check is configured."]
    notes = [*([f"- Stacked on {stacked}: merge that PR first."] if stacked else []),
             *(f"- {note['decision'].capitalize()}: {note['finding']}" for note in limitations)]
    if notes:
        lines += ["", "## Notes", *notes]
    body = "\n".join(lines)
    body = paths_relative(body, repo)       # the project check may name a path of its own
    return projection.mention(body) if github or number else body


def verify_failed(project, state_dir, s, reason, notify):
    outcome = reason.strip().splitlines()[0][:160]
    if s["fixes"] >= project.workflow.limits.verify.max_fixes:
        write(state_dir, s, phase="WAITING_OWNER", settle={"role": "worker", "state": "changes", "outcome": outcome})
        notify(say("verify_stuck", ref=s["ref"], title=s["title"], fixes=s["fixes"]))
        return s["phase"]
    s["fixes"] += 1
    created = follow_up_task(project, s, f"{s['ref']} fix: the project check", reason)
    s["tasks"].append(created["id"])
    write(state_dir, s, phase="VERIFY_FIX", settle={"role": "worker", "state": "changes", "outcome": outcome},
          attempt={"role": "worker", "board_task": created["id"]})
    return s["phase"]


def run_head(s):
    """The commit a run stands on: its worktree's HEAD, else the commit it started from. What makes a board task of the
    run new is this head, so a step repeated on the same head returns the task it made."""
    if s.get("worktree") and Path(s["worktree"]).exists():
        try:
            return git(s["worktree"], "rev-parse", "HEAD")
        except (subprocess.CalledProcessError, OSError):
            pass                            # a worktree that lost its git data: the commit the run started from
    return s.get("base_sha") or "-"


def follow_up_task(project, s, title, lead):
    """A new worker task of the run on its worktree, after the last task (its parent): `lead` says what to fix. The
    task's key is the run and the head it fixes, so a later round on a new head is a new task. The
    body is the whole brief of a fresh worker and reviewer: the worktree and the card, the diff under review, the
    roles with their briefs and the round limit, the languages, and how the worker hands the task to the reviewer."""
    first = s["tasks"][0]
    body = "\n".join([
        f"Repository worktree: {s['worktree']} (branch {s['branch']}, {start_line(s) if s.get('base_sha') else 'the run branch'}). "
        "Follow AGENTS.md in that directory and the guides its code guide table lists.",
        "",
        lead,
        "",
        f"The card is {s['ref']} {s['title']}: its full brief is the body of the board task {first} "
        f"(`hermes kanban show {first}`).",
        *([f"The change under review is `git diff {s['base_sha']}...HEAD` in the worktree."] if s.get("base_sha") else []),
        "",
        *roles(project, s),
        *language_lines(project),
        "## How to work",
        f"- Fix it in {s['worktree']} on {s['branch']}, commit, {RERUN}, then call kanban_request_review with reviewer "
        f"\"{s['reviewer']}\". Include the complete PR text in metadata.pr_text in the colleagues language, with change "
        "bullets and check results; the reviewer checks its language and accuracy. Never push.",
        *approval_lines(project)])
    return json.loads(kanban("create", title, "--body", body,
                             "--assignee", s["worker"], "--workspace", f"dir:{s['worktree']}",
                             "--parent", s["tasks"][-1], "--completion-contract", "local-only",
                             "--max-runtime", "1h", "--max-retries", str(project.workflow.limits.board.max_retries),
                             "--idempotency-key", f"harness:{s['id']}:fix:{run_head(s)}", "--json"))


# ---- the routes: what a role's verdict leads to, from the workflow's `[roles]`

@contextlib.contextmanager
def run_lock(state_dir, run_id):
    """One writer of a run's record at a time where two passes meet (`run_events`' ignored events and the like)."""
    path = runs_dir(state_dir) / f"{run_id}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def completion(shown, profile=None):
    """The last completed board run of the task `shown` (of `profile` when given), or None."""
    runs = [r for r in shown.get("runs") or [] if r.get("outcome") == "completed"
            and (profile is None or r.get("profile") == profile)]
    runs.sort(key=lambda r: int(r.get("started_at") or 0))
    return runs[-1] if runs else None


def findings_of(role, verdict, run):
    """The open findings a result carries: `metadata.findings`, else the run's summary when the verdict does not have
    a positive effect; a positive verdict with no findings carries none."""
    meta = run.get("metadata") or {}
    listed = meta.get("findings")
    found = [str(f).strip() for f in listed if str(f).strip()] if isinstance(listed, list) else []
    summary = (run.get("summary") or "").strip()
    return found or ([summary or "see the board task"] if role.effect(verdict) != "positive" else [])


def chain_result(project, s, shown):
    """`(role, run)` of the result the last done board task of the chain holds: its last completion, read as the result
    of the role whose profile made it (the reviewer's or the writer's). A completion with only `approved_commit` (the
    review's own form of an approval) is the role's first positive verdict on that head. None when the task holds no
    completion of the chain's profiles. Whether the verdict is the role's own is `apply_result`'s to decide."""
    run = completion(shown)
    if run is None:
        return None
    writer, reviewer = run_roles(project)
    role = next((found for found, profile in ((reviewer, s["reviewer"]), (writer, s["worker"]))
                 if run.get("profile") == profile), None)
    if role is None:
        return None
    meta = dict(run.get("metadata") or {})
    if not isinstance(meta.get("verdict"), str) and meta.get("approved_commit") and role.first("positive"):
        meta.update(verdict=role.first("positive"), head=meta.get("head") or meta["approved_commit"])
    return role, {**run, "metadata": meta}


def route_brief(project, s, role, profile, source, findings, attempt):
    """The body of the board task of a role the run routes to: the run, the previous result with its findings, and how
    to finish."""
    found = graph_of(project).roles[role]
    previous = s["route"]
    options = [f"`{verdict}` ({found.effect(verdict)}: leads to {found.on[verdict]})" for verdict in found.verdicts]
    listed = [f"{number}. {finding}" for number, finding in enumerate(findings, 1)]
    said = (f"with the verdict `{previous['verdict']}`" if previous["verdict"]
            else "without a verdict of its role")
    return "\n".join([
        f"Repository worktree: {workspace_of(s)} ({'the merged target' if s['phase'] == 'MERGED' else 'branch ' + s['branch']}). "
        "Follow AGENTS.md in that directory and the guides its code guide table lists.",
        "",
        f"The card is {s['ref']} {s['title']}: its full brief is the body of the board task {s['tasks'][0]}.",
        *([f"The change under review is `git diff {s['base_sha']}...HEAD` in the worktree."]
          if s.get("base_sha") and s["phase"] != "MERGED" else []),
        "",
        "## Who does what",
        f"- {profile}: {role}, follow {brief_file(found)}, its section \"On the Hermes Kanban board\" included.",
        "Your name is the Assignee of your task context: do the role listed for it.",
        "",
        *language_lines(project),
        "## The previous result",
        f"- Role {previous['role']} finished board task {source} {said}.",
        f"- Its summary: {previous['summary'] or 'none'}",
        *(["- Its open findings:", *[f"  {line}" for line in listed]] if listed else ["- It left no open findings."]),
        "",
        "## How to finish",
        f"Complete this task with `kanban_complete`, a summary of your decision and `metadata={{\"verdict\": <one of: "
        f"{', '.join(options)}>}}`. When only some findings go on to the role the verdict leads to, add "
        "`\"route_findings\": [<numbers from 1>]`; the others become notes of the PR. Never block the task: a "
        "verdict is the only way out.",
        *card_edit_lines(found)]) + (f"\n\nAttempt {attempt + 1}: the earlier one ended without a verdict of your role."
                                           if attempt else "")


def card_edit_lines(role):
    """How a role writes cards: `metadata.card_edits`, and what its verdicts require of it."""
    needs = [f"`{verdict}` needs {' and '.join(f'a `{op}`' for op in ops)}" for verdict, ops in role.requires.items()]
    return ["", "Cards change only through `\"card_edits\"` in the same metadata, a list of `{\"op\": ...}` tables: "
            "`narrow` {card, title?, body}, `create` {title, body, labels?, blocked_by?, queue?} (`queue`: "
            "`after_current` | `end` | `none`; a `blocked_by` or `queue` left out takes the project's setting), "
            "`link` {card, blocked_by: [card]}, `close` {card, reason: completed | not_planned}."
            + (f" A verdict without its edits fails the attempt and you run again: {'; '.join(needs)}." if needs else "")]


def edit_gate(project, s, role, verdict, source, edits, gate):
    """`go`, `wait` or `stop` for writing the edits of a result: the project's `split.mode` through the owner's gate."""
    lines = "\n".join(f"- {edit['op']} {edit.get('card', edit.get('title', ''))}" for edit in edits)
    return gate(project.name, "split", f"{s['id']}/{source}", title=f"Write the card edits of {s['ref']}?",
                question=f"{s['ref']} «{s['title']}»: the {role.name} ended with `{verdict}` and these card edits:\n"
                         f"{lines}\nYes writes them.", link=None, mode=project.workflow.split.mode)


def owner_item(project, state_dir, s, source, role, verdict, summary, findings):
    """The owner's item for a result routed to `owner`, with its question: the role's own board task is complete and
    the run waits for the answer (`item_gate.resume`). Returns the item."""
    subject = f"run:{s['id']}"
    ident = f"route:{source}"
    listed = "; ".join(findings) if findings else ""
    text = str(language.render(say("role_owner_item", ref=s["ref"], title=s["title"], role=role, verdict=verdict,
                                   summary=summary or "-", findings=f" {listed}" if listed else ""),
                               language.settings_of(project)["owner"]))
    store = items.Store(state_dir)
    store.collect(subject, [dict(id=ident, subject=subject, source="route", ref=pr_url(s) or "", thread=None,
                                 author="singlepane", text=text, created_at=stamp())])
    with store.locked(subject):
        data = store.read(subject)
        item = next(i for i in data["items"] if i["id"] == ident)
        if not item_gate.unsettled(item, ("owner_question",)):
            item_gate.ask(item, "owner_question", text)
        store.write(subject, data)
    return item


def start_stand_role(project, state_dir, s, role, source, findings, pick, tracker=None, head=None, stage="before",
                     workspace=None):
    """Starts the role `role` that holds a stand (qa_role.py) on `head` (the worktree's by default): its lease is
    taken and its board task made by the check, and the run waits for it. It works in `workspace`; else in the
    checkout of the merged target for the stage \"after\", else in the tree `stand_tree` gives. False when no profile
    or stand can run it: the owner gets the item instead."""
    from . import qa_role
    head = head or git(s["worktree"], "rev-parse", "HEAD")
    try:
        qa_role.step_of(project, state_dir, s, tracker, role, pick,
                        workspace=workspace or (Path(workspace_of(s)) if stage == "after"
                                                else stand_tree(project, s, head)))(head, stage)
    except (qa_role.QaError, KanbanError) as error:
        alarms.report(f"{s['id']}: no check by the role {role.name} ({error})")
        return False
    waiting = {"role": role.name, "task": (s.get("qa") or {}).get("task") or f"stand:{role.name}:{head}",
               "source": source, "origin": s["tasks"][-1], "findings": findings, "stand": {"head": head, "stage": stage}}
    write(state_dir, s, route_start=None, route_wait=waiting, step=f"route:{role.name}",
          expect="board.task_done")
    return True


def stand_tree(project, s, head):
    """The tree the check of `head` is told to work in: the run's worktree when it is on `head`, else a detached worktree
    of its own on `head` (fetched from the PR's branch), so that a push that replaced the head does not leave the check
    in a tree on the old commit. A head that cannot be fetched is an error."""
    if Path(s["worktree"]).exists() and git(s["worktree"], "rev-parse", "HEAD") == head:
        return None
    own = worktree_path(project.repo, f"{s['id']}-qa")
    if own.exists() and git(own, "rev-parse", "HEAD") == head:
        return own
    fetched = subprocess.run(["git", "-C", str(project.repo), "fetch", "--quiet", "origin", s["branch"]],
                             capture_output=True, text=True)
    if fetched.returncode:
        raise KanbanError(f"the branch {s['branch']} was not fetched: {(fetched.stderr or fetched.stdout).strip()[-300:]}")
    if subprocess.run(["git", "-C", str(project.repo), "cat-file", "-e", f"{head}^{{commit}}"],
                      capture_output=True).returncode:
        raise KanbanError(f"the head {head[:9]} is not on the fetched branch {s['branch']}")
    return detached_tree(project, worktree_path(project.repo, f"{s['id']}-qa"), head)


def follow_stand_role(project, state_dir, s, waiting, pick, notify, tracker=None, head=None, gate=no_gate, place=None):
    """One pass of a waiting role that holds a stand: while its check works the run waits; its result follows the
    workflow like any role's (`apply_result`). `head` is the PR's head as the forge shows it now: a check of another
    head is given up before any verdict is read (its lease is released, its result is never applied), and the role
    starts again on the head the condition asks it for."""
    from . import qa_role
    role = graph_of(project).roles[waiting["role"]]
    stand = waiting["stand"]
    if head and stand["stage"] == "before" and head != stand["head"]:
        record = s.get("qa")
        try:
            if record:
                qa_role.step_of(project, state_dir, s, tracker, role, pick).void(
                    record, f"the PR's head is {head[:9]} now, not {stand['head'][:9]}")
        except qa_role.QaError as error:        # the release is read back again by the next pass
            alarms.report(f"{s['id']}: the check by {role.name} of {stand['head'][:9]} is not given up yet: {error}")
            return True
        write(state_dir, s, route_wait=None, step="merge_wait", expect="pr.merged")
        return False
    try:
        tree = stand_tree(project, s, stand["head"]) if stand["stage"] == "before" else Path(workspace_of(s))
    except KanbanError as error:
        alarms.report(f"{s['id']}: no tree for the check by {role.name} of {stand['head'][:9]} ({error})")
        return True
    found = qa_role.advance(project, state_dir, s, tracker, role, stand["head"], stand["stage"], pick, workspace=tree)
    if found is None:
        return True
    run, task = found
    write(state_dir, s, route_wait={**waiting, "task": task})
    return apply_result(project, state_dir, s, role, run, task, pick, notify, tracker, gate, place)


def workspace_of(s):
    """Where the roles of the run work: on the merged target while the roles of `merge.after_merge` run, else in the
    card's worktree."""
    return ((s.get("after_merge") or {}).get("workdir") if s.get("phase") == "MERGED" else None) or s["worktree"]


def after_merge_due(project, s, base, head, at=None):
    """The record a merge into `base` leaves in the run for the roles of `merge.after_merge`, or None when the project
    names none. It is written with the phase `MERGED`, so a start that failed or was interrupted is found again.
    `at` is the commit of the merged target when the merge made it (a local one), else it is read from the remote."""
    head = head or (s.get("pr") or {}).get("head") or s.get("merged_head")
    if not project.workflow.merge.after_merge or not head:
        return None
    return {"base": base, "head": head, "at": at, "workdir": None, "index": 0}


def merged_commit(project, s, due):
    """The commit of the merged target the roles work on: the one the merge made (a local one) or the run already
    fixed, else the remote's tip, which must hold the merged head."""
    at = due.get("at")
    if at:
        return at
    repo = project.repo
    git(repo, "fetch", "-q", "origin", f"+refs/heads/{due['base']}:refs/remotes/origin/{due['base']}")
    at = git(repo, "rev-parse", f"origin/{due['base']}")
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", due["head"], at],
                      capture_output=True).returncode:
        raise KanbanError(f"{s['id']}: origin/{due['base']} at {at[:9]} does not hold the merged head "
                          f"{due['head'][:9]} yet")
    return at


def merged_checkout(project, s, due):
    """`due` (its `at` is the merged target's commit, stored in the run before this is called) with `workdir`: a
    detached checkout of exactly that commit, so a role reads the merge and not the card's branch. Created once per
    run, checked every time."""
    repo, at = project.repo, due["at"]
    workdir = Path(s["worktree"]).with_name(f"{s['id']}-after-merge")
    if not workdir.exists():
        git(repo, "worktree", "add", "-q", "--detach", str(workdir), at)
    if git(workdir, "rev-parse", "HEAD") != at or git(workdir, "status", "--porcelain", "--untracked-files=no"):
        raise KanbanError(f"{s['id']}: {workdir} is not a clean checkout of the merged target {at[:9]}")
    return {**due, "at": at, "workdir": str(workdir)}


def drop_after_merge(project, state_dir, s, **fields):
    """The roles of `merge.after_merge` are over (or the run goes back to work): the record and the checkout go."""
    due = s.get("after_merge") or {}
    write(state_dir, s, after_merge=None, **fields)
    check_tree = worktree_path(project.repo, f"{s['id']}-qa")      # the tree a check of a head the worktree was not on made
    if check_tree.exists():
        try:
            git(project.repo, "worktree", "remove", "--force", str(check_tree))
        except (subprocess.CalledProcessError, OSError) as error:
            alarms.report(f"{s['id']}: the tree {check_tree} of a check was not removed: {error}")
    if due.get("workdir"):
        try:
            git(project.repo, "worktree", "remove", "--force", due["workdir"])
        except (subprocess.CalledProcessError, OSError) as error:
            alarms.report(f"{s['id']}: the checkout {due['workdir']} of the merged target was not removed: {error}")


def after_merge_brief(project, s, role, profile, due):
    """The body of the task of a role of `merge.after_merge`: its working directory is the merged target; read only."""
    found = graph_of(project).roles[role]
    options = " | ".join(f'"{verdict}"' for verdict in found.verdicts)
    return "\n".join([
        f"Repository worktree: {due['workdir']} (a detached checkout of {due['base']} at {due['at']}, the merge of the "
        "card). Follow AGENTS.md in that directory and the guides its code guide table lists.",
        "",
        f"The PR of the card is merged into {due['base']}: its head {due['head']} is part of this commit.",
        f"The card is {s['ref']} {s['title']}: its full brief is the body of the board task {s['tasks'][0]}.",
        "",
        "## Who does what",
        f"- {profile}: {role}, follow {brief_file(found)}, its section \"On the Hermes Kanban board\" included.",
        "Your name is the Assignee of your task context: do the role listed for it.",
        "",
        *language_lines(project),
        "## How to work",
        f"- {role}: complete the task with `metadata={{\"verdict\": {options}, \"head\": \"{due['head']}\"}}`; the result "
        "counts for that head only. Read only; never push."])


def start_after_merge(project, state_dir, s, pick, notify, tracker=None):
    """Starts the role `index` of `merge.after_merge` on the merged target as a board task of its own; the run stays
    `MERGED` and waits for its verdict (`route_wait`, followed by `follow_route`). The next role starts when the
    result (and the route it leads along) ends in `deliver`. A role with no profile to run it goes to the owner. Safe
    to call again: a role that waits is not started twice. False when nothing was started."""
    due = s.get("after_merge")
    if not due or s.get("route_wait") or s.get("route_start") or s["phase"] != "MERGED":
        return False
    roles = list(project.workflow.merge.after_merge)
    if due["index"] >= len(roles):
        drop_after_merge(project, state_dir, s, step="run_end")
        return False
    role = roles[due["index"]]
    held = graph_of(project).roles[role].stand      # a role that holds a stand chooses its profile with its lease
    profile = None if held else role_profile(project, s, role, pick)
    if profile is None and not held:
        found = owner_item(project, state_dir, s, f"after-merge:{role}", role, "not run: no profile",
                           f"No profile can run {role} on the merged {due['base']}.", [])
        item_gate.to_owner(state_dir, s, notify, {"waiting": [found]}, f"no profile for {role} after the merge",
                           after_merge={**due, "owner": True}, step="owner")
        return True
    due = {**due, "at": merged_commit(project, s, due)}
    write(state_dir, s, after_merge=due)        # the exact commit is owed before the checkout is made
    due = merged_checkout(project, s, due)
    write(state_dir, s, after_merge=due)
    if held:        # the check of the merged commit, in the checkout made for it; its result follows the role's `on`
        if start_stand_role(project, state_dir, s, graph_of(project).roles[role], due["head"], [], pick, tracker,
                            head=due["at"], stage="after", workspace=Path(due["workdir"])):
            return True
        found = owner_item(project, state_dir, s, f"after-merge:{role}", role, "not run: no profile or stand",
                           f"No profile or stand can run {role} on the merged {due['base']}.", [])
        item_gate.to_owner(state_dir, s, notify, {"waiting": [found]}, f"no profile or stand for {role} after the merge",
                           after_merge={**due, "owner": True}, step="owner")
        return True
    created = json.loads(kanban(
        "create", f"{s['ref']} {role}: the merge of {due['head'][:9]} into {due['base']}",
        "--body", after_merge_brief(project, s, role, profile, due),
        "--assignee", profile, "--workspace", f"dir:{due['workdir']}", "--completion-contract", "local-only",
        "--max-runtime", "1h", "--max-retries", str(project.workflow.limits.board.max_retries),
        "--idempotency-key", f"harness:{s['id']}:after_merge:{role}:{due['head'][:12]}:{due['index']}", "--json"))
    write(state_dir, s,
          route_wait={"role": role, "task": created["id"], "source": created["id"], "origin": created["id"],
                      "findings": None},
          step=f"after_merge:{role}", expect="board.task_done",
          attempt={"role": role, "board_task": created["id"]})
    return True


def start_route(project, state_dir, s, role, source, findings, pick, tracker=None, head=None, stage="before"):
    """Creates the board task of the role `role` for the result of `source`. A role that holds a stand checks `head`
    at `stage` (\"after\": in the checkout of the merged target). False when no profile can run the role: the owner
    gets the item instead."""
    if graph_of(project).roles[role].stand:
        return start_stand_role(project, state_dir, s, graph_of(project).roles[role], source, findings, pick, tracker,
                                head=head, stage=stage)
    profile = role_profile(project, s, role, pick)
    if profile is None:     # the route stays owed until the owner holds the item (the caller clears it)
        return False
    attempt = (s.get("rounds") or {}).get(role, 0)
    created = json.loads(kanban(
        "create", f"{s['ref']} {role}: decide on the result of {source}",
        "--body", route_brief(project, s, role, profile, source, findings, attempt),
        "--assignee", profile, "--workspace", f"dir:{workspace_of(s)}", "--completion-contract", "local-only",
        "--max-runtime", "1h", "--max-retries", str(project.workflow.limits.board.max_retries),
        "--idempotency-key", f"harness:{s['id']}:route:{role}:{source}:{attempt}", "--json"))
    write(state_dir, s, route_start=None,
          route_wait={"role": role, "task": created["id"], "source": source, "origin": s["tasks"][-1],
                      "findings": findings},
          step=f"route:{role}", expect="board.task_done",
          attempt={"role": role, "board_task": created["id"]})
    return True


def apply_result(project, state_dir, s, role, run, source, pick, notify, tracker=None, gate=no_gate, place=None):
    """Follows the result of `role` on board task `source` along the workflow: the verdict decides where the run goes,
    a missing or foreign verdict is a failed attempt of the role (it runs again until its `round_limit`, then
    `on_limit`). True when the run waits or has changed (the delivery goes no further this pass), False when the
    delivery goes on. The card edits of the result are written through `tracker` (`card_edits.apply`) once the
    owner's gate lets them (`split.mode`); until it does the run waits and nothing is written. The verdict is stored as a decision on the head it was given for, so that the merge condition
    reads it (`merge_condition`); the chain task the result came from is marked as handled."""
    graph = graph_of(project)
    meta = run.get("metadata") or {}
    said = meta.get("verdict") if isinstance(meta.get("verdict"), str) else None
    verdict = said if said in role.verdicts else None
    rounds = dict(s.get("rounds") or {})
    outcome = role_data.decide(graph, role.name, meta, rounds.get(role.name, 0))
    if outcome.kind == "route" and replaces_with_delivery(project, s, outcome.role):
        outcome = role_data.Outcome(role_data.DELIVER, failed=outcome.failed)
    if outcome.failed:
        rounds[role.name] = rounds.get(role.name, 0) + 1
    edits = card_edits_of(role, verdict, meta)
    declined = False
    if edits and outcome.kind != "retry":
        answer = edit_gate(project, s, role, verdict, source, edits, gate)
        if answer == "wait":
            return True
        if answer == "stop":
            edits, declined = [], True
            outcome = role_data.Outcome(role_data.OWNER, failed=outcome.failed)
        else:
            if tracker is None:
                raise KanbanError(f"{s['id']}: the card edits of board task {source} have no tracker to go to")
            kept = dict(s.get("card_edits") or {})
            card_edits.apply(project, tracker, place, edits, card_number(s), kept.get(source, []),
                             lambda written: write(state_dir, s, card_edits={**kept, source: written}))
    waiting = s.get("route_wait") or {}
    after_merge = s.get("after_merge") if s["phase"] == "MERGED" else None     # a role of the merged target (or its route)
    held = waiting.get("stand") or {}       # what a role that holds a stand was checking: the next one checks it again
    checked = held.get("head") or (after_merge or {}).get("at")
    stage = held.get("stage") or ("after" if after_merge else "before")
    carried = waiting.get("findings") if waiting.get("task") == source else None
    origin = waiting.get("origin", source) if carried is not None else source
    listed = meta.get("findings")
    own = [str(f).strip() for f in listed if str(f).strip()] if isinstance(listed, list) else []
    findings = carried if carried is not None and not own else findings_of(role, verdict, run)
    summary = (run.get("summary") or "").strip()
    if declined:
        summary = f"{summary}\nThe owner declined the card edits of this result.".strip()
    if carried is not None and not own:
        chosen = meta.get("route_findings")
        picked = [n for n in chosen if type(n) is int and 1 <= n <= len(findings)] if isinstance(chosen, list) else None
        go_on = [findings[n - 1] for n in picked] if picked is not None else list(findings)
        left = [f for f in findings if f not in go_on]
    else:
        go_on, left = list(findings), []
    noted = [{"finding": f, "decision": "noted"} for f in left]
    # a reset's task is a result of the board already (`board_results`), not a decision stored on the run
    reset_task = source in {r.get("task") for r in (s.get("resets") or {}).values()}
    decided = [] if verdict is None or reset_task else [{"role": role.name, "verdict": verdict, "at": stamp(),
                                           "head": meta["head"] if isinstance(meta.get("head"), str) and meta["head"]
                                           else git(s["worktree"], "rev-parse", "HEAD")}]
    base = {"rounds": rounds, "route_wait": None, "route": {"role": role.name, "verdict": verdict, "summary": summary},
            "routed": [*(s.get("routed") or []), *dict.fromkeys([source, origin])],
            "decisions": [*(s.get("decisions") or []), *decided],
            "role_results": [*(s.get("role_results") or []), {"role": role.name, "verdict": verdict, "task": source,
                                                              "at": stamp()}],
            "limitations": [*(s.get("limitations") or []), *noted]}

    def start(name, lead, sent):
        """The role `name` starts on its own task, or as a new task of the writer. False: no profile to run it."""
        if graph.role(name) is run_roles(project)[0]:
            fixes = s.get("route_fixes", 0) + 1
            created = follow_up_task(project, s, f"{s['ref']} fix: the result of {role.name} ({verdict or 'no verdict'})",
                                     lead + "\n" + "\n".join(f"- {finding}" for finding in sent
                                                              or [summary or "see the board task"]))
            s["tasks"].append(created["id"])
            write(state_dir, s, **base, phase="RUNNING", route_fixes=fixes,
                  settle={"role": "worker", "state": "changes", "outcome": f"{role.name}: {verdict or 'no verdict'}"},
                  attempt={"role": "worker", "board_task": created["id"]})
            if after_merge:     # the fix is work on the target: its delivery merges again and the list starts over
                drop_after_merge(project, state_dir, s)
            return True
        # the route is owed until its task exists (`route_start`): a failed or interrupted start is made again by the
        # next pass (`follow_route`), the idempotency key of the task keeps it to one
        write(state_dir, s, **base, route_start={"role": name, "source": source, "findings": sent,
                                                "head": checked, "stage": stage})
        return start_route(project, state_dir, s, name, source, sent, pick, tracker, checked, stage)

    if outcome.kind == "retry":
        if start(role.name, f"Your earlier result (board task {source}) ended without a verdict of your role "
                            f"({', '.join(role.verdicts)}). Do the work again and finish with a verdict:", findings):
            return True
        outcome = role_data.Outcome("owner", failed=True)
    if outcome.kind == "route":
        if start(outcome.role, f"The {role.name} ended with the verdict `{verdict or 'none'}` and these findings go to you:",
                 go_on):
            return True
        outcome = role_data.Outcome("owner", failed=True)
    if outcome.kind == role_data.DELIVER:
        notes = [{"finding": f, "decision": (verdict or "noted").replace("_", " ")} for f in go_on]
        write(state_dir, s, **{**base, "limitations": [*base["limitations"], *notes]},
              **({"after_merge": {**after_merge, "index": after_merge["index"] + 1}} if after_merge else {}))
        if after_merge:     # the merge is done: the next role of `after_merge` is what delivery means here
            start_after_merge(project, state_dir, s, pick, notify, tracker)
            return True
        return False
    if outcome.kind == role_data.END:
        if after_merge:     # nothing is declined after a merge: the roles after this one do not run
            write(state_dir, s, **base)
            drop_after_merge(project, state_dir, s, step="run_end")
            return True
        write(state_dir, s, **base, phase="DECLINED", step="run_end")
        return True
    item = owner_item(project, state_dir, s, source, role.name, verdict or "no verdict", summary, go_on)
    # the result is settled and the run handed over in one write: an interruption never leaves the result marked
    # handled (route_wait cleared) while the run is still MERGED
    item_gate.to_owner(state_dir, s, notify, {"waiting": [item]},
                       f"{role.name} routed its result to the owner (board task {source})",
                       **base, route_start=None, step="owner",
                       **({"after_merge": {**after_merge, "owner": True}} if after_merge else {}))
    return True


def card_edits_of(role, verdict, meta):
    """The checked edits of a result that serve its verdict (none when it has none, or when the result fails its
    attempt: that one writes nothing)."""
    if verdict is None or role_data.edits_problem(role, verdict, meta):
        return []
    return card_edits_data.parse(meta)


def follow_route(project, state_dir, s, shown, pick, notify, tracker=None, head=None, gate=no_gate, place=None):
    """The roles' results on the run's last done board task: a pending role's task is read first, else the chain's own
    result. True when the run waits or changed; False when the delivery goes on."""
    fields = stand_route_fields(s, project)
    if fields:
        write(state_dir, s, **fields)
    owed = s.get("route_start")
    if owed and owed["role"] not in graph_of(project).roles:
        alarms.report(f"{s['id']}: the owed route starts the role {owed['role']}, which the graph of "
                      f"{project.name} does not have; dropped, the delivery goes on")
        write(state_dir, s, route_start=None)
        owed = None
    if owed:
        if start_route(project, state_dir, s, owed["role"], owed["source"], owed["findings"], pick, tracker,
                       owed.get("head") or head, owed.get("stage", "before")):
            return True
        was = s.get("route") or {}
        due = s.get("after_merge") if s["phase"] == "MERGED" else None
        item = owner_item(project, state_dir, s, owed["source"], was.get("role") or owed["role"],
                          was.get("verdict") or "no verdict", was.get("summary") or "", owed["findings"])
        item_gate.to_owner(state_dir, s, notify, {"waiting": [item]},
                           f"{owed['role']} has no profile to run the route of {owed['source']}",
                           route_start=None, step="owner",
                           **({"after_merge": {**due, "owner": True}} if due else {}))
        return True
    waiting = s.get("route_wait")
    if waiting and waiting.get("stand"):
        return follow_stand_role(project, state_dir, s, waiting, pick, notify, tracker, head, gate, place)
    if waiting and waiting["role"] not in graph_of(project).roles:
        alarms.report(f"{s['id']}: the pending route waits for the role {waiting['role']}, which the graph of "
                      f"{project.name} does not have; dropped, the delivery goes on")
        write(state_dir, s, route_wait=None)
        waiting = None
    if waiting:
        routed = board_task(waiting["task"])
        status = routed["task"]["status"]
        if status == "archived":
            write(state_dir, s, phase="WAITING_OWNER", route_wait=None,
                  error=f"board task {waiting['task']} archived while the {waiting['role']} decided")
            return True
        if status != "done":
            return True
        found = graph_of(project).roles[waiting["role"]]
        run = completion(routed) or {}
        follow_board(state_dir, s, routed)
        return apply_result(project, state_dir, s, found, run, waiting["task"], pick, notify, tracker, gate, place)
    last = s["tasks"][-1]
    if last in (s.get("routed") or []):
        return False
    result = chain_result(project, s, shown)
    if result is None:
        return False
    return apply_result(project, state_dir, s, result[0], result[1], last, pick, notify, tracker, gate, place)


PR_FIELDS = "state,isDraft,reviewDecision,reviews,mergeStateStatus,baseRefName,headRefOid,number"


def gh_pr_view(repo, url):
    return json.loads(gh("pr", "view", url, "--json", PR_FIELDS, cwd=repo))


def gh_merge(repo, number, sha):
    """An ordinary merge commit, the team's way, only of the head that was reviewed; branch protection applies."""
    gh("pr", "merge", str(number), "--merge", "--match-head-commit", sha, cwd=repo)


def gh_retarget(repo, number, base):
    gh("api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/pulls/{number}", "-f", f"base={base}", cwd=repo)


def retarget_release(project, s, info, latest, notify, is_ancestor, retarget):
    """Moves an open PR of ours on an older release branch to the newest one when that one contains it (the diff
    stays the same), and tells the owner; True when it moved. Nothing else is decided."""
    base = info.get("baseRefName") or ""
    if base == latest or not fnmatch.fnmatchcase(base, project.target) or not is_ancestor(project.repo, base, latest):
        return False
    retarget(project.repo, info["number"], latest)
    notify(say("pr_moved", ref=s["ref"], title=s["title"], number=info["number"], base=base, latest=latest))
    return True


def follow_release(project, state_dir, s, info, latest, notify, is_ancestor, retarget):
    """An open PR of ours on an older release branch moves to the newest one when that one contains it (the diff
    stays the same); otherwise the owner hears it once. True when the PR sits on the newest release now."""
    base = info.get("baseRefName") or ""
    if base == latest or not fnmatch.fnmatchcase(base, project.target):
        return base == latest
    if not retarget_release(project, s, info, latest, notify, is_ancestor, retarget) and s.get("release_warned") != base:
        s["release_warned"] = base
        write(state_dir, s)
        notify(say("pr_not_moved", ref=s["ref"], title=s["title"], number=info["number"], base=base, latest=latest))
    return False


def github_rejected(info):
    """Whether GitHub holds a rejection of the PR: the decision, or (with no decision, a base branch without a review
    rule) the latest approving or rejecting review of some reviewer."""
    if info.get("reviewDecision"):
        return info["reviewDecision"] == "CHANGES_REQUESTED"
    latest = {}
    for review in info.get("reviews") or []:
        if review.get("author") and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[review["author"]["login"]] = review
    return any(r["state"] == "CHANGES_REQUESTED" for r in latest.values())


def sync_runs_of(state_dir, s):
    """The sync runs (`sync_pr`) on the PR branch of run `s`: their reviewer's results are about the same PR."""
    if state_dir is None or not s.get("branch"):
        return []
    found = []
    for path in run_files(state_dir):
        try:
            other = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if other.get("kind") == "sync" and other.get("branch") == s["branch"] and other.get("id") != s.get("id"):
            found.append(other)
    return found


def board_results(s, board=None, role="reviewer", graph=None, state_dir=None):
    """`[result]` of the run (core/merge_condition.py), oldest first: the completions of the run's board tasks that are
    attempts of a role, and the orchestrator's decisions stored on the run. A run is an attempt of the role the reset
    named when its task came from a reset, else of the role of the attempt that holds it (`board_run`, or the whole
    task when it is none of the run's own), else of the reviewer `role` when the run's reviewer profile ran it. With a
    `state_dir`, the tasks of the sync runs on the PR branch count the same way, their own reviewer's runs as the
    reviewer's. None when a task that could not be read may hold a later refusal: the review is not confirmed."""
    resets = {r["task"]: r for r in (s.get("resets") or {}).values() if r.get("task")}
    sources = [s, *sync_runs_of(state_dir, s)]
    held = [a for src in sources for a in src.get("attempts") or [] if a.get("role") not in (None, "worker", "reviewer")]
    by_run = {a["board_run"]: a["role"] for a in held if a.get("board_run")}
    own = list(dict.fromkeys(task for src in sources for task in src.get("tasks", [])))
    by_task = {a["board_task"]: a["role"] for a in held if a.get("board_task") and a["board_task"] not in own
               and a["board_task"] not in resets}
    reviewers = {task: src.get("reviewer") for src in sources[1:] for task in src.get("tasks", [])}
    synced = set(reviewers) - set(s.get("tasks", []))
    ids = list(dict.fromkeys([*own, *resets, *by_task]))
    shown_tasks = (board or board_tasks)(ids)
    if len(shown_tasks) != len(ids):
        return None
    runs = []
    for index, shown in enumerate(shown_tasks):
        task = (shown.get("task") or {}).get("id") or ids[index]
        for run in shown.get("runs", []):
            who = (resets[task]["role"] if task in resets else by_task.get(task) or by_run.get(run.get("id"))
                   or (role if run.get("profile") == reviewers.get(task, s.get("reviewer")) else None))
            if who and run.get("outcome"):
                runs.append((int(run.get("started_at") or 0), len(runs), task,
                             {**run, "role": who, "at": board_time(run.get("ended_at") or run.get("started_at")),
                              **({"sync": True} if task in synced else {})}))
    runs.sort(key=lambda item: item[:2])
    found = merge_condition.results_of(role, [(task, run) for _, _, task, run in runs], s.get("attempts") or [], resets, graph)
    decided = [merge_condition.result(d["role"], d["verdict"], d["head"], d["at"], graph=graph) for d in s.get("decisions") or []]
    return sorted([*found, *decided], key=lambda item: item["at"] or "")


def run_approved(s, info, board=None, project=None):
    """Whether the run's reviewer approved exactly this PR head: its latest result on the head is its positive verdict
    (the project's reviewer role, else the shipped `default` one). A later push, a later refusal or no review at all is
    not approved."""
    head = info.get("headRefOid")
    graph = graph_of(project) if project is not None else None
    reviewer = run_roles(project)[1].name if project is not None else "reviewer"
    positive = merge_condition.bridged(reviewer, "positive", graph)
    results = board_results(s, board, reviewer, graph)
    flow = SimpleNamespace(requires=((f"{reviewer}:{positive}",),), after_push="reset")
    return bool(head) and bool(positive) and results is not None and merge_condition.holds(flow, results, [], head, None)


def accept_head(state_dir, run_id, head, project=None):
    """The orchestrator's decision to accept `head` of the run's PR: stored as `orchestrator:accept` on that head."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", head or ""):
        raise KanbanError(f"{run_id}: {head!r} is not the SHA of a commit")
    with run_lock(state_dir, run_id):
        s = load(state_dir, run_id, project)
        write(state_dir, s, decisions=[*(s.get("decisions") or []),
                                       {"role": "orchestrator", "verdict": "accept", "head": head, "at": stamp()}])
    return s


def store_base_merge(state_dir, branch, record, project=None):
    """A base merge singlepane made on `branch`, recorded on every run of that branch: the run that watches the PR is
    not the one that made the merge. A state directory may hold runs of several projects that share a repository:
    `project` clears a stand route only of the runs it owns."""
    for path in run_files(state_dir):
        try:
            found = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if found.get("branch") != branch or not found.get("id"):
            continue
        with run_lock(state_dir, found["id"]):
            s = load(state_dir, found["id"], project)
            kept = [m for m in s.get("base_merges") or [] if m.get("commit") != record["commit"]]
            write(state_dir, s, base_merges=[*kept, record])


def github_results(info, role, graph=None):
    """`[result]` of GitHub's reviews of the PR as the reviewer's: the decision or each reviewer's latest review on the
    head it names is the reviewer role's positive verdict on that head; a rejection is its negative verdict of no head
    in particular (it holds whatever the head, as `github_rejected` has it). Each result carries the time GitHub gave its
    review (`at`, "" when it gave none), so `ordered` can place it among the run's own results. The verdict names are the role's own (`merge_condition.bridged`)."""
    head = info.get("headRefOid")
    latest = {}
    for review in info.get("reviews") or []:
        if review.get("author") and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[review["author"]["login"]] = review
    if info.get("reviewDecision"):
        decided = "APPROVED" if info["reviewDecision"] == "APPROVED" else "CHANGES_REQUESTED"
        stated = [r for r in latest.values() if r["state"] == decided]
        goes = [(head, max([r.get("submittedAt") or "" for r in stated] or [""]))] if info["reviewDecision"] == "APPROVED" else []
        rejected = info["reviewDecision"] == "CHANGES_REQUESTED"
        rejected_at = max([r.get("submittedAt") or "" for r in stated] or [""])
    else:
        goes = [((r.get("commit") or {}).get("oid"), r.get("submittedAt") or "") for r in latest.values() if r["state"] == "APPROVED"]
        rejected = any(r["state"] == "CHANGES_REQUESTED" for r in latest.values())
        rejected_at = max([r.get("submittedAt") or "" for r in latest.values() if r["state"] == "CHANGES_REQUESTED"] or [""])
    positive = merge_condition.bridged(role, "positive", graph)
    negative = merge_condition.bridged(role, "negative", graph)
    return [*([merge_condition.result(role, positive, oid, at, graph=graph) for oid, at in goes if oid] if positive else []),
            *([merge_condition.result(role, negative, None, rejected_at, graph=graph, effect="negative")] if rejected else [])]


def role_profile(project, s, role, pick=None):
    """The board profile that runs `role` for this run: its own worker or reviewer, else an open pool of the machine
    (`pick(taken, role=role)`, by default `local_delivery.choose_qa`) chosen by the role's `pool_rule`: `least_busy`
    leaves nobody out, `other_account` leaves out the writer's pool; None when the role has no profile to run it."""
    worker, reviewer = run_roles(project)
    if role == worker.name:
        return s["worker"]
    if role == reviewer.name:
        return s["reviewer"]
    from . import local_delivery
    found = graph_of(project).roles.get(role)
    taken = {s["worker"]} if found is not None and found.pool_rule == "other_account" else set()
    try:
        return (pick or local_delivery.choose_qa)(taken, role=role)
    except Exception as error:      # no open pool, or the machine's pools and limits could not be read
        alarms.report(f"{s['id']}: no profile for the role {role} of the reset ({error})")
        return None


def review_brief(project, s, role, profile, kind, previous, head):
    """The body of the task a reset makes: the head to check and, for a delta, the head the approval was on."""
    found = graph_of(project).roles[role]
    options = " | ".join(f'"{verdict}"' for verdict in found.verdicts)
    since = f"the changes since the approved head: `git diff {previous}..{head}` (fetch `origin/{s['branch']}` first)" \
        if kind == "delta" else f"the whole PR at its head: `git diff {s['base_sha']}...{head}`"
    return "\n".join([
        f"Repository worktree: {s['worktree']} (branch {s['branch']}). Follow AGENTS.md in that directory and the guides "
        "its code guide table lists.",
        "",
        f"The PR head is now {head}; an earlier head, {previous}, was approved." if kind == "delta"
        else f"The PR head is now {head}.",
        f"Check {since}.",
        f"The card is {s['ref']} {s['title']}: its full brief is the body of the board task {s['tasks'][0]}.",
        "",
        *(roles(project, s) if role == run_roles(project)[1].name else
          ["## Who does what",
           f"- {profile}: {role}, follow {brief_file(found)}, its section \"On the Hermes Kanban board\" included.",
           "Your name is the Assignee of your task context: do the role listed for it.", ""]),
        *language_lines(project),
        "## How to work",
        f"- {role}: complete the task with `metadata={{\"verdict\": {options}, \"head\": \"{head}\"}}`; the result counts "
        "for that head only. Read only; never push."])


def reset_review(project, state_dir, s, flow, previous, head, number=None, pick=None):
    """A head the approval of `previous` does not reach: `on_reset` runs once for it (an owner item, or an attempt of
    the named role on `{from: previous, to: head}`, or on the whole head). A role the project's roles lack or one with
    no profile to run it goes to the owner."""
    resets = s.get("resets") or {}
    if head in resets:
        return
    role, kind = merge_condition.parse_reset(flow.on_reset)
    entry = {"role": role, "kind": kind or "owner", "from": previous if kind != "full" else None, "to": head,
             "task": None, "profile": None, "at": stamp()}
    found = graph_of(project).roles.get(role) if kind else None
    profile = None
    if found is not None and found.enabled:
        profile = role_profile(project, s, role, pick)
    if profile is None:
        subject = f"run:{s['id']}"
        text = language.render(say("merge_reset_item", number=number or s.get("pr_number") or "", ref=s["ref"],
                                   title=s["title"], head=head[:9], approved=previous[:9]),
                               language.settings_of(project)["owner"])
        items.Store(state_dir).collect(subject, [dict(id=f"merge-reset:{head}", subject=subject, source="merge",
                                                ref=pr_url(s) or "", thread=None, author="singlepane", text=str(text),
                                                created_at=stamp())])
        write(state_dir, s, resets={**resets, head: {**entry, "role": role if kind else "owner", "kind": "owner"}})
        return
    created = json.loads(kanban(
        "create", f"{s['ref']} {role}: the head moved to {head[:9]}",
        "--body", review_brief(project, s, role, profile, kind, previous, head),
        "--assignee", profile, "--workspace", f"dir:{s['worktree']}", "--completion-contract", "local-only",
        "--max-runtime", "1h", "--max-retries", str(project.workflow.limits.board.max_retries),
        "--idempotency-key", f"harness:{s['id']}:reset:{head[:12]}", "--json"))
    write(state_dir, s, resets={**resets, head: {**entry, "task": created["id"], "profile": profile}},
          attempt={"role": role, "board_task": created["id"]}, step="merge_wait",
          **({"route_wait": {"role": role, "task": created["id"], "source": created["id"], "origin": created["id"],
                             "findings": None}} if found.trigger == "event" else {}),
          expect="pr.merged")


def stand_gaps(project, flow, results, merges, info):
    """The groups of `requires` that lack only the results of roles that hold a stand on the PR's head: for each, its
    roles. Nothing a push or a clean base merge carried is among them: such a head needs its own check, not a review."""
    graph, head = graph_of(project), info["headRefOid"]
    out = []
    for group in merge_condition.unmet(flow, results, merges, head, info.get("baseRefName")):
        found = [graph.roles.get(text.partition(":")[0]) for text in group]
        if group and all(role is not None and role.enabled and role.stand for role in found):
            out.append(found)
    return out


def chase_stand_role(project, state_dir, s, flow, results, merges, info, pick, tracker):
    """A group of `requires` that lacks only the results of roles that hold a stand on this head starts one of them (the
    check of a head nobody has checked, or of the head a push replaced). Once per head: a role that is waiting, or
    that failed on the head, is not started again; True when a check was started."""
    if s.get("route_wait") or s.get("phase") != "PR_OPEN":
        return False
    head = info["headRefOid"]
    for found in stand_gaps(project, flow, results, merges, info):
        if any(merge_condition.latest(results, role.name, head) for role in found):
            continue            # it has a result on this head that the group does not take: a fail the workflow routed
        source = f"head:{head[:12]}"
        if start_stand_role(project, state_dir, s, found[0], source, [], pick, tracker, head=head):
            return True
        item = owner_item(project, state_dir, s, source, found[0].name, "no verdict", "no profile or stand to run the check", [])
        write(state_dir, s, step="owner", expect="pr.merged")
        item_gate.to_owner(state_dir, s, lambda *a, **k: None, {"waiting": [item]},
                           f"the check by {found[0].name} of {head[:9]} cannot be started")
        return False
    return False


def detached_tree(project, tree, head):
    """`tree`: a detached worktree of the project's clone on exactly `head` (made, or moved onto it)."""
    if tree.exists():
        if git(tree, "rev-parse", "HEAD") != head:
            git(tree, "checkout", "-q", "--detach", head)
    else:
        tree.parent.mkdir(exist_ok=True)
        git(project.repo, "worktree", "add", "-q", "--detach", str(tree), head)
    return tree


def route_refused_reset(project, state_dir, s, head):
    """A reset review of the PR's current head that ended with a negative verdict of its role follows that role's
    route (`no_go -> worker`) with its findings, once: the task becomes the run's `route_wait` and `follow_route`
    reads its result. A role that waits on its own (`trigger = event`) already has that. True when it was set."""
    graph = graph_of(project)
    for entry in (s.get("resets") or {}).values():
        task, found = entry.get("task"), graph.roles.get(entry.get("role"))
        if not task or found is None or task in (s.get("routed") or []):
            continue
        shown = board_task(task)
        if shown["task"]["status"] != "done":
            continue
        meta = (completion(shown) or {}).get("metadata") or {}
        said = meta.get("verdict")
        if not isinstance(said, str) or found.effect(said) != "negative" or (meta.get("head") or entry.get("to")) != head:
            continue
        write(state_dir, s, route_wait={"role": found.name, "task": task, "source": task, "origin": task,
                                        "findings": None})
        return True
    return False


def ordered(github, own):
    """GitHub's results and the run's own in the order they happened (`at`: GitHub's review time against the board's
    run time), so the latest result of a role decides: a sync review's old no_go does not cover a later GitHub
    approval. A GitHub result with no time sorts first, as the results of the reviews did before they had one."""
    return sorted([*github, *own], key=lambda r: r["at"] or "")


def run_condition(project, state_dir, s, info, flow, board=None, pick=None, tracker=None):
    """Whether the run's own results meet `requires` for the PR head. Under `approver = github` the reviewer's results
    are GitHub's reviews (`github_results`), under `run` the run's review tasks; every other role's results are the
    run's. A head the approval does not reach gets its `on_reset` once, when an earlier head had the approval."""
    try:
        stored = load(state_dir, s["id"], project)
    except KanbanError:
        stored = {}
    s.update({key: stored[key] for key in ("decisions", "base_merges", "resets") if key in stored})
    reviewer = run_roles(project)[1].name
    results = board_results(s, board, reviewer, graph_of(project), state_dir)
    head = info.get("headRefOid")
    if results is None or not head:
        return False
    if flow.approver == "github":
        # the reviewer's own review tasks do not approve under GitHub's approval, but the attempt a reset made does
        results = ordered(github_results(info, reviewer, graph_of(project)),
                          [r for r in results if r["role"] != reviewer or r.get("reset") or r.get("sync")])
    if results != s.get("results"):
        write(state_dir, s, results=results)
    merges, base = s.get("base_merges") or [], info.get("baseRefName")
    if merge_condition.holds(flow, results, merges, head, base):
        return True
    previous = None if stand_gaps(project, flow, results, merges, info) \
        else merge_condition.approved_before(flow, results, merges, head, base)
    if previous:
        reset_review(project, state_dir, s, flow, previous, head, info.get("number"), pick)
    chase_stand_role(project, state_dir, s, flow, results, merges, info, pick, tracker)
    return False


def pr_approved(project, state_dir, s, info, flow, board=None, pick=None, tracker=None):
    """The PR meets the project's `merge.requires`: its roles' results on the head, the reviewer's from GitHub's reviews
    (`merge.approver = github`) or from the run's own review (`run`, for a PR opened from the owner's account, whose
    author cannot approve it on GitHub). GitHub's rejection holds under both."""
    return not github_rejected(info) and run_condition(project, state_dir, s, info, flow, board, pick, tracker)


def offer_merge(project, state_dir, s, info, notify, gate, merge, latest, board=None, reread=None, pick=None,
                tracker=None):
    """A PR of ours that GitHub would merge now (approved by `pr_approved`, checks and protection green, not a draft) and that sits
    on the release branch (the bottom of its stack): merged on the owner's Yes, or at once when merges are
    set to auto. The Yes holds for that head only. `reread()` is the PR as the forge shows it now: a head that moved while
    the Yes was awaited is not merged, the approval is judged again for the new one (`merge.after_push`). Returns True
    when it merged the PR (the caller then records the merge)."""
    base = info.get("baseRefName") or ""
    flow = merge_condition.effective(project)
    if info.get("isDraft") or info.get("mergeStateStatus") != "CLEAN" or base != latest \
            or not pr_approved(project, state_dir, s, info, flow, board, pick, tracker):
        return
    if not item_gate.clear(item_gate.merge_blockers(project, state_dir, s)):
        return          # an item of the PR or of its run is open, unconfirmed, waiting or unreadable: nothing is merged
    sha = info["headRefOid"]
    verdict = gate(project.name, "merge", f"{info['number']}@{sha}", title=f"Merge PR #{info['number']}?",
                   question=f"{s['ref']} «{s['title']}»: approved, checks green, base {base}. Yes merges it "
                            "(a merge commit, this head only).", link=pr_url(s), **({"mode": flow.mode} if flow.mode_set else {}))
    if verdict != "go":
        return
    if reread is not None:
        now = reread()
        if now.get("headRefOid") != sha:
            pr_approved(project, state_dir, s, now, flow, board, pick, tracker)        # `after_push` for the head that replaced it
            return
    write(state_dir, s, step="merging", expect="pr.merged")
    merge(project.repo, info["number"], sha)
    notify(say("pr_merged", ref=s["ref"], title=s["title"], number=info["number"], base=base))
    return True


def sweep(projects, state_dir_of, tracker_for, notify, open_pr=gh_open_pr, pr_view=gh_pr_view, gate=no_gate,
          post=None, merge=gh_merge, latest_release=latest_of, is_ancestor=git_is_ancestor, retarget=gh_retarget,
          qa=None, wake=None, wake_stopped=None, pick=None, stop=None, fast_forward=clone_sync.fast_forward, workers=1,
          schedule=None, queue=(), entry_closed=None, drop_entry=None, enqueue=None, queue_entries=None, place=None):
    """Delivers every run of every project whose board task is done and moves the card of a merged PR; returns
    `{run: phase}` of what changed. Appends a `reconcile.subject` event for each run and dispatches the inbox
    (run_events.py): each run is handled by one dispatcher at a time, `workers` runs at once. `wake(run)` calls the
    orchestrator for a fix run with threads left to the owner, once per verified head (a failed call is tried again
    by the next sweep). `stop()` is asked after each event that was handled; when true the sweep returns at once with
    what it changed so far (the tick stops delivering with code a merge has replaced). `fast_forward(repo, branch)`
    brings the project's clone level with the remote after a verified merge into the target
    (`clone_sync.fast_forward`). A `queue` entry (controls.json) of a project gets a `reconcile.subject` too:
    `entry_closed(project, entry)` says whether the card of a queued card entry is closed, and `drop_entry(entry)` takes
    such an entry out of the queue; `enqueue(project, kind, ref)` adds an entry to it (the action `enqueue` of a reaction) and
    `queue_entries(project name)` reads the project's entries (the action `dequeue` of a `card.closed` event of the poll)."""
    from . import run_events
    return run_events.sweep(projects, state_dir_of, tracker_for, notify, workers=workers, stop=stop, schedule=schedule, queue=queue, open_pr=open_pr,
                            pr_view=pr_view, gate=gate, post=post, merge=merge, latest_release=latest_release,
                            is_ancestor=is_ancestor, retarget=retarget, qa=qa, wake=wake, wake_stopped=wake_stopped,
                            pick=pick, fast_forward=fast_forward, entry_closed=entry_closed,
                            drop_entry=drop_entry, enqueue=enqueue, queue_entries=queue_entries, place=place)
