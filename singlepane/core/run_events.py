"""The handlers of the events of a run (Annex T of issue #23) and the triggers that feed them.

`kanban_run.sweep` used to walk every run and handle it in one function. The handling is split by event:

- `board.task_done`: the run's delivery (`kanban_run.deliver`: verify, push, PR, local merge) when its phase is one of
  the delivery phases; in any other phase the event is recorded on the run and changes nothing.
- `run.resume`: what a waiting run does by itself (items resume, the orchestrator's wake, publishing the owner's
  decisions, the checkpoint of a group, the watch of an open PR) and the delivery of a run whose board task is done.
- `reconcile.subject`: reads the run's board task and emits the event that differs (`board.task_done`) or
  `run.resume` for a run that waits in a resumable phase. It acts on nothing itself.

Triggers (the tick, `kanban sweep`, `kanban deliver`, the board hook) append events and dispatch them
(`events.dispatch`): one handler per lock key at a time.

What an event does is the project's `[[reactions]]` (core/reactions.py, the shipped preset `default`): a handler finds
the run, follows the route of a verdict where there is one (`board.task_done`), then evaluates the rows for the event and
runs the first matching row's actions. This module binds the predicates and the actions of the rows to the bodies below
(`Context` is what a row sees); an event no row matches is recorded on the run and changes nothing. A failure of an
action raises, so the inbox retries the event.
"""
import json
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

from . import alarms, events, item_gate, kanban_run, language, orphans, projection, reactions, run_end, run_steps, status_journal, versions
from .handoff import HandoffError
from .items import Store
from ..settings import config
from .language import say
from ..adapters.github.git_tools import TargetError

DELIVER_PHASES = ("RUNNING", "VERIFY_FIX", "ITEMS_OPEN", "STATUS_PENDING")
ENDED = run_steps.ENDED
UNREACHABLE = (OSError, subprocess.SubprocessError, ValueError, KeyError, kanban_run.KanbanError)
OPEN_PHASES = ("PR_OPEN", "PUBLISHED")      # the phases of a run that follows an open pull request
# The kinds a row can react to besides the three with a handler of their own: recorded when no row matches.
REACTED = ("pr.opened", "pr.head_moved", "pr.merged", "pr.closed", "pr.review_activity", "card.closed", "card.deleted")
# What a queue entry names, by its kind (queue_rule.KIND_NAMES): the card whose closing takes it out of the queue
# (`number` of an entry of the owner's queue, `ref` of one of the store's), and the reference of an entry the action
# `enqueue` adds, from the event: a PR for the kinds of pull requests, the card of the run for a card.
CARD_OF = {"card": lambda entry: entry.get("number", entry.get("ref"))}
REF_OF = {kind: (lambda context: context.data.get("number") if context.event.startswith("pr.") else None)
          for kind in ("pr_fix", "comment_reply", "colleague_review")}
REF_OF["card"] = lambda context: (context.data.get("number") if context.event.startswith("card.")
                                  else kanban_run.card_number(context.s) if context.s else None)


def now_text():
    return datetime.now(timezone.utc).isoformat()


class Handlers:
    """The handlers of `board.task_done`, `run.resume` and `reconcile.subject` over the collaborators of a delivery
    (the same ones `kanban_run.sweep` takes; a collaborator left `None` is looked up in `kanban_run` when it is
    used). `changed` collects `{run: phase}` of what the handlers moved."""

    def __init__(self, projects, state_dir_of, tracker_for, notify, *, open_pr=None, pr_view=None, gate=None, post=None,
                 merge=None, latest_release=None, is_ancestor=None, retarget=None, qa=None, wake=None,
                 wake_stopped=None, pick=None, fast_forward=None, manual=False, entry_closed=None, drop_entry=None,
                 enqueue=None, queue_entries=None, place=None, update=None):
        self.projects = {project.name: project for project in projects}
        self.state_dir_of, self.tracker_for, self.told = state_dir_of, tracker_for, notify
        self.collaborators = dict(open_pr=open_pr, pr_view=pr_view, gate=gate, post=post, merge=merge,
                                  latest_release=latest_release, is_ancestor=is_ancestor, retarget=retarget,
                                  fast_forward=fast_forward, place=place, update=update)
        self.qa, self.wake, self.wake_stopped = qa, wake, wake_stopped
        self.entry_closed, self.drop_entry, self.enqueue = entry_closed, drop_entry, enqueue
        self.queue_entries = queue_entries      # `queue_entries(project name)`: the queue entries of the project
        self.pick = pick
        self.manual = manual       # a manual delivery: `kanban_run.deliver` asks for the release itself
        self.changed = {}
        self.releases = {}

    def use(self, name):
        found = self.collaborators[name]
        if found is not None:
            return found
        return {"open_pr": lambda: kanban_run.gh_open_pr, "pr_view": lambda: kanban_run.gh_pr_view,
                "gate": lambda: kanban_run.no_gate, "post": lambda: None, "merge": lambda: kanban_run.gh_merge,
                "latest_release": lambda: kanban_run.latest_of, "is_ancestor": lambda: kanban_run.git_is_ancestor,
                "retarget": lambda: kanban_run.gh_retarget,
                "fast_forward": lambda: kanban_run.clone_sync.fast_forward, "place": lambda: None,
                "update": lambda: self.install_next}[name]()

    def table(self):
        return {kind: self.then_hand_back(handler) for kind, handler in
                {"board.task_done": self.board_task_done, "run.resume": self.run_resume,
                 "reconcile.subject": self.reconcile_subject,
                 **{kind: self.reacted for kind in REACTED}}.items()}

    def context(self, record):
        """What the rows of the event see: the project, its run (None when the event has none) and the collaborators;
        None when the project is not this machine's."""
        project = self.projects.get(record["project"])
        if project is None:
            return None
        state_dir = self.state_dir_of(project.repo)
        run_id = self.run_of(state_dir, record)
        run = kanban_run.load(state_dir, run_id, project) if run_id else None
        notify = language.localized(self.told, language.settings_of(project)["owner"], project)
        return Context(self, record, project, state_dir, notify, run)

    def run_of(self, state_dir, record):
        """The id of the run an event is about: the one it names. A PR event names none (the forge's poll knows no
        run), so it is the run that holds the PR: one that is not over before one that is, the last of them in file
        order. None when there is no run."""
        named = record.get("run")
        if named:
            return named if (kanban_run.runs_dir(state_dir) / f"{named}.json").exists() else None
        number = (record.get("data") or {}).get("number")
        if not record["kind"].startswith("pr.") or number is None:
            return None
        holding = []
        for path in kanban_run.run_files(state_dir):
            other = json.loads(path.read_text())
            if events._pr_number(other) == number:
                holding.append((other.get("phase") not in run_steps.OVER, len(holding), other.get("id") or path.stem))
        return max(holding)[2] if holding else None

    def react(self, record, event=None):
        """The first row of the project's reactions for `event` (the record's kind unless a row of another event is
        asked for) that matches the run's phase and predicates runs its actions; no row: the event is recorded on the
        run. Whatever an action raises is the event's."""
        context = self.context(record)
        if context is None:
            return
        context.event = event or record["kind"]
        row = reactions.match(context.project.workflow.reactions, context.event, context.phase, context)
        if row is None:
            if context.s is not None:
                self.ignore(context.project, context.state_dir, context.s, record)
            return
        if context.event == "reconcile.subject":
            row = without_status(row)       # the status a run that ended owes its card: `end_card`, after the handler
            if not row.do:
                return
            ended = context.s is not None and context.phase in ENDED
            if ended and context.s.get("end_row_ran") == context.phase:
                return                  # a retry of the status that is still owed: the other actions ran once
            reactions.run(row, context)
            if ended:
                status_journal.save(context.state_dir, context.s, end_row_ran=context.phase)
            return
        reactions.run(row, context)

    def reacted(self, record):
        """The kinds with no handler of their own: only their rows."""
        self.react(record)

    def then_hand_back(self, handler):
        """`handler`, then the card of the event's run that ended without a merge gets its status of the claim back."""
        def handled(record):
            handler(record)
            found = self.start(record)
            if found is not None:
                run_steps.sync_title(found[1], found[3])
                self.hand_back(*found[:2], found[3])
                self.settle_end(*found[:2], found[3])
        return handled

    def settle_end(self, project, state_dir, s):
        """What a run that ended still owes the worktree: the stages of its end (`run_end.step`), and a cleanup of a
        deleted card's run that waited for them. Both go on from what the run records, so any pass may do it."""
        s = kanban_run.load(state_dir, s["id"], project)
        if orphans.continuing(s):
            orphans.settle(project, state_dir, s, self.pick)
        elif run_end.pending(s):
            run_end.step(project, state_dir, s, self.pick)

    def hand_back(self, project, state_dir, s):
        """The writes a run still owes its card: the merge's, or the status of the claim of a run that ended without
        a merge. A write that fails stays owed, and the next sweep of the run (`owes`) tries again."""
        if not owes(project, s):
            return
        try:
            tracker = self.tracker_for(project)
            if tracker is None:
                return
            if s.get("status_owed"):
                kanban_run.move(project, tracker, s, s["status_owed"]["event"], state_dir=state_dir)
            else:
                self.end_card(project, s)
        except Exception as error:      # the tracker is not the run's to stop; the next sweep tries again
            alarms.report(f"{s['id']}: the card's status was not written ({error})")

    def end_card(self, project, s):
        """What a run that ended gives its card is the `status(...)` actions of the project's row for the event of its
        end (`reconcile.subject` in the phase the run ended in): only they are repeated while the run owes them, the
        other actions of the row ran once with the event. A row that does not give the status (its predicates do not
        hold now) settles what the run owed."""
        context = self.context({"id": f"end:{s['id']}", "kind": "reconcile.subject", "project": project.name,
                                "run": s["id"], "subject": subject_of(s), "data": {}})
        row = reactions.match(project.workflow.reactions, context.event, context.phase, context)
        if row is not None and restores(row):
            reactions.run(replace(row, do=tuple(call for call in row.do if call.name == "status")), context)
        else:
            status_journal.save(context.state_dir, s, status_restored=True)

    def edit_writers(self, project):
        """What a result's card edits are written with: the project's tracker, the owner's gate and the queue."""
        return dict(tracker=self.tracker_for(project), gate=self.use("gate"), place=self.use("place"))

    def restore_gate(self, project, tracker, s):
        """The owner's gate of a GitHub project's status writes (`tracker_move`) asks before the card is given back."""
        if not projection.applies(project):
            return None
        gate, number = self.use("gate"), kanban_run.card_number(s)

        def permit(status):
            return gate(project.name, projection.ACTION, f"{project.name}/{s['id']}/restored@{status}",
                        title=f"Move #{number} to {status}?",
                        question=f"{s['id']}: the run ended without a merge; moving #{number} back to «{status}». "
                                 "Yes writes it.", link=None)
        return permit

    # ---- what every handler starts with

    def start(self, record):
        """`(project, state_dir, notify, run)` of an event, or None when the event is of no run this machine acts on."""
        project = self.projects.get(record["project"])
        if project is None:
            return None
        state_dir = self.state_dir_of(project.repo)
        run_id = self.run_of(state_dir, record)
        if run_id is None:
            return None
        notify = language.localized(self.told, language.settings_of(project)["owner"], project)
        return project, state_dir, notify, kanban_run.load(state_dir, run_id, project)

    def latest(self, project, notify):
        """The release a PR goes to now, resolved once per pass for the project; `TargetError` (told to the owner
        once, raised for every event, so each one is retried) when there is none. A manual delivery leaves it to
        `kanban_run.deliver`, which asks itself."""
        if self.manual:
            return None
        if project.name not in self.releases:
            try:
                self.releases[project.name] = (None if project.delivery == "local"    # a local base is no release
                                               else self.use("latest_release")(project), None)
            except TargetError as error:
                self.releases[project.name] = (None, error)
                notify(say("no_release", project=project.name, error=error))
        found, error = self.releases[project.name]
        if error is not None:
            raise error
        return found

    def preflight(self, project):
        """False (and the owner told) when the project has no release to deliver to: its runs are not handled."""
        try:
            self.latest(project, language.localized(self.told, language.settings_of(project)["owner"], project))
        except TargetError:
            return False
        return True

    def ignore(self, project, state_dir, s, record):
        """An event the run's phase has no transition for is recorded on the run and changes nothing."""
        seen = [*(s.get("ignored_events") or []), {"id": record["id"], "kind": record["kind"], "phase": s["phase"],
                                                   "at": now_text()}]
        kanban_run.write(state_dir, s, ignored_events=seen[-project.workflow.limits.run_events.ignored_kept:])

    # ---- board.task_done

    def board_task_done(self, record):
        found = self.start(record)
        if found is None:
            return
        project, state_dir, notify, s = found
        if s["phase"] == "PR_OPEN" and (s.get("route_wait") or s.get("route_start")):     # a role the head's reset started finished
            self.watch_pr(project, state_dir, s, self.latest(project, notify), notify)
            return
        if s["phase"] == "MERGED" and s.get("after_merge"):     # a role of `after_merge` (or its route) finished
            self.after_merge_step(project, state_dir, s, notify)
            return
        self.react(record)

    def deliver(self, project, state_dir, s, latest, notify):
        """The run's delivery. Its errors are the event's: they leave it for the retry (backoff, then the owner's item)."""
        phase = kanban_run.deliver(project, state_dir, s["id"], self.tracker_for(project), notify,
                                   open_pr=self.use("open_pr"), post=self.use("post"), gate=self.use("gate"),
                                   latest=latest, is_ancestor=self.use("is_ancestor"), qa=self.qa,
                                   wake_stopped=self.wake_stopped, pick=self.pick, place=self.use("place"))
        if phase != s["phase"]:
            self.changed[s["id"]] = phase
        if phase == "MERGED":           # a local merge: the roles it owes start now
            self.after_merge_step(project, state_dir, s, notify)

    # ---- run.resume

    def run_resume(self, record):
        if self.start(record) is not None:
            self.react(record)

    def resume(self, project, state_dir, s, notify):
        """What a waiting run does by itself (the body of the action `resume`)."""
        latest = self.latest(project, notify)
        if projection.applies(project):
            with events.locked(state_dir / "locks" / f"projection-{project.name}.lock"):
                try:        # a projection that waited for an answer or failed is tried again
                    projection.resume(project, state_dir, self.tracker_for(project), self.use("gate"))
                except Exception as error:
                    alarms.report(f"{project.name}: pending tracker moves not resumed: {error}")
            s = kanban_run.load(state_dir, s["id"], project)
        if s["phase"] in ("PR_OPEN", "PUBLISHED") and kanban_run.pr_url(s):
            self.watch_pr(project, state_dir, s, latest, notify)
        elif s["phase"] == "MERGED" and s.get("after_merge"):
            self.after_merge_step(project, state_dir, s, notify)
        elif s["phase"] == "WAITING_OWNER" and s.get("items_waiting"):
            waiting = s["phase"]
            try:
                phase = item_gate.resume(project, state_dir, s, notify)
            except (kanban_run.KanbanError, subprocess.CalledProcessError, OSError, ValueError) as error:
                alarms.report(f"{s['id']}: items not resumed: {error}")
                return
            if phase and phase != waiting:
                self.changed[s["id"]] = phase
            if phase == "MERGED":       # the owner settled the result of a role of the merged target: the list goes on
                self.after_merge_step(project, state_dir, s, notify)
        elif self.wake and s["phase"] == "WAITING_DECISION" and s.get("kind") == "fix" and s.get("ready") \
                and s.get("woken") != s["ready"] and kanban_run.owner_thread_ids(s):
            try:
                self.wake(s)
            except (OSError, ValueError, KeyError) as error:
                alarms.report(f"orchestrator not woken for {s['id']}: {error}")
            else:
                s["woken"] = s["ready"]
                kanban_run.write(state_dir, s)
        elif s["phase"] == "WAITING_DECISION" and s.get("awaiting") == "publish_fixes":
            phase = kanban_run.publish(project, state_dir, s["id"], notify, post=self.use("post") or kanban_run.gh,
                                       tracker=self.tracker_for(project), gate=self.use("gate"))
            if phase != s["phase"]:
                self.changed[s["id"]] = phase
        elif project.delivery == "local" and s["phase"] == "IN_BATCH" and s.get("checkpoint_proof"):
            from . import local_delivery
            try:
                local_delivery.refresh_checkpoint(project, state_dir, s, self.tracker_for(project),
                                                  language.run_notifier(notify, project, s, self.wake_stopped),
                                                  self.qa)
            except (kanban_run.KanbanError, subprocess.CalledProcessError, HandoffError, OSError) as error:
                notify(say("checkpoint_failed", ref=s["ref"], title=s["title"], error=error))
        elif s["phase"] in DELIVER_PHASES:
            self.deliver(project, state_dir, s, latest, notify)

    def watch_pr(self, project, state_dir, s, latest, notify):
        """An open pull request: its head, the merge offer, and a merged one moving the card (the old sweep's branch)."""
        try:
            info = self.use("pr_view")(project.repo, kanban_run.pr_url(s))
        except (subprocess.CalledProcessError, OSError, ValueError):
            return
        write = kanban_run.write
        if info.get("state") == "OPEN" and not (s.get("route_wait") or s.get("route_start")):
            try:        # a refused review of the head's reset goes the way of its role's route
                kanban_run.route_refused_reset(project, state_dir, s, info.get("headRefOid"))
            except (kanban_run.KanbanError, subprocess.CalledProcessError, OSError, ValueError) as error:
                alarms.report(f"{s['id']}: the result of the review of the reset not read: {error}")
            s = kanban_run.load(state_dir, s["id"], project)
        if info.get("state") == "OPEN" and (s.get("route_wait") or s.get("route_start")):
            # the role the head's reset started: its result follows the workflow (a route, a retry, `on_limit`)
            try:
                waits = kanban_run.follow_route(project, state_dir, s, None, self.pick, notify, head=info.get("headRefOid"),
                                                **self.edit_writers(project))
            except (kanban_run.KanbanError, subprocess.CalledProcessError, OSError, ValueError) as error:
                alarms.report(f"{s['id']}: the result of the role of the reset not followed: {error}")
                return
            s = kanban_run.load(state_dir, s["id"], project)
            if s["phase"] != "PR_OPEN":
                self.changed[s["id"]] = s["phase"]
            if waits:
                return
        if info.get("state") == "OPEN":
            if info.get("headRefOid") and (s.get("pr") or {}).get("head") != info["headRefOid"]:
                write(state_dir, s, pr=kanban_run.with_head(s, info["headRefOid"]))        # a push the run did not make
            if (s.get("step") or {}).get("name") != "merge_wait":
                write(state_dir, s, step="merge_wait", expect="pr.merged")
            merged = False
            try:
                merged = kanban_run.follow_release(project, state_dir, s, info, latest, notify, self.use("is_ancestor"),
                                                   self.use("retarget")) \
                    and kanban_run.offer_merge(project, state_dir, s, info, notify, self.use("gate"),
                                               self.use("merge"), latest,
                                               reread=lambda: self.use("pr_view")(project.repo, kanban_run.pr_url(s)),
                                               pick=self.pick, tracker=self.tracker_for(project))
            except (subprocess.CalledProcessError, OSError) as error:
                notify(say("merge_failed", ref=s["ref"], title=s["title"], error=error))
            if merged:        # our own merge is recorded and followed now, not by a later pass
                self.finish_merge(project, state_dir, s, {**info, "state": "MERGED"}, latest, notify)
            return
        if info.get("state") != "MERGED":
            return
        self.finish_merge(project, state_dir, s, info, latest, notify)

    def finish_merge(self, project, state_dir, s, info, latest, notify, roles=True):
        """A merged PR of the run: the run ends `MERGED`, its card moves and the clone follows. Called right after
        our own merge as well, so the clone does not wait for a later pass to see it. `roles` false leaves the roles
        of `merge.after_merge` to the action `start_role` (and the run's next resume): what the merge owes stays in
        the run."""
        write, move = kanban_run.write, kanban_run.move
        due = kanban_run.after_merge_due(project, s, info.get("baseRefName") or s.get("target"), info.get("headRefOid"))
        owed = {"after_merge": due} if due else {}
        if projection.applies(project) and not info.get("headRefOid") \
                and projection.verified_merge({**info, "headRefOid": "-"}, s, (projection.final_target(s), latest)):
            alarms.report(f"{s['id']}: the merged PR shows no head yet, read again by the next sweep")
            return
        if not projection.applies(project):
            tracker = self.tracker_for(project)
            slug = config.status_event(project.statuses, "merged") if getattr(tracker, "set_status", None) else None
            write(state_dir, s, phase="MERGED", step="run_end",       # the debts with the phase: one write
                  **status_journal.owed_fields(project, "merged", slug), **owed)
            move(project, tracker, s, "merged", state_dir=state_dir)
            self.follow_clone(project, s, info, notify)
        else:
            try:        # stored before the run leaves PR_OPEN, so an interruption is found again by the next sweep
                if projection.verified_merge(info, s, (projection.final_target(s), latest)):
                    move(project, self.tracker_for(project), s, "merged", state_dir=state_dir, gate=self.use("gate"),
                         head=info["headRefOid"], verified=True, strict=True)
                    self.follow_clone(project, s, info, notify)
            except Exception as error:
                alarms.report(f"{s['id']}: the merge was not projected, the run stays open for the next sweep ({error})")
                return
            write(state_dir, s, phase="MERGED", step="run_end", **owed)     # a stacked merge in between moves nothing
        self.changed[s["id"]] = "MERGED"
        if roles:
            self.after_merge_step(project, state_dir, s, notify)

    def after_merge_step(self, project, state_dir, s, notify):
        """The roles of `merge.after_merge` run on the merged target one by one. What the merge owes is in the run
        (`after_merge`), so every pass does the one thing that is due: starts the role that is not started, or follows
        the result of the role (or of the role its route leads to) that is. A failure is told; the next pass repeats."""
        s = kanban_run.load(state_dir, s["id"], project)
        if s["phase"] != "MERGED" or not s.get("after_merge"):
            return
        try:
            if s.get("route_wait") or s.get("route_start"):
                kanban_run.follow_route(project, state_dir, s, None, self.pick, notify, **self.edit_writers(project))
            else:
                kanban_run.start_after_merge(project, state_dir, s, self.pick, notify, self.tracker_for(project))
        except (kanban_run.KanbanError, subprocess.CalledProcessError, OSError, ValueError) as error:
            alarms.report(f"{s['id']}: the roles after the merge not followed: {error}")
            return
        phase = kanban_run.load(state_dir, s["id"], project)["phase"]
        if phase != "MERGED":
            self.changed[s["id"]] = phase

    def follow_clone(self, project, s, info, notify):
        """After a merge into the target: the clone follows the remote, or the owner hears once why it did not."""
        base = info.get("baseRefName") or ""
        if not base or not kanban_run.fnmatch.fnmatchcase(base, project.target):
            return
        try:
            state, why = self.use("fast_forward")(project.repo, base)
        except (OSError, subprocess.SubprocessError) as error:
            state, why = "left", str(error)
        if state == "left":
            notify(say("clone_left", ref=s["ref"], title=s["title"], base=base, why=why))
            return
        try:
            self.use("update")(project)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            notify(say("version_failed", ref=s["ref"], title=s["title"], why=str(error)[-300:]))

    def install_next(self, project):
        """After a merge into the target: when the clone is the one singlepane is installed from, the next version is
        installed beside the running one and switched to when `update.apply` and idleness allow (`core/versions.py`)."""
        versions.after_merge(project.repo, list(self.projects.values()), self.state_dir_of, project.workflow.update.apply)

    # ---- reconcile.subject

    def reconcile_subject(self, record):
        if str(record.get("subject")).startswith("queue:") or self.start(record) is not None:
            self.react(record)

    def sync_run(self, record, project, state_dir, s):
        """Reads the run's board task and emits the events that differ; nothing else (the body of the action `sync`)."""
        generation = record["data"].get("generation")
        emit = lambda kind, subject, **data: events.append(state_dir, events.event(
            "reconcile", kind, project.name, subject, {**data, "generation": generation}, run=s["id"]))
        if s["phase"] in ENDED:
            return                      # a write it still owes is made by `hand_back`, after this handler
        if s["phase"] == "MERGED":      # a finished run: only a projection or a check after its merge that still waits is resumed
            if pending_projection(project, state_dir, s) or s.get("after_merge"):
                emit("run.resume", subject_of(s))
            return
        if s["phase"] in DELIVER_PHASES and s.get("tasks"):
            task = s["tasks"][-1]
            if s["phase"] != "STATUS_PENDING":
                try:
                    status = kanban_run.board_task(task)["task"]["status"]
                except UNREACHABLE:
                    return          # an unreachable source emits nothing; the run is unchanged
                if status != "done":
                    emit("run.resume", subject_of(s))
                    return
            emit("board.task_done", f"board:{task}", task=task)
            return
        emit("run.resume", subject_of(s))

    def queue_entry(self, context):
        """A queued card entry has no run: the tracker says whether its card is closed, and then the row of `card.closed`
        decides what happens to the entry (`dequeue` takes it out of the queue; the planning pass of the tick starts what is
        ready from the entries that stay)."""
        entry = context.entry or {}
        number = CARD_OF.get(entry.get("kind"), lambda queued: None)(entry)
        if number is None:
            return              # only the kinds that name one card have a card that can be closed
        if self.entry_closed is None:
            raise reactions.ReactionError("card.closed: no way to read whether the card of a queue entry is closed")
        try:
            closed = self.entry_closed(context.project, {**entry, "number": number})
        except UNREACHABLE:
            return              # an unreachable source changes nothing; the next reconcile reads it again
        if closed:
            self.react(context.record, "card.closed")


# ─── what the rows see, and the bodies bound to their names ──────────────────

@dataclass
class Context:
    """The event a row is evaluated for: the handlers (collaborators), the record, the project, the run (None when the event
    has none) and `event`, the kind whose rows are read (the record's, unless a handler asks for another event's)."""
    handlers: Any
    record: dict
    project: Any
    state_dir: Any
    notify: Any
    s: Any = None
    event: str = None
    _info: Any = field(default=None, repr=False)

    def __post_init__(self):
        self.event = self.event or self.record["kind"]

    @property
    def phase(self):
        return self.s["phase"] if self.s else None

    @property
    def data(self):
        return self.record.get("data") or {}

    @property
    def entry(self):
        return self.data.get("entry")

    def latest(self):
        return self.handlers.latest(self.project, self.notify)

    @property
    def tracker(self):
        return self.handlers.tracker_for(self.project)

    @property
    def setter(self):
        """How a restore writes the card of this run's project (see `restoring_setter`)."""
        return restoring_setter(self.project, self.tracker, self.s)

    @property
    def permit(self):
        return self.handlers.restore_gate(self.project, self.tracker, self.s)

    def info(self):
        """The run's PR as the forge shows it now, or None (no run, no PR). A forge that does not answer is no answer
        about the PR: it raises, so the event is retried and nothing is decided from a guess."""
        if self._info is None and self.s is not None and kanban_run.pr_url(self.s):
            try:
                self._info = self.handlers.use("pr_view")(self.project.repo, kanban_run.pr_url(self.s))
            except (subprocess.CalledProcessError, OSError, ValueError) as error:
                raise kanban_run.KanbanError(f"{self.s['id']}: the pull request is not readable: {error}") from None
        return self._info


def is_merged(context):
    return (context.info() or {}).get("state") == "MERGED"


def is_merge_final(context):
    """Merged by the run itself into where it was going: for a GitHub projection the forge's merge must be a verified one
    (a merge into another PR's branch of a stack owes the next one)."""
    if not is_merged(context):
        return False
    return not projection.applies(context.project) or projection.verified_merge(
        context.info(), context.s, (projection.final_target(context.s), context.latest()))


def base_equals_head(context):
    info = context.info() or {}
    base, head = info.get("baseRefName"), info.get("headRefOid")
    if not base or not head:
        return False
    try:
        return kanban_run.git(context.project.repo, "rev-parse", "--verify", f"origin/{base}") == head
    except (subprocess.CalledProcessError, OSError):
        return False


def held_prs(context):
    """The PR numbers the runs of the event's card hold."""
    card = (context.s or {}).get("card")
    held = set()
    for path in kanban_run.run_files(context.state_dir) if card is not None else ():
        other = json.loads(path.read_text())
        if other.get("card") == card:
            held.update(number for number in ((other.get("pr") or {}).get("number"), other.get("pr_number"))
                        if number is not None)
    return held


def card_has_new_pr(context):
    return context.data.get("number") not in held_prs(context)


def unanswered_threads(context, least):
    return (context.data.get("unanswered") or 0) >= least


def live_run(context, kind):
    """A run of `kind` for the event's card is not over."""
    s = context.s
    if s is None:
        return False
    for path in kanban_run.run_files(context.state_dir):
        other = json.loads(path.read_text())
        if other.get("card") == s.get("card") and (other.get("kind") or "card") == kind \
                and other.get("phase") not in run_steps.OVER:
            return True
    return False


def do_deliver(context):
    context.handlers.deliver(context.project, context.state_dir, context.s, context.latest(), context.notify)


def do_record(context):
    if context.s is not None:
        context.handlers.ignore(context.project, context.state_dir, context.s, context.record)


def do_resume(context):
    context.handlers.resume(context.project, context.state_dir, context.s, context.notify)


def do_sync(context):
    if str(context.record.get("subject")).startswith("queue:"):
        context.handlers.queue_entry(context)
    elif context.s is not None:
        context.handlers.sync_run(context.record, context.project, context.state_dir, context.s)


def do_follow_pr(context):
    """The run's PR has an outcome: a merged one ends the run `MERGED` and moves its card (`finish_merge`). An open PR has
    no outcome yet, and what else a pass over it does (retarget, the merge offer, the roles after the merge) is the
    action of its own."""
    s = context.s
    info = context.info() if s is not None and s["phase"] in OPEN_PHASES else None
    if info and info.get("state") == "MERGED":
        context.handlers.finish_merge(context.project, context.state_dir, s, info, context.latest(), context.notify,
                                      roles=False)


def do_decline(context):
    s = context.s
    if s is not None and s["phase"] in OPEN_PHASES:
        kanban_run.write(context.state_dir, s, phase="DECLINED", step="run_end")
        context.handlers.changed[s["id"]] = "DECLINED"


def do_retarget(context):
    info = context.info()
    if info and info.get("state") == "OPEN":
        kanban_run.retarget_release(context.project, context.s, info, context.latest(), context.notify,
                                    context.handlers.use("is_ancestor"), context.handlers.use("retarget"))


def do_cleanup(context):
    s = context.s
    if s is not None and s["phase"] in run_steps.OVER and s.get("worktree") and Path(s["worktree"]).exists():
        kanban_run.discard_worktree(context.project.repo, s["worktree"])


def do_orphans(context):
    number = context.data.get("number")
    if number is not None:
        orphans.card_deleted(context.project, context.state_dir, number, context.handlers.pick)


def do_enqueue(context, kind):
    """Adds an entry of `kind` for what the event is about to the queue (kept until it starts or is dropped, see
    `queue_store.Store.sync`). A kind with no reference in the event (an epic) is a row that cannot run."""
    if context.handlers.enqueue is None:
        raise reactions.ReactionError("enqueue: no queue to add to")
    ref = REF_OF.get(kind, lambda _: None)(context)
    if ref is None:
        raise reactions.ReactionError(f"enqueue({kind}): the event {context.event} names nothing to queue as {kind}")
    context.handlers.enqueue(context.project, kind, ref)


def queued_cards(context):
    """The entries of the queue of the card a `card.*` event is about (the owner's and the store's), none when it is not
    queued."""
    number = context.data.get("number") if context.event.startswith("card.") else None
    if number is None:
        return []
    if context.handlers.queue_entries is None:
        raise reactions.ReactionError("dequeue: the queue cannot be read")
    return [entry for entry in context.handlers.queue_entries(context.project.name)
            if entry.get("project") == context.project.name
            and CARD_OF.get(entry.get("kind"), lambda e: None)(entry) == number]


def do_dequeue(context):
    entries = [context.entry] if context.entry else queued_cards(context)
    if not entries:
        return                  # nothing of the subject is queued
    if context.handlers.drop_entry is None:
        raise reactions.ReactionError("dequeue: no queue to drop from")
    for entry in entries:
        context.handlers.drop_entry(entry)


def do_start_role(context, role):
    s = context.s
    due = (s or {}).get("after_merge")
    roles = list(context.project.workflow.merge.after_merge)
    if due and due["index"] < len(roles) and roles[due["index"]] == role:
        kanban_run.start_after_merge(context.project, context.state_dir, s, context.handlers.pick, context.notify)


for _name, _body in (("merged", is_merged), ("merge_final", is_merge_final), ("card_has_new_pr", card_has_new_pr),
                     ("base_equals_head", base_equals_head), ("unanswered_threads", unanswered_threads),
                     ("live_run", live_run)):
    reactions.bind_predicate(_name, _body)
for _name, _body in (("deliver", do_deliver), ("record", do_record), ("resume", do_resume), ("sync", do_sync),
                     ("follow_pr", do_follow_pr), ("decline", do_decline), ("retarget", do_retarget),
                     ("cleanup", do_cleanup), ("orphans", do_orphans), ("enqueue", do_enqueue), ("dequeue", do_dequeue),
                     ("start_role", do_start_role)):
    reactions.bind_action(_name, _body)


def restores(row):
    """Whether the row gives the card its status of the claim back."""
    return any(call.name == "status" and call.args == ("restore_intent",) for call in row.do)


def without_status(row):
    return replace(row, do=tuple(call for call in row.do if call.name != "status")) if any(
        call.name == "status" for call in row.do) else row


def owes(project, s):
    """Whether the run still owes its card a status write (see `Handlers.hand_back`): the merge's, or the status of the
    claim of a run that ended, when the project has a row of `reconcile.subject` for the phase it ended in that gives
    it back."""
    phase = s.get("phase")
    return bool(s.get("status_owed")) or status_journal.owes_restore(project, s, phase in ENDED) and any(
        row.event == "reconcile.subject" and row.matches_phase(phase) and restores(row)
        for row in project.workflow.reactions)


def restoring_setter(project, tracker, s):
    """How a local delivery gives the card back: the executor's claim is released into the status of the claim."""
    if project.delivery != "local":
        return None
    from . import handoff, local_delivery
    port = handoff.build(tracker, project)
    settle = getattr(port, "settle", None)
    if settle is None:
        return None
    number, executor = kanban_run.card_number(s), s.get("executor") or local_delivery.executor_of(s["id"])
    return lambda status: settle(number, status, executor)


def subject_of(s):
    return f"card:{s['card']}" if s.get("card") is not None else f"run:{s['id']}"


def pending_projection(project, state_dir, s):
    if not projection.applies(project) or s.get("card") is None:
        return False
    for path in sorted(projection.folder(state_dir).glob("*.json")):
        record = json.loads(path.read_text())
        if record.get("state") == projection.PENDING and record.get("issue") == s["card"]:
            return True
    return False


# ─── triggers ────────────────────────────────────────────────────────────────

def deliver_event(project, s):
    """The event of a manual `kanban deliver`: each call is its own event."""
    task = (s.get("tasks") or [None])[-1]
    return events.event("cli", "board.task_done", project.name, f"board:{task}",
                        {"task": task, "by": "deliver", "nonce": uuid.uuid4().hex}, run=s["id"])


def queue_subject(entry):
    """`queue:<kind>:<what it names>`: the number of a card, the name of an epic, the `ref` of an entry of the store."""
    named = next((entry[key] for key in ("number", "name", "ref") if entry.get(key) is not None), "")
    return f"queue:{entry.get('kind')}:{named}"


def enqueue_reconcile(projects, state_dir_of, generation=None, queue=()):
    """A `reconcile.subject` for every run of `projects` that is not over and for every `queue` entry (a controls queue
    entry of one of the projects: it has no run); returns the ones appended. A new `generation` makes each of them a new
    event, so a second reconcile checks the same subject again."""
    generation = generation or now_text()
    appended = []
    for project in projects:
        state_dir = state_dir_of(project.repo)
        for entry in queue:
            if entry["project"] == project.name:
                record = events.event("reconcile", "reconcile.subject", project.name, queue_subject(entry),
                                      {"generation": generation, "entry": entry})
                if events.append(state_dir, record):
                    appended.append(record)
        for path in kanban_run.run_files(state_dir):
            s = json.loads(path.read_text())
            if s.get("phase") in ENDED and not owes(project, s) and not run_steps.owes_title(s) and not run_end.pending(s):
                continue
            record = events.event("reconcile", "reconcile.subject", project.name, subject_of(s),
                                  {"generation": generation}, run=s.get("id") or path.stem)
            if events.append(state_dir, record):
                appended.append(record)
    return appended


def event_item_id(record):
    return f"event:{record['id']}"


def open_owner_item(project, state_dir, record, error, attempts):
    """The owner's item of an event that was given up: an open item of its run naming the event, the error and what to
    do. An event of no run has no item (the owner is told by message). True when the item was written."""
    run = record.get("run")
    if not run or not (kanban_run.runs_dir(state_dir) / f"{run}.json").exists():
        return False
    subject = f"run:{run}"
    text = language.render(say("event_item", id=record["id"], kind=record["kind"], error=error, attempts=attempts),
                           language.settings_of(project)["owner"])
    Store(state_dir).collect(subject, [dict(id=event_item_id(record), subject=subject, source="event",
                                            ref=f"event:{record['id']}", thread=None, author="singlepane", text=str(text),
                                            created_at=now_text())])
    return True


def close_owner_item(state_dir, record):
    """A given-up event that `events run` handled closes its item; the harness's own word is the evidence."""
    run = record.get("run")
    store = Store(state_dir)
    try:
        data = store.read(f"run:{run}")
    except (KeyError, ValueError):
        return
    if any(i["id"] == event_item_id(record) and i["status"] == "open" for i in data["items"]):
        store.mark(f"run:{run}", event_item_id(record), "done",
                   f"event {record['id']} handled by `events run` after the cause was fixed", by="action:events")


QUEUE_KINDS = ("slot.free", "queue.changed")


def queue_table(fill):
    """The handlers of the queue's events: a freed slot (`slot.free`) and a changed queue (`queue.changed`) both ask the
    queue rule what starts (`fill(record)`, queue_dispatch.Filler.fill)."""
    return {kind: fill for kind in QUEUE_KINDS}


def queue_event(kind, project, generation):
    """A `slot.free` or `queue.changed` event of one project; a new `generation` makes it a new event."""
    return events.event("queue", kind, project, "queue", {"generation": generation})


def dispatch(projects, state_dir_of, table, notify, *, workers=1, now=None, stop=None, schedule=None, only=None,
             retry_given_up=False, wait=True, kinds=None, holding=None):
    """Dispatches the inbox of the projects' state dirs until a pass handles nothing (the events a handler emits are
    handled by the next pass). `only(key)`: whether the lock key may run (the others are left for their own dispatcher).
    An event that fails `max_failures` times (the project's) is told to the owner and gets an open item on its run; `retry_given_up` (the
    explicit `events run`) tries such events again and closes the item of one that works. `wait` false leaves the lock key
    another process holds for a later pass instead of waiting for it, and `kinds` leaves the events of other kinds in the
    inbox and `holding` locks a key (`events.dispatch`). The queue's events stay in the inbox unless `table` handles them: only a dispatch that
    knows what to start may take them."""
    dirs = [state_dir_of(project.repo) for project in projects]
    by_name = {project.name: project for project in projects}
    events_limits = {str(state_dir_of(project.repo)): project.workflow.limits.events for project in projects}

    def give_up(record, error, attempts):
        project = by_name.get(record["project"])
        speak = language.localized(notify, language.settings_of(project)["owner"], project) if project else notify
        speak(say("event_given_up", project=record["project"], id=record["id"], kind=record["kind"], error=error,
                  attempts=attempts))
        if project:
            open_owner_item(project, state_dir_of(project.repo), record, error, attempts)

    def recovered(record):
        project = by_name.get(record["project"])
        if project:
            close_owner_item(state_dir_of(project.repo), record)
    handled = []
    stopped = []

    def asked(record):
        """`stop()` is about code a handler may have replaced: a reconcile reads and emits, it moves nothing."""
        if record["kind"] != "reconcile.subject" and stop():
            stopped.append(record["id"])
            return True
        return False
    for _ in range(5):
        done = events.dispatch(dirs, table, limits_of=lambda state_dir: events_limits[str(state_dir)], workers=workers, now=now, stop=asked if stop is not None else None, give_up=give_up,
                               schedule=schedule, report=alarms.report, only=only, retry_given_up=retry_given_up,
                               recovered=recovered, wait=wait, kinds=kinds, holding=holding,
                               keep=tuple(kind for kind in QUEUE_KINDS if kind not in table))
        handled += done
        if not done or stopped:
            break
    return handled


def deliver(project, state_dir_of, tracker_for, notify, run_id, *, workers=1, now=None, schedule=None, **collaborators):
    """A manual `kanban deliver`: its own `board.task_done` event, dispatched for the run's lock key only. Returns the
    run's phase. A delivery that failed, or that waits behind an earlier event of the run that waits for its retry,
    raises `KanbanError`: the event stays in the inbox and a retry is asked for at the earliest time (`schedule`)."""
    state_dir = state_dir_of(project.repo)
    record = deliver_event(project, kanban_run.load(state_dir, run_id, project))
    events.append(state_dir, record)
    key = events.route(events.rebuild_index(state_dir), record)[0]
    handlers = Handlers([project], state_dir_of, tracker_for, notify, manual=True, **collaborators)
    dispatch([project], state_dir_of, handlers.table(), notify, workers=workers, now=now, schedule=schedule,
             only=lambda found: found == key)
    row = events.retries(state_dir).get(record["id"])
    if row:
        raise kanban_run.KanbanError(row["error"])
    if not events.is_done(state_dir, record["id"]):
        waiting = sorted((row["next_at"], waited) for waited, row in events.retries(state_dir).items()
                         if not row.get("given_up") and row["next_at"] > (now or time.time)())
        raise kanban_run.KanbanError(f"the delivery waits behind event {waiting[0][1] if waiting else '?'}, which waits for "
                                     f"its retry; the event {record['id']} stays in the inbox")
    return kanban_run.load(state_dir, run_id, project)["phase"]


def sweep(projects, state_dir_of, tracker_for, notify, *, workers=1, stop=None, schedule=None, queue=(), **collaborators):
    """What `kanban_run.sweep` does: a `reconcile.subject` for each run of each project and each `queue` entry, then
    everything in the inbox handled; `{run: phase}` of what changed. A lock key another process holds is not waited
    for: its events stay for the next pass, and the other projects go on."""
    handlers = Handlers(projects, state_dir_of, tracker_for, notify, **collaborators)
    enqueue_reconcile([project for project in projects if handlers.preflight(project)], state_dir_of, queue=queue)
    dispatch(projects, state_dir_of, handlers.table(), notify, workers=workers, stop=stop, schedule=schedule, wait=False)
    return handlers.changed
