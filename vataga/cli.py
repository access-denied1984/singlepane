"""The harness command line."""
from . import shipped
import argparse
import dataclasses
import functools
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import vataga
from .core import versions, card_poll, alarms, approvals, board_requeue, pathinstall, weekly_report, blocked_hook, delivery, doctor, controls, controls_migration, handoff, kanban_run, stack_sync, owner_stop, task_history, history_view, discussion, workers, modes, next_cards, planning, queue_adopt, queue_dispatch, queue_intents, queue_place, queue_rule, queue_sources, queue_store, report
from .core import item_collection, language, reconcile, run_events, run_steps, status_journal, test_gate
from .core import events as event_inbox, handover
from .core.language import say
from .accounts import assign, endpoint, usage
from .adapters.github import colleague_reviews, comments_to_me, git_tools, watch
from .client import connect_project, hooks as client_hooks, review_rounds, run_until
from .retro import collect, events, workflow
from .retro.registry import make_store
from .settings import config, names as command_names
from .ports import tracker
from .accounts.governor import pool_verdict


read_pool = usage.read_pool


def pool_status(machine, now):
    rows = []
    for pool in machine.pools.values():
        row = {"pool": pool.name, "client": pool.client, "five_hour": None, "five_hour_resets": None,
               "week": None, "week_resets": None, "state": None}
        try:
            reading = read_pool(pool, now)
        except (usage.UsageError, OSError, ValueError) as error:
            rows.append({**row, "open": False, "reason": f"unreadable: {error}"})
            continue
        if isinstance(reading, endpoint.Reading):      # no windows: the endpoint answers or it does not
            rows.append({**row, "state": "up" if reading.up else "down", "open": reading.up, "reason": reading.reason})
            continue
        five_hour, week = reading
        is_open, reason = pool_verdict(reading, now, machine.limits)
        rows.append({**row, "five_hour": five_hour.used_pct, "week": week.used_pct,
                     "five_hour_resets": five_hour.resets_at and five_hour.resets_at.isoformat(),
                     "week_resets": week.resets_at and week.resets_at.isoformat(),
                     "open": is_open, "reason": reason})
    return rows


def card_status_lines(machine):
    """What `status` says about the tracker statuses of the runs: the changes a human made to a card during a run and
    the writes that raced one (core/status_journal.py), with the owner's question where the run's writes are held."""
    out = []
    for project in machine.projects.values():
        try:
            rows = status_journal.summary(state_dir_of(project.repo))
        except OSError:
            continue
        out += [f"{project.name}/{line}" if not line.startswith(" ") else line for line in status_journal.lines(rows)]
    return out


def run_rows(machine):
    """The current step of every live run of every project of the machine (core/run_steps.py)."""
    out = []
    for project in machine.projects.values():
        try:
            out += run_steps.rows(project.name, state_dir_of(project.repo))
        except (OSError, subprocess.SubprocessError):
            continue
    return out


def print_table(rows):
    def pct(value):
        return "?" if value is None else f"{value}%"

    def at(value):
        return value[5:16].replace("T", " ") if value else "-"

    print(f"{'pool':<18}{'5h':>5}  {'resets':<12}{'week':>6}  {'resets':<12} state")
    for r in rows:
        state = ("open" if r["reason"] == "ok" else f"open {r['reason']}") if r["open"] else f"closed: {r['reason']}"
        if r.get("state"):      # an endpoint pool: up/down in place of the windows
            print(f"{r['pool']:<18}{r['state']:>5}  {'-':<12}{'-':>6}  {'-':<12} {state}")
            continue
        print(f"{r['pool']:<18}{pct(r['five_hour']):>5}  {at(r['five_hour_resets']):<12}{pct(r['week']):>6}  "
              f"{at(r['week_resets']):<12} {state}")


state_dir_of = kanban_run.state_dir_of


def tracker_for(project):
    try:
        return tracker.build(project)
    except tracker.TrackerError as error:
        raise config.ConfigError(str(error)) from error


LINK = re.compile(r"https?://\S+")


def owner_argv(channel, text):
    """The command that delivers an owner message. Channel `desktop` (the work
    laptop) pins it on the owner's corkboard in Hermes, one pin per message text; any other channel is a
    `hermes send` target (e.g. Telegram on a home server). What reaches it is already routed by audience (`notifier`)."""
    if channel != "desktop":
        return ["hermes", "send", "-q", "-t", channel, text]
    argv = ["hermes", "corkboard", "add", " — ".join(line.strip() for line in text.splitlines() if line.strip())]
    link = LINK.search(text)
    if link:
        argv += ["--link", link.group(0).rstrip(".,)»")]
    return argv + ["--dedupe-key", "harness:" + hashlib.sha1(text.encode()).hexdigest()[:16]]


def owner_in(notify, project):
    """`notify` that writes owner messages in the project's owner language."""
    return language.localized(notify, language.settings_of(project)["owner"], project)


def notifier(machine):
    """Sends a message by its audience (`language.audience`, with the project the text was stamped with): `info` is
    printed to stdout, `owner` goes through the machine's owner channel (owner_argv), `orchestrator` goes to the owner
    as `ask_hermes` carrying the text. A plain `str` always goes to the owner."""
    owner = language.settings_of(machine)["owner"]

    def project_of(text):
        project = getattr(text, "project", None)
        return getattr(machine, "projects", {}).get(project) if isinstance(project, str) else project

    def notify(text):
        if not getattr(text, "localized", False):
            text = language.render(text, owner)
        where = language.audience(text, project_of(text))
        if where == "info":
            print(f"[info] {text}")
            return
        if isinstance(text, language.Text) and language.AUDIENCE.get(text.key) == "orchestrator":
            text = language.render(say("ask_hermes", text=text, error="", id=text.fields.get("id", "")), owner)
        argv = owner_argv(machine.owner_channel, text) if machine.owner_channel else None
        if not argv:
            print(f"[owner] {text}", file=sys.stderr)
            return
        sent = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        if sent.returncode:
            why = (sent.stderr or sent.stdout).strip()[-200:]
            print(f"harness: owner message not sent ({why}):\n{text}", file=sys.stderr)
            alarms.fallback(text, why)
    return notify


def read_pools(machine, only=None):
    """What each pool of the machine reports, `{pool name: windows or Reading}`; a pool whose limits cannot be read is
    reported and left out (it is not chosen). `only`: the names to read."""
    now, found = datetime.now(timezone.utc), {}
    for name, pool in machine.pools.items():
        if pool.profile and (only is None or name in only):
            try:
                found[name] = read_pool(pool, now)
            except (usage.UsageError, OSError, ValueError) as error:
                alarms.report(f"limits of {name} not read, it is not chosen: {error}")
    return found


def pick_pair(machine, args, project):
    """The writer and the reviewer profiles of a new run of `project`: named on the command line, else the least busy
    pools, related by the `pool_rule` of the project's reviewer role (settings/roles.py)."""
    reviewer = kanban_run.run_roles(project)[1]
    rules = {"reviewer_rule": reviewer.pool_rule}
    usage_of = {} if args.worker and args.reviewer else read_pools(machine)
    return assign.pick_pair(machine.pools, usage_of, datetime.now(timezone.utc), machine.limits,
                            worker=args.worker, reviewer=args.reviewer, other_account=machine.review_other_account,
                            busy=busy_profiles(machine_run_files(machine)),
                            **rules)


def pick_profile(machine, project, named=None):
    """The profile of a run that needs one account (a review of a colleague's PR): the least busy open one as for a
    card, or `named` when that one is open, may work and is below its concurrency (assign.pick_one)."""
    by_profile = {pool.profile: name for name, pool in machine.pools.items() if pool.profile}
    only = {by_profile[named]} if named in by_profile else None
    return assign.pick_one(machine.pools, read_pools(machine, only), datetime.now(timezone.utc), machine.limits,
                           named=named, busy=busy_profiles(machine_run_files(machine)))


def machine_run_files(machine):
    """The run state files of every project of the machine."""
    files = []
    for project in machine.projects.values():
        try:
            files += kanban_run.run_files(state_dir_of(project.repo))
        except (subprocess.CalledProcessError, OSError):     # a project whose repository is gone holds no run
            continue
    return files


def busy_profiles(run_files, board=None):
    """The profile of every task that holds an account now (`kanban_run.held_profiles`)."""
    return kanban_run.held_profiles(run_files, board)


ACTIVE = kanban_run.ACTIVE


def mode_path(machine_path):
    return Path(machine_path).expanduser().parent / "mode.json"


def controls_path_of_mode(mode_file):
    return Path(mode_file).parent / "controls.json"


def controls_path(machine_path):
    return Path(machine_path).expanduser().parent / "controls.json"


CRON_JOBS = {"review_colleagues": "pr-review-colleagues"}   # a job that is a Hermes cron job, by its name
ENTRY_KINDS = {"review_colleagues": "colleague_review"}     # the entry kind that takes a cron job's work over when a project's `[queue] sources` name it
CRON_JOBS_FILE = Path.home() / ".hermes" / "cron" / "jobs.json"     # Hermes' cron jobs: their state, and the review role text until `[colleague_review] role` names a file


def cron_scheduled(job_name):
    """True when Hermes' cron job `job_name` is on its schedule (it may start a run); False when it is paused or not there."""
    try:
        data = json.loads(Path(CRON_JOBS_FILE).read_text())
    except (OSError, ValueError):
        return False
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    job = next((j for j in jobs if isinstance(j, dict) and j.get("name") == job_name), None)
    return bool(job) and job.get("enabled", True) is not False and job.get("state") != "paused"


def cron_state(job_name):
    """`absent` (no such job), `paused`, `scheduled` or `unreadable`, as Hermes' jobs file says now."""
    try:
        data = json.loads(Path(CRON_JOBS_FILE).read_text())
    except (OSError, ValueError):
        return "unreadable"
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    job = next((j for j in jobs if isinstance(j, dict) and j.get("name") == job_name), None)
    if job is None:
        return "absent"
    return "paused" if job.get("state") == "paused" else "scheduled"


def remove_cron(job_name):
    """`hermes cron remove`; False (and a line on stderr) when it did not take."""
    done = subprocess.run(["hermes", "cron", "remove", job_name], capture_output=True, text=True, timeout=60)
    if done.returncode:
        print(f"harness: cron job {job_name} not removed: {(done.stderr or done.stdout).strip()[-200:]}", file=sys.stderr)
    return not done.returncode


def run_queue_adopt(config_path):
    """`queue adopt colleague-reviews`: pause the cron job, read the pause back, name `colleague_review` in the sources,
    remove the job (`queue_adopt.adopt`); 0 when done or done before, 1 when it stopped."""
    job_name = CRON_JOBS["review_colleagues"]
    return queue_adopt.adopt(config_path or config.default_path(), job=job_name, cron_state=lambda: cron_state(job_name),
                             pause=lambda: switch_cron(job_name, False), remove=lambda: remove_cron(job_name),
                             role_of=lambda setting: colleague_reviews.role_text(setting, CRON_JOBS_FILE, config.config_repo()),
                             say=lambda text: print(text, file=sys.stderr if "nothing is changed" in text else sys.stdout))


def switch_cron(job_name, on):
    """`hermes cron resume|pause`; False (and a line on stderr) when it did not take."""
    done = subprocess.run(["hermes", "cron", "resume" if on else "pause", job_name], capture_output=True, text=True, timeout=60)
    if done.returncode:
        print(f"harness: cron job {job_name} not switched: {(done.stderr or done.stdout).strip()[-200:]}", file=sys.stderr)
    return not done.returncode


def cron_wanted(name, path, projects):
    """Whether the cron job of job `name` is to run: some project has the job on and keeps the work with the cron job,
    that is, does not name the job's entry kind (`ENTRY_KINDS`) in its `[queue] sources`. A project that does has the
    entries do that work, and the cron job would do it a second time."""
    if not projects:
        return controls.load(path)["jobs"][name]
    return any(controls.load(path, own)["jobs"][name] and ENTRY_KINDS.get(name) not in projects[own].workflow.queue.sources
               for own in projects)


def pause_taken_over_crons(path, projects):
    """Pauses each cron job that is on its schedule while it is not wanted (`cron_wanted`): the owner switched it off, or
    the entries took its work over. It never resumes one: a job the owner paused by hand stays paused. Returns the
    names of the jobs that are still scheduled although unwanted (the pause did not take)."""
    left = []
    for name, job_name in CRON_JOBS.items():
        if cron_scheduled(job_name) and not cron_wanted(name, path, projects):
            switch_cron(job_name, False)
            if cron_scheduled(job_name):
                left.append(name)
    return left


def run_controls_migrate(config_path):
    """`controls migrate`: prints the report; 0 for a migration or one done before, 1 when the read-back failed (the files
    are put back), 2 for controls the file cannot hold."""
    try:
        report = controls_migration.migrate(config_path or config.default_path(), now=time.time())
    except controls.ControlsError as error:
        print(f"harness: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["status"] == "failed" else 0


def set_controls(path, change, projects=None):
    """Applies the desktop tab's JSON change (`{"queue": [...]}`, `{"jobs": {...}}`, `{"approvals": {...}}`) to the
    controls; a job that is a cron job is resumed or paused with it. A bad change raises ControlsError, writes
    nothing and touches no job."""
    try:
        change = json.loads(change)
    except ValueError as error:
        raise controls.ControlsError(f"not JSON: {error}") from error
    if not isinstance(change, dict) or set(change) - {"queue", "jobs", "approvals", "policy", "skip", "project", "reset", "max_active"}:
        raise controls.ControlsError("a change has queue, jobs, approvals, policy, skip, project, reset or max_active")
    project = change.get("project")
    if project is not None and (not isinstance(project, str) or projects is None or project not in projects):
        raise controls.ControlsError(f"unknown project: {project!r}")
    if project is not None and change.get("queue") is not None:
        raise controls.ControlsError("queue, stopped and skip are not per-project controls")
    store, before, written = None, None, None
    if change.get("queue") is not None:       # the owner's queue lives in the queue store; it is written first, so a store that cannot be used stops the change before any setting is
        try:
            store = queue_intents.of_machine(path)
            _, before, written = queue_intents.save(store, change["queue"], now=time.time())
        except queue_store.QueueError as error:
            raise controls.ControlsError(f"queue not written, nothing changed: {error}") from error
    try:
        out = controls.update(path, jobs=change.get("jobs"), approvals=change.get("approvals"),
                              policy=change.get("policy"), skip=change.get("skip"), project=project, reset=change.get("reset"),
                              max_active=change.get("max_active"))
    except BaseException:
        if store is not None:       # the settings were refused: the queue goes back as it was
            store.restore_intents(before, written)
        raise
    changed_jobs = set((change.get("jobs") or {})) | {field[5:] for field in change.get("reset") or [] if field.startswith("jobs.")}
    for name in changed_jobs:
        if name in CRON_JOBS and cron_state(CRON_JOBS[name]) != "absent":     # an adopted machine has no job: the entries do the work
            switch_cron(CRON_JOBS[name], cron_wanted(name, path, projects))
    return out


def owner_kanban(*args):
    """`hermes kanban` for the owner's own buttons, in safe mode: no plugin pins the owner's stop on the corkboard."""
    env = dict(os.environ, HERMES_SAFE_MODE="1")
    argv = ["hermes", "kanban", *args, *(["--json"] if args[0] in ("list", "show") else [])]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env)
    if done.returncode:
        raise kanban_run.KanbanError(f"hermes kanban {args[0]}: {(done.stderr or done.stdout).strip()[-300:]}")
    return json.loads(done.stdout or "null") if args[0] in ("list", "show") else done.stdout




def active_runs(machine, project=None):
    """Runs of every project of the machine that hold a worker now (cards and PR fixes): an active phase, and its
    board task not ended (blocked, in triage, done or archived frees the slot: `kanban_run.ENDED`)."""
    projects = machine.projects.values() if project is None else (machine.projects[project],)
    runs = [json.loads(path.read_text()) for entry in projects
            for path in kanban_run.run_files(state_dir_of(entry.repo))]
    runs = [s for s in runs if s["phase"] in ACTIVE]
    last = [s["tasks"][-1] for s in runs if s.get("tasks")]
    ended = {shown["task"]["id"] for shown in (kanban_run.board_tasks(last) if last else [])
             if shown["task"].get("status") in kanban_run.ENDED}
    return sum(1 for s in runs if not (s.get("tasks") and s["tasks"][-1] in ended))


def run_mode_command(args, machine, mode_file):
    now = datetime.now().astimezone()
    if args.action == "set":
        current = modes.load(mode_file)
        try:
            new = modes.build(args.kind, max_active=args.max_active, now=now, start=args.start, end=args.end,
                              every_min=args.every, today=args.today, default=modes.effective(current, now))
        except modes.ModeError as error:
            print(f"harness: {error}", file=sys.stderr)
            return 2
        modes.save(mode_file, new)
    mode = modes.load(mode_file)
    active = active_runs(machine)
    last = modes.last_start(mode)
    count, why = modes.allowed(mode, now, active, last)
    owner = language.settings_of(machine)["owner"]
    line = modes.describe(mode, now, active, last, owner)
    if getattr(args, "json", False):
        print(json.dumps({"mode": {k: v for k, v in mode.items() if k != "last_start"},
                          "effective": modes.effective(mode, now), "active": active, "may_start": count, "why": language.render(why, owner),
                          "last_start": mode.get("last_start"), "line": line}, ensure_ascii=False))
    else:
        print(line)
    return 0


def running_tasks(machine, project):
    """The board tasks that work now for the runs of one project: the last task of each run in an active phase whose
    board status is `running`."""
    runs = [json.loads(path.read_text()) for path in kanban_run.run_files(state_dir_of(machine.projects[project].repo))]
    last = [s["tasks"][-1] for s in runs if s["phase"] in ACTIVE and s.get("tasks")]
    return [shown["task"]["id"] for shown in (kanban_run.board_tasks(last) if last else [])
            if shown["task"].get("status") == "running"]


def run_switch(command, machine, machine_path):
    """The owner's Stop and Start. Stop sets `[queue] intake = off` and ends the running runs of each project whose
    `stop.running` is `stop` (single-card stop); Start sets `intake = on`, brings back the work mode a paused one had
    saved and unblocks what the removed Stop all left."""
    mode_file, controls_file = mode_path(machine_path), controls_path(machine_path)
    now = datetime.now().astimezone()
    if command == "stop":
        for name in owner_stop.set_intake(machine_path, "off"):
            print(f"{name}: its own settings keep intake on", file=sys.stderr)
        alive = {}
        for name, project in machine.projects.items():
            if project.workflow.stop.running == "stop":
                workers_limits = project.workflow.limits.workers
                alive.update(owner_stop.end_running(owner_kanban, running_tasks(machine, name), print, workers_limits.grace,
                                                    workers_limits.kill_wait))
        if alive:
            print(f"harness: worker process still alive: {'; '.join(f'{t}: {pids}' for t, pids in alive.items())}", file=sys.stderr)
            return 1
        print("no new cards are taken")
        return 0
    for name in owner_stop.set_intake(machine_path, "on"):
        print(f"{name}: its own settings keep intake off", file=sys.stderr)
    current = modes.load(mode_file)
    in_force = modes.effective(current, now)
    if in_force["kind"] == "pause" and current.get("resume"):      # a pause an earlier Stop saved
        back = current["resume"]
        modes.save(mode_file, modes.build(back["kind"], max_active=back.get("max_active", 2), now=now,
                                          start=back.get("start"), end=back.get("end"), every_min=back.get("every_min")))
    resumed = owner_stop.unblock_leftovers(owner_kanban, controls_file)
    print(f"started; resumed: {' '.join(resumed) or 'nothing'}")
    return 0


def pin_comments(project):
    """The owner's job `comments_to_me` (comments_to_me.py) for one project: the tracker's notifications. The comments
    on GitHub are pinned only by the project's `comment_reply` entries, whether or not it enables them."""
    return comments_to_me.run(tracker.notification_events(project, tracker.build(project)),
                              state_dir_of(project.repo) / "comments-to-me.json", comments_to_me.corkboard_pin,
                              datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), tracker=project.tracker)


SYNC_BUSY = ("PREPARE", "RUNNING", "VERIFY_FIX", "ITEMS_OPEN", "WAITING_DECISION")
REVIEW_DRAFTS = colleague_reviews.DRAFTS


def old_code_projects(projects):
    """The projects the old code serves: not those the engine does (`[repositories.<name>] engine = "new"`, core/handover.py).
    Every place that starts, delivers or writes for a project goes through it."""
    return [project for project in projects if not handover.handed_over(project.name, getattr(project, "repo", None))]


def pr_projects(machine):
    """The projects that deliver through pull requests: only they have PR stacks (a push project has no gh). A
    preview-only project is never acted on."""
    return old_code_projects(project for project in machine.projects.values()
                             if project.delivery == "pr")


def sync_stacks(machine, project, notify):
    """The owner's job `stack_sync` (stack_sync.py) for one project: our open PRs whose base moved on. A branch a
    run works on (review fixes, a merge a worker resolves) is left to that run."""
    state_dir = state_dir_of(project.repo)
    runs = [json.loads(path.read_text()) for path in kanban_run.run_files(state_dir)]
    busy = {s["branch"] for s in runs if s.get("kind") in ("fix", "sync") and s["phase"] in SYNC_BUSY}
    prs = json.loads(subprocess.run(["gh", "pr", "list", "--author", "@me", "--state", "open", "--limit", "100", "--json",
                                     "number,title,url,headRefName,headRefOid,baseRefName,reviewDecision,mergeStateStatus,isDraft"],
                                    cwd=project.repo, check=True, capture_output=True, text=True).stdout)

    def start_task(pr, why, detail):
        worker, reviewer = pick_pair(machine, argparse.Namespace(worker=None, reviewer=None), project)
        kanban_run.sync_pr(project, pr, state_dir, worker=worker, reviewer=reviewer, why=why, detail=detail)
        notify(say("sync_started", number=pr["number"], title=pr["title"], base=pr["baseRefName"],
                   why=say("sync_conflict" if why == "conflict" else "sync_check_fails")))
    notify = owner_in(notify, project)
    return stack_sync.run(prs, stack_sync.RealGit(project, start_task), notify, state_dir / "stack-sync.json", busy=busy)


DOCTOR_LAST = Path.home() / ".hermes" / "harness-doctor-last.json"


def doctor_pass(machine, dry_run, controls_file=None):
    """The live checks (doctor.py) on a real pass, each problem reported to the owner; a dry run (the desktop tab,
    every few seconds) shows the last real pass instead of probing again."""
    if dry_run:
        try:
            return json.loads(DOCTOR_LAST.read_text())
        except (OSError, ValueError):
            return {"problems": [], "stop": False}
    try:
        before = {p["name"]: p["detail"] for p in json.loads(DOCTOR_LAST.read_text())["problems"]}
    except (OSError, ValueError, KeyError):
        before = {}
    result = doctor.run(doctor.checks(machine, controls_file))
    for problem in result["problems"]:          # once per problem: a pass every 15 minutes must not repeat it
        if before.get(problem["name"]) != problem["detail"]:
            alarms.report(f"{problem['name']}: {problem['detail']}")
    for name in sorted(set(before) - {p["name"] for p in result["problems"]}):
        if alarms.sink is not None:
            alarms.sink(language.render(say("doctor_fixed", name=name), language.settings_of(machine)["owner"]))
    DOCTOR_LAST.write_text(json.dumps(result, ensure_ascii=False))
    return result


def run_tracker_command(machine, name, action, as_json):
    """The queue picker's rows (`epics` or `cards`) from the project's planning port."""
    if name not in machine.projects:
        raise config.ConfigError(f"no project {name}; projects: {', '.join(machine.projects)}")
    try:
        port = planning.build_port(machine.projects[name])
    except planning.PortError as error:
        raise config.ConfigError(str(error)) from error
    rows = port.epics() if action == "epics" else port.open_cards()
    print(json.dumps(rows, ensure_ascii=False) if as_json
          else "\n".join(r.get("name") or f"{r['number']} {r['title']}" for r in rows))
    return 0


def run_set_status(machine, name, number, status):
    """Moves a card of the project to a status through the project's tracker (what skills call instead of
    importing the tracker client)."""
    if name not in machine.projects:
        raise config.ConfigError(f"no project {name}; projects: {', '.join(machine.projects)}")
    client = tracker_for(machine.projects[name])
    if not getattr(client, "set_status", None):
        raise config.ConfigError(f"project {name}: its tracker has no set-status")
    try:
        client.set_status(number, status)
    except tracker.TrackerError as error:
        raise config.ConfigError(f"{name} #{number} to {status}: {error}") from error
    return 0


def notify_items(machine, notify):
    from .core.items import Store, now
    seen = set()
    for project in machine.projects.values():
        if project.items['announce'] != 'notify':
            continue
        store = Store(state_dir_of(project.repo))
        speak = owner_in(notify, project)
        if store.directory in seen:
            continue
        seen.add(store.directory)
        for path in store.directory.glob('*.json'):
            subject = path.stem
            with store.locked(subject):
                data = store.read(subject)
                changed = False
                for item in data['items']:
                    for question in item['waiting']:
                        if question.get('answer') is None and not question.get('announced_at'):
                            speak(say("item_waiting", subject=subject, item=item["id"], question=question["question"]))
                            question['announced_at'] = now()
                            changed = True
                if changed:
                    store.write(subject, data)


def run_item_command(args, machine):
    from .core.items import Store
    try:
        stores = {str(state_dir_of(project.repo)): Store(state_dir_of(project.repo))
                  for project in machine.projects.values()}
        subjects = [(store, path.stem) for store in stores.values()
                    for path in store.directory.glob('*.json')]
        if args.subject:
            subjects = [(store, subject) for store, subject in subjects if subject == args.subject]
            if not subjects:
                raise KeyError(f'unknown subject: {args.subject}')
            if len(subjects) > 1 and args.action != 'list':
                raise ValueError(f'ambiguous subject: {args.subject}')
        if args.action == 'list':
            rows = [item for store, subject in subjects for item in store.read(subject)['items']]
            if args.open:
                rows = [item for item in rows if item['status'] == 'open']
            if args.waiting:
                rows = [item for item in rows if any(q.get('answer') is None or
                        (q['kind'] in ('action', 'refusal') and
                         q['answer']['text'].strip().lower() not in ('yes', 'no')) for q in item['waiting'])]
            print(json.dumps(rows, ensure_ascii=False) if args.json else
                  '\n'.join(f"{i['subject']} {i['id']} {i['status']} {i['text']}" for i in rows))
        elif args.action == 'mark':
            if args.by != 'owner' and (not args.by.startswith('session:') or not args.by[8:]):
                raise ValueError('--by must be session:<name>')
            subjects[0][0].mark(args.subject, args.id, args.status.replace('-', '_'), args.detail, args.by)
        else:
            subjects[0][0].answer(args.subject, args.id, args.qid, args.text)
        return 0
    except (KeyError, ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 2


def collect_project_items(project, store):
    runs = [json.loads(path.read_text()) for path in kanban_run.run_files(store.directory.parent)]
    item_collection.collect_runs(store, runs, test_gate.board_db())
    if getattr(project, 'delivery', 'pr') != 'pr':
        return []
    try:
        me = kanban_run.gh('api', 'user', '--jq', '.login', cwd=project.repo).strip()
        slug = kanban_run.gh('repo', 'view', '--json', 'nameWithOwner', '--jq', '.nameWithOwner', cwd=project.repo).strip()
        owner, name = slug.split('/')
        query = functools.partial(item_collection.gh_query, project.repo)
        numbers = item_collection.open_prs(query, slug, me)
    except (subprocess.SubprocessError, item_collection.ReadError, OSError, ValueError) as error:
        for path in store.directory.glob('pr:*.json'):
            subject = path.stem
            before = store.read(subject).get('unreadable', False)
            store.set_unreadable(subject)
            if not before:
                alarms.report(f'{subject} unreadable: {error}')
        raise item_collection.ReadError(f'PR search failed: {error}') from error
    for number in numbers:
        subject = f'pr:{number}'
        try:
            before = store.read(subject).get('unreadable', False)
        except KeyError:
            before = False
        try:
            item_collection.collect_pr(store, number, item_collection.pr_fetch(query, owner, name, number), me,
                                       include_bots=project.items['include_bots'],
                                       resolved_closes=project.items['resolved_closes'])
        except item_collection.ReadError as error:
            if not before:
                alarms.report(f'{subject} unreadable: {error}')
    return numbers


FIX_ERRORS = (subprocess.SubprocessError, kanban_run.KanbanError, item_collection.ReadError, OSError, ValueError)


def pr_fix_projects(machine, project=None):
    """The projects whose PRs get fix runs: the ones that deliver by pull request, and the acting ones that have no PRs
    (their items come from the board); `project`: only the one of that name."""
    projects = pr_projects(machine)
    projects += old_code_projects(p for p in getattr(machine, 'projects', {}).values() if delivery.acts(p) and not delivery.uses_prs(p))
    return [p for p in projects if project is None or p.name == project]


def queue_store_of_mode(mode_file):
    return queue_store.Store(Path(mode_file).parent / "queue.json")


def feed_pr_fixes(machine, mode_file, project=None, seen=None):
    """The queue source of the pull requests that need a fix: reads the items of each PR project (every project, also
    one whose `pr_fixes` job is off) and adds a `pr_fix` entry per PR. A project that cannot be read is reported and
    the others go on. Returns the entries that were new; `seen`, when given, receives per project the PR numbers
    detected on this pass (a project that could not be read gets none, so nothing of it starts)."""
    from .core.items import Store
    queue, added = queue_store_of_mode(mode_file), []
    for each in pr_fix_projects(machine, project):
        store = Store(state_dir_of(each.repo))
        found = []

        def detect(each=each, store=store, found=found):
            found[:] = item_collection.detect_fixes(store, lambda: collect_project_items(each, store))
            return found
        source = queue_sources.PrFixSource(each.name, detect)
        try:
            added += queue_sources.feed(queue, [source], now=time.time())
            if seen is not None:
                seen[each.name] = list(found)
        except FIX_ERRORS as error:
            alarms.report(f"PR fixes of {each.name} not started: {error}")
    return added


def collect_pr_fixes(machine, project, mode_file):
    """Collects the open PR items of a project under its collection lock and returns the PRs that need a fix, also
    when the job `pr_fixes` is off (they are queued but not started, see `start_queued`); none when another process
    is collecting for the project. A cut-short fix start is recovered only while the job is on."""
    from .core.items import Store
    state_dir = state_dir_of(project.repo)
    store = Store(state_dir)
    enabled = controls.load(controls_path_of_mode(mode_file), project.name)['jobs']['pr_fixes']
    numbers = item_collection.collect_ready(
        store, lambda: collect_project_items(project, store),
        recover=(lambda s: kanban_run.recover_fix(project, state_dir, s, tracker=tracker_for(project))) if enabled else None)
    return numbers


def start_pr_fix(machine, project, number, notify, mode_file):
    """The fix run of one PR."""
    worker, reviewer = pick_pair(machine, argparse.Namespace(worker=None, reviewer=None), project)
    kanban_run.fix_pr(project, number, state_dir_of(project.repo), worker=worker, reviewer=reviewer, tracker=tracker_for(project))
    modes.started(mode_file, datetime.now().astimezone())
    owner_in(notify, project)(say("fix_started", number=number, worker=worker, reviewer=reviewer))


def start_pr_fixes(machine, budget, notify, mode_file, project=None, detected=None):
    """Start the fix of the queued `pr_fix` entries of the PR projects, at most `budget`. It detects nothing (the queue
    source does, `feed_pr_fixes`) and starts nothing that is not an entry. `detected` maps a project to the PR numbers
    its source found on this pass: an entry of a PR not in it (closed or merged since, or its project could not be
    read) is not started. The tick starts its fixes through the queue rule (`start_queued`), not through this."""
    detected = detected or {}
    from .core.items import Store
    started = 0
    entries = queue_store_of_mode(mode_file).entries()
    for each in pr_fix_projects(machine, project):
        if each.name not in detected:
            continue
        state_dir = state_dir_of(each.repo)
        store = Store(state_dir)
        numbers = [e["ref"] for e in entries if e["kind"] == "pr_fix" and e["project"] == each.name
                   and e["state"] == "queued" and e["ref"] in detected[each.name]]
        try:
            enabled = controls.load(controls_path_of_mode(mode_file), each.name)['jobs']['pr_fixes']
            available = budget - started if enabled else 0
            started += item_collection.start_fixes(
                store, numbers, lambda number, each=each: start_pr_fix(machine, each, number, notify, mode_file),
                max(0, available),
                recover=(lambda s, each=each, state_dir=state_dir: kanban_run.recover_fix(each, state_dir, s, tracker=tracker_for(each))) if enabled else None)
        except FIX_ERRORS as error:
            alarms.report(f"PR fixes of {each.name} not started: {error}")
    return started


def own_repo(machine):
    """The repository whose work tree holds the running package (the configured project whose `repo` contains it), or
    None."""
    here = Path(vataga.__file__).resolve()
    for project in machine.projects.values():
        try:
            here.relative_to(Path(project.repo).resolve())
        except ValueError:
            continue
        return Path(project.repo)
    return None


def repo_head(repo):
    """`HEAD` of `repo`, or None when git cannot tell."""
    done = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True)
    return done.stdout.strip() or None if done.returncode == 0 else None


def queue_closed(project, entry):
    """True when the card of a queued card entry is closed in the tracker (the planning port reads it); a project whose
    tracker cannot be planned from has nothing to say."""
    try:
        card = planning.build_port(project).card(entry["number"])
    except planning.PortError:
        return False
    return not card.takeable and card.why == "closed"


def queue_dropper(controls_file):
    """`drop_entry(entry)` of the handlers: the card of the entry leaves the queue store (a reservation stays) and the
    owner's queue (the intents of the store), so the next sync of the sources does not bring it back."""
    store = queue_intents.of_machine(controls_file)

    def drop(entry):
        kind, project, ref = entry.get("kind"), entry.get("project"), entry.get("ref", entry.get("number"))
        if kind in queue_store.KINDS and project and ref is not None:
            store.drop(f"{kind}:{project}:{ref}")
        if kind == "card" and project and ref is not None:
            queue_intents.drop(store, {"kind": "card", "project": project, "number": ref})
        elif kind == "epic" and project and entry.get("name") is not None:
            queue_intents.drop(store, entry)
    return drop


def queue_enqueuer(controls_file):
    """The queue the action `enqueue` of a reaction adds to. A card goes into the owner's queue (`controls.json`), none
    twice, marked as the reaction's (the project's `sources` leave it in): the planning pass of the tick then reads its
    readiness (dependencies, waits, closing) and stores it with its number, stack and title like every other card.
    Another kind is an entry of the queue store marked as the reaction's, so the next sync of the sources keeps it
    until it starts."""
    store = queue_intents.of_machine(controls_file)

    def enqueue(project, kind, ref):
        if kind == "card":
            asked = {"kind": "card", "project": project.name, "number": ref, "origin": queue_store.REACTION}
            same = lambda e: e.get("kind") == "card" and e["project"] == project.name and e.get("number") == ref
            # the owner's own entry of the card becomes the reaction's, where it stands
            queue_intents.update(store, lambda current: [asked if same(e) else e for e in current]
                                 if any(same(e) for e in current) else current + [asked], now=time.time())
            return
        queue_store.Store(queue_store.path_of(controls_file)).add(
            kind, project.name, ref, {"origin": queue_store.REACTION}, now=time.time())
    return enqueue


def queue_to_reconcile(controls_file):
    """The entries a reconcile pass asks the tracker about: the owner's queue and the cards the queue store holds that
    the owner's queue does not (a card a closed-card check would otherwise never see)."""
    store = queue_intents.of_machine(controls_file)
    owned = queue_intents.load(store)
    seen = {(e["project"], e["number"]) for e in owned if e.get("kind") == "card"}
    stored = [e for e in store.entries()
              if e["kind"] == "card" and e["state"] in ("queued", "ignored", "failed")
              and (e["project"], e["ref"]) not in seen]
    return owned + stored


def queue_reader(controls_file):
    """`queue_entries(project name)` of the handlers: the entries of the project in the owner's queue and the ones the
    queue store holds that a reservation does not (a card closed in the tracker leaves both)."""
    def read(name):
        store = queue_intents.of_machine(controls_file)
        stored = [e for e in store.entries()
                  if e["project"] == name and e["state"] in ("queued", "ignored", "failed") and not queue_store.KINDS[e["kind"]].intent]
        return controls.project_queue(queue_intents.load(store), name) + stored
    return read


def queue_hooks(controls_file):
    """What the handlers of every dispatch (the tick, `kanban sweep`, `kanban deliver`, `events run`) need of the queue:
    the closed-card check, taking an entry out, adding one and reading them."""
    return dict(entry_closed=queue_closed, drop_entry=queue_dropper(controls_file),
                enqueue=queue_enqueuer(controls_file), queue_entries=queue_reader(controls_file))


def run_reconcile(machine, config_path, lock_fd=None):
    """`vataga reconcile`: what the timer runs. Under the tick's lock (a pass already running makes this one
    unneeded), every live run and every queued entry gets a `reconcile.subject` of a new generation, the inbox is
    dispatched, and then the rest of the pass the timer has always done: the ready cards start and the jobs run. The
    pass stops and carries on in a new process when a delivery merged into this checkout (`run_tick`). The time it ran
    is kept for the detection of a sleep."""
    import fcntl
    own = lock_fd is None
    if own:
        lock = _sweep_lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT, 0o600)
        invoked_with.extend(["--lock-fd", str(lock_fd)])        # a start over inherits this lock instead of opening a second one
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("reconcile: a pass is already running")
        return 0
    try:
        return run_tick(machine, notifier(machine), False, mode_path(config_path), lock_fd=lock_fd, config_path=config_path)
    except Exception as error:
        alarms.report(f"reconcile crashed: {type(error).__name__}: {error}")
        return 1


def run_timer(machine, show):
    """`vataga timer`: the cron job `harness-tick` on `reconcile_every` and the script that runs the reconcile;
    with `--show`, the schedule it has now."""
    wanted = reconcile.schedule_text(machine.reconcile_every)
    try:
        if show:
            print(f"{reconcile.JOB}: {reconcile.current_schedule()} (wanted {wanted})")
            return 0
        reconcile.install_script()
        reconcile.sync_timer(machine.reconcile_every)
    except (reconcile.TimerError, OSError, subprocess.SubprocessError) as error:
        print(f"harness: {error}", file=sys.stderr)
        return 1
    print(f"{reconcile.JOB}: {wanted}")
    return 0


def poll_cards(machine, mode_file, force=False, now=None):
    """The tracker poll of every project (core/card_poll.py): its `card.*` events go to the inbox when `poll_every` has
    passed since the last poll, or at once with `force` (after a watch fire). A project whose tracker cannot be read is
    reported and the others go on."""
    now = time.time() if now is None else now
    queue = queue_intents.load(queue_intents.of_machine(controls_path_of_mode(mode_file)))
    for project in old_code_projects(machine.projects.values()):
        try:
            state_dir = state_dir_of(project.repo)
            client = tracker_for(project)
            if not (hasattr(client, "read_card") and hasattr(client, "planning_port")):
                card_poll.report_unsupported(state_dir, project.name, project.tracker, alarms.report)
                continue
            card_poll.run(project.name, state_dir, client.read_card, client.planning_port(project),
                          controls.project_queue(queue, project.name),
                          [json.loads(path.read_text()) for path in kanban_run.run_files(state_dir)],
                          every=project.poll_every, now=now, force=force)
        except (planning.PortError, config.ConfigError, tracker.TrackerError, OSError, ValueError,
                subprocess.SubprocessError) as error:
            alarms.report(f"card poll of {project.name} stopped: {error}")


def plan_cards(machine, project, entries, mode_file, titles, dry_run):
    """The plan (planning.py) of queue `entries` of one project: a namespace of the plan, its ready cards with the PRs
    each stacks on, the state dir, the cards whose start failed (`skipped`) and the project's active runs; None when
    nothing could be planned (said). A queued card the tracker closed leaves the queue, unless this is a preview."""
    state_dir = state_dir_of(project.repo)
    runs = [json.loads(path.read_text()) for path in kanban_run.run_files(state_dir)]
    started = {int(s["number"]) for s in runs if s.get("number")}
    active = sum(1 for s in runs if s["phase"] in ACTIVE)
    try:
        port = planning.build_port(project)
    except planning.PortError as error:      # one project with no plan to read must not stop the others
        print(f"{project.name}: nothing planned ({error})")
        return None
    prs = json.loads(subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,title,headRefName,baseRefName"],
        cwd=project.repo, check=True, capture_output=True, text=True).stdout) if delivery.uses_prs(project) else []
    ways = delivery.for_project(project, prs)
    skip_file = state_dir / "next-skipped.json"
    skipped = set(json.loads(skip_file.read_text())) if skip_file.exists() else set()
    current = controls.load(controls_path_of_mode(mode_file))
    try:
        planned = planning.plan(port, entries, ways, skip=controls.skipped_cards(current, project.name),
                                busy=started | ways.busy(), failed=skipped, skip_tags=project.skip_labels)
    except planning.PortError as error:      # a queued card or epic the tracker does not have
        print(f"{project.name}: nothing planned ({error})")
        return None
    if planned.denied:
        print(f"{project.name}: cards cannot be read ({planned.denied}), nothing planned")
        return None
    titles += [{"project": project.name, "number": number, "title": title} for number, title in planned.titles.items()]
    if planned.finished and not dry_run:     # a card closed in the tracker has nothing left to start: it leaves
        drop_finished(controls_path_of_mode(mode_file), project.name, set(planned.finished))
    return SimpleNamespace(planned=planned, ready=[(number, planned.prepared.get(number, [])) for number in planned.ready],
                           state_dir=state_dir, skipped=skipped, skip_file=skip_file, active=active)


def drop_finished(controls_file, project_name, done):
    """The cards of the project that are closed in the tracker leave the owner's queue; the queue is read, filtered and
    written under one lock, so a card a reaction enqueued meanwhile stays and one it dropped does not come back."""
    queue_intents.update(queue_intents.of_machine(controls_file), lambda current: [
        e for e in current
        if not (e["kind"] == "card" and e["project"] == project_name and e["number"] in done)], now=time.time())


TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
GITHUB_ERRORS = (subprocess.SubprocessError, OSError, ValueError, KeyError)


FIRST_LOOKBACK = timedelta(days=1)     # how far back the first pass reads the comments written to the owner


def new_replies(project, pr_fixes, now, commits):
    """The comments written to the owner since the last pass of the project, `[{ref, payload}]`. The cursor
    (`comment-replies.json`: the start of the last pass and the refs found then) moves only when the function appended to
    `commits` runs, which the tick does once the entries are in the store: a failure in between reads the comments again.
    The first pass reads FIRST_LOOKBACK back."""
    file = state_dir_of(project.repo) / "comment-replies.json"
    state = json.loads(file.read_text()) if file.exists() else {
        "since": (datetime.strptime(now, TIME_FORMAT) - FIRST_LOOKBACK).strftime(TIME_FORMAT), "last": []}
    gh = comments_to_me.GhApi(project.repo)
    found = [r for r in comments_to_me.replies(gh, colleague_reviews.gh_me(project.repo), pr_fixes, state["since"])
             if r["ref"] not in state.get("last", ())]

    def commit():
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({"since": now, "last": [r["ref"] for r in found]}))
    commits.append(commit)
    return found


def colleague_work(project, settings, pr_fixes, stored, now, commits):
    """What the sources of colleagues' work list for one project, `[(kind, ref, payload)]`: its `colleague_review` entries
    (the open PRs `[colleague_review] select` takes, one per head) and `comment_reply` entries (one per comment). A
    source that cannot read GitHub is reported and keeps the project's queued entries of its kind."""
    own, wanted = project.workflow.colleague_review, []

    def prs():
        me = colleague_reviews.gh_me(project.repo)
        teams = colleague_reviews.gh_teams(project.repo) if own.select == "team" else set()
        return colleague_reviews.selected(colleague_reviews.gh_open_prs(project.repo), me, own.select, teams)
    sources = {"colleague_review": queue_sources.ColleagueReviewSource(project.name, prs, own.on_head_change, stored),
               "comment_reply": queue_sources.CommentReplySource(project.name, lambda: new_replies(project, pr_fixes, now, commits), stored)}
    for kind, source in sources.items():
        if not queue_rule.accepts(settings, kind):     # `sources` says what is detected; `kinds` only what may start
            continue
        try:
            wanted += [(d.kind, d.ref, d.payload) for d in source.detect()]
        except GITHUB_ERRORS as error:
            alarms.report(f"{kind} of {project.name} not read: {error}")
            wanted += [(e["kind"], e["ref"], e["payload"]) for e in stored if e["kind"] == kind]
    return wanted


def wanted_work(machine, project, settings, entries, mode_file, titles, notify, stored=(), commits=None):
    """What the sources of one project list as startable now, `[(kind, ref, payload)]` in the order of the queue store's
    entries: the PRs to fix, the PRs of colleagues to review and the comments to reply to (`stored`: the queued entries the
    store holds, which `keep` and the replies carry on), the ready cards of the queue's card entries and, entry by entry, of its epics (an epic's
    card has the ref `<epic>#<number>`). A kind the project's `sources` leave out is not read at all, except the cards a reaction queued (`origin` of the
    owner's queue entry); the colleagues' kinds are read whatever its `kinds` say (`kinds` is what may start). `commits` collects what is to run once the entries are stored
    (the comment cursor)."""
    wanted, cycles = [], {}
    if "pr_fix" in settings.kinds and queue_rule.accepts(settings, "pr_fix") and project in pr_fix_projects(machine):
        try:
            wanted += [("pr_fix", number, {}) for number in collect_pr_fixes(machine, project, mode_file)]
        except FIX_ERRORS as error:
            alarms.report(f"PR fixes of {project.name} not started: {error}")
    if project in pr_projects(machine):
        wanted += colleague_work(project, settings, controls.load(controls_path_of_mode(mode_file), project.name)["jobs"]["pr_fixes"],
                                 [e for e in stored if e["project"] == project.name and e["state"] == "queued"],
                                 datetime.now(timezone.utc).strftime(TIME_FORMAT), [] if commits is None else commits)
    state_dir, speak = state_dir_of(project.repo), owner_in(notify, project)
    planned_any = False
    groups = [("card", [e for e in entries if e["kind"] == "card"])] + \
             [("epic", [e]) for e in entries if e["kind"] == "epic"]
    for kind, group in groups:
        if kind not in settings.kinds:
            continue
        if not queue_rule.accepts(settings, kind):     # the sources leave the kind out: only what a reaction asked for is read
            group = [e for e in group if e.get("origin") == queue_store.REACTION]
        if not group:
            continue
        plan = plan_cards(machine, project, group, mode_file, titles, False)
        if plan is None:
            continue
        planned_any = True
        cycles.update(plan.planned.cycles)
        for number, stack in plan.ready:
            ref = number if kind == "card" else f"{group[0]['name']}#{number}"
            payload = {"number": number, "on_prs": stack, "title": plan.planned.titles.get(number, "")}
            if kind == "card" and any(e.get("number") == number and e.get("origin") == queue_store.REACTION for e in group):
                payload["origin"] = queue_store.REACTION     # a reaction asked for it: the project's `sources` do not drop it
            wanted.append((kind, ref, payload))
    if planned_any:
        state_dir.mkdir(parents=True, exist_ok=True)     # the first tick of a project may be the first thing to write there
        cycles_file = state_dir / "tick-cycles.json"
        told = json.loads(cycles_file.read_text()) if cycles_file.exists() else {}
        next_cards.report_cycles(cycles, told, speak, lambda number, key=project.key: f"{key}-{number}".upper())
        cycles_file.write_text(json.dumps(told))
        waiters_file = state_dir / "waiters-told.json"      # a card whose wait is over: said once per set of PRs
        said = set(json.loads(waiters_file.read_text())) if waiters_file.exists() else set()
        for waiter in kanban_run.ready_waiters(state_dir):
            key = f"{waiter['run']}:{','.join(map(str, waiter['prs']))}"
            if key not in said:
                said.add(key)
                speak(say("waiter_ready", ref=waiter["ref"], waits=", ".join(waiter["waits_on"]),
                          prs=", ".join("#" + str(n) for n in waiter["prs"]), project=project.name,
                          number=waiter["ref"].rsplit("-", 1)[-1], pr_list=",".join(map(str, waiter["prs"]))))
        waiters_file.write_text(json.dumps(sorted(said)))
    return wanted


def launch_pr_fix(machine, project, entry, notify, mode_file):
    try:
        start_pr_fix(machine, project, entry["ref"], notify, mode_file)
    except FIX_ERRORS as error:
        alarms.report(f"PR fixes of {project.name} not started: {error}")
        raise queue_dispatch.LaunchFailed(str(error)) from error
    return f"fix:{entry['ref']}"


def launch_card(machine, project, entry, notify, mode_file):
    """The run of a card (a `card` entry or one card of an `epic`)."""
    number, stack = entry["payload"]["number"], entry["payload"]["on_prs"]
    state_dir = state_dir_of(project.repo)
    if number in {int(s["number"]) for s in (json.loads(path.read_text()) for path in kanban_run.run_files(state_dir))
                  if s.get("number")}:
        raise queue_dispatch.AlreadyStarted()     # the same card came by another entry and has its run now
    tracker_ = tracker_for(project)

    def start(number, stack):
        worker, reviewer = pick_pair(machine, argparse.Namespace(worker=None, reviewer=None), project)
        try:
            kanban_run.start(project, number, state_dir, tracker_, worker=worker, reviewer=reviewer, on_prs=stack)
        except (kanban_run.KanbanError, handoff.HandoffError) as error:
            raise next_cards.StartFailed(str(error)) from error
        modes.started(mode_file, datetime.now().astimezone())
    skip_file = state_dir / "next-skipped.json"
    skipped = set(json.loads(skip_file.read_text())) if skip_file.exists() else set()
    next_cards.run([(number, stack)], lambda _: entry["payload"]["title"], 0, 1, start, owner_in(notify, project),
                   skipped, lambda n, key=project.key: f"{key}-{n}".upper())
    skip_file.write_text(json.dumps(sorted(skipped)))
    if number in skipped:
        raise queue_dispatch.LaunchFailed(f"card {number} did not start")
    return f"card:{number}"


def launch_colleague_review(machine, project, entry, notify, mode_file):
    """The review run of one PR head on the Hermes Kanban board, like a fix: the profile is the one `[colleague_review]
    profile` pins, else the least busy eligible account (`pick_pair`, as for a card). The run ends in a draft the agent
    registers with `review-draft`; the tick's `colleague_reviews.run` asks the owner and posts after his Yes."""
    pr, state_dir, own = entry["payload"], state_dir_of(project.repo), project.workflow.colleague_review
    run_id = kanban_run.review_run_id(project, pr)
    job_name, controls_path = CRON_JOBS["review_colleagues"], controls_path_of_mode(mode_file)
    if pause_taken_over_crons(controls_path, machine.projects):     # the cron job reviews the same heads: only one of the two may be on
        alarms.report(f"review of PR #{pr['number']} in {project.name} not started: the cron job {job_name} is still on")
        raise queue_dispatch.LaunchFailed(f"cron job {job_name} could not be paused")
    if cron_scheduled(job_name):      # one global job: it stays on while another project keeps its reviews with it, and reviews this head too
        alarms.report(f"review of PR #{pr['number']} in {project.name} not started: the cron job {job_name} is kept on by another project")
        raise queue_dispatch.LaunchFailed(f"cron job {job_name} is kept on by another project")
    if kanban_run.review_run_exists(project, state_dir, pr) or \
            not colleague_reviews.claim(REVIEW_DRAFTS, project.repo, pr["number"], pr["sha"], run_id):
        raise queue_dispatch.AlreadyStarted()     # the head has its run, its draft, the cron job's files, or a start that holds it
    try:
        profile = pick_profile(machine, project, own.profile or None)
        role = colleague_reviews.role_text(own.role, CRON_JOBS_FILE, config.config_repo())
        kanban_run.review_pr(project, pr, state_dir, profile=profile, role_text=role)
    except (kanban_run.KanbanError, colleague_reviews.RoleError, assign.AssignError, config.ConfigError, OSError,
            subprocess.SubprocessError) as error:
        colleague_reviews.release(REVIEW_DRAFTS, project.repo, pr["number"], pr["sha"], run_id)
        alarms.report(f"review of PR #{pr['number']} in {project.name} not started: {error}")
        raise queue_dispatch.LaunchFailed(str(error)) from error
    modes.started(mode_file, datetime.now().astimezone())
    return f"review:{entry['ref']}"


def launch_comment_reply(machine, project, entry, notify, mode_file):
    """The pin of one comment written to the owner: no agent, so no slot is held (`queue_dispatch.SLOTLESS`). The
    corkboard drops a second pin of the same comment (`comments_to_me.note_of`)."""
    try:
        comments_to_me.corkboard_pin(comments_to_me.reply_note(entry["payload"]))
    except (OSError, subprocess.SubprocessError) as error:
        alarms.report(f"the comment {entry['ref']} in {project.name} not pinned: {error}")
        raise queue_dispatch.LaunchFailed(str(error)) from error
    return f"pin:{entry['ref']}"


LAUNCHERS = {"pr_fix": launch_pr_fix, "card": launch_card, "epic": launch_card,
             "colleague_review": launch_colleague_review, "comment_reply": launch_comment_reply}     # kind -> launcher(machine, project, entry, notify, mode_file) -> the label of the run


def launch_entry(machine, notify, mode_file):
    """`launch(entry)` of the queue filler: the launcher of the entry's kind (`LAUNCHERS`)."""
    def launch(entry):
        return LAUNCHERS[entry["kind"]](machine, machine.projects[entry["project"]], entry, notify, mode_file)
    return launch


KIND_JOBS = {"pr_fix": "pr_fixes", "colleague_review": "review_colleagues", "comment_reply": "comments_to_me"}     # entry kind -> the job (controls.JOBS) whose switch lets it start


def start_queued(machine, queue_settings, project_limits, project_active, budget, notify, mode_file, queue_of, titles):
    """Fills the free slots by the queue rule (queue_rule.py), the way a `slot.free` or `queue.changed` event does: the
    sources of each project that takes new work are synced into the queue store, an event of each kind goes to the
    inbox of the project, and its handler starts what `queue_rule.next` picks, one reservation at a time through the
    store's lock. A project's events wait for no other project's lock. Returns how many runs started."""
    controls_file = controls_path_of_mode(mode_file)
    store = queue_store.Store(queue_store.path_of(controls_file))
    clock = time.time
    queue_dispatch.expire(store, clock())
    acting = []
    generation = datetime.now(timezone.utc).isoformat()
    for project in old_code_projects(machine.projects.values()):
        settings = queue_settings[project.name]
        if not delivery.acts(project):
            continue
        if settings.intake == "off":
            print(f"{project.name}: intake off, nothing new starts")
            continue
        try:
            before = {e["id"] for e in store.entries()      # what `sync` returns: the startable entries, never the owner's intents
                      if e["project"] == project.name and e["state"] == "queued" and not queue_store.KINDS[e["kind"]].intent}
            commits = []
            queued = queue_rule.sync(store, settings, project.name,
                                     wanted_work(machine, project, settings, controls.project_queue(queue_of, project.name),
                                                 mode_file, titles, notify, stored=store.entries(), commits=commits), now=clock())
            for commit in commits:     # the sources' cursors move once their entries are stored
                commit()
        except Exception as error:     # no project after this one is read: nothing later starts either
            alarms.report(f"{project.name}: planning or starting stopped: {type(error).__name__}: {error}")
            break
        acting.append(project)
        room = budget > 0 and (project_limits[project.name] is None or project_active[project.name] < project_limits[project.name])
        for kind, new in (("queue.changed", {e["id"] for e in queued} != before), ("slot.free", bool(queued) and room)):
            if new:
                event_inbox.append(state_dir_of(project.repo), run_events.queue_event(kind, project.name, generation))
    taking = {project.name for project in acting}     # a project that takes no new work keeps its stored entries unstarted
    def startable(name, own):     # a project that takes no new work keeps its stored entries unstarted
        return own if name in taking else dataclasses.replace(own, intake="off")
    held = {name: frozenset(kind for kind, job in KIND_JOBS.items() if not controls.load(controls_file, name)["jobs"][job])
            for name in queue_settings if name in taking}      # a job off: its entries stay stored and unstarted, the ranking of the kinds is the same
    facts = queue_rule.Facts(
        settings={name: startable(name, own) for name, own in queue_settings.items()}, held=held, machine_limit=budget, rule=machine.workflow.queue.rule,
        project_limits={name: None if limit is None else max(0, limit - project_active[name])
                        for name, limit in project_limits.items()})
    foreign = set()     # the projects whose lock another process holds when the dispatch starts: before it, no handler of this one holds any
    for other in acting:
        with event_inbox.hold(state_dir_of(other.repo), f"project:{other.name}", wait=False) as owned:
            if not owned:
                foreign.add(other.name)
    by_name = {other.name: other for other in acting}
    holders = queue_dispatch.Holders(lambda name: event_inbox.hold(state_dir_of(by_name[name].repo), f"project:{name}", wait=False))
    filler = queue_dispatch.Filler(store, facts, launch_entry(machine, notify, mode_file), clock=clock, protect=holders.protect)
    handled = []

    def fill(record):
        try:     # the handler holds its project's lock (`holders.holding`); the pick's project is locked for its start (`protect`), the ones found held above are left out
            handled.extend(filler.fill(foreign))
        except Exception as error:     # the filler is halted: nothing more starts in this pass
            alarms.report(f"{record['project']}: planning or starting stopped: {type(error).__name__}: {error}")
    run_events.dispatch(acting, state_dir_of, run_events.queue_table(fill), notify, workers=machine.event_workers,
                        wait=False, kinds=run_events.QUEUE_KINDS, holding=lambda state_dir, key, wait: holders.holding(key.removeprefix("project:")))
    return len(handled)


def update_apply(machine, repo=None):
    """`update.apply` of the project whose repository is `repo` (default: the clone vataga is installed from), else
    the machine's."""
    repo = repo or versions.source_of()
    for project in machine.projects.values():
        if repo is not None and Path(project.repo).resolve() == Path(repo).resolve():
            return project.workflow.update.apply
    return machine.workflow.update.apply


def own_checkout(machine):
    """The repository whose work tree holds the running package, or None: a process that runs from an installed version
    does not change with its clone."""
    return None if versions.own_version() else own_repo(machine)


invoked_with = []       # the arguments this process was started with (set by `run`), for a start over


def restart_from_current(argv, lock_fd=None):
    """When the version this process runs from is no longer the current one (a switch happened while it waited, or this
    process made it), starts over from the installed command with the same arguments, lock and configuration."""
    if versions.stale():
        if lock_fd is not None:
            os.set_inheritable(lock_fd, True)
        command = versions.command_argv()
        versions.leave_activity()
        sys.stdout.flush()
        os.execve(command[0], [*command, *argv], versions.child_env(os.environ))


def work_under_current_version(argv, lock_fd=None):
    """What a tick, a reconcile and `events run` do before anything else: take the shared activity lock (a switch waits
    for it), then `restart_from_current`."""
    try:
        versions.enter_activity()
    except OSError as error:
        alarms.report(f"activity lock not taken: {error}")
        return
    restart_from_current(argv, lock_fd)


def update_pass(machine, lock_fd=None):
    """What the tick does first: the installed version that waits becomes the one the command runs when `update.apply`
    is `between_runs` and vataga is idle (the tick's own lock, `lock_fd`, does not count)."""
    try:
        switched = versions.apply_pending(list(machine.projects.values()), state_dir_of, update_apply(machine),
                                          own_lock_fd=lock_fd)
    except (OSError, ValueError, subprocess.SubprocessError, kanban_run.KanbanError) as error:
        alarms.report(f"new version not switched to: {error}")
        return None
    if switched:
        print(f"vataga now runs version {switched[:12]}")
    return switched


def run_tick(machine, notify, dry_run, mode_file, as_json=False, lock_fd=None, config_path=None):
    """One pass of everything the harness does by itself; every trigger (a board event, a timer, the owner) calls
    it, and a pass with nothing to do does nothing. First delivery (`kanban_run.sweep`: verify, push, PR, fix
    publish, merged cards), then, as far as the work mode allows (modes.py), the ready cards of each project's
    `epics` start (see next_cards.py). A delivery that merged into the checkout this process runs from leaves the
    pass to a new process (`os.execv`): the modules loaded here may be gone or changed. `lock_fd` is the tick's lock
    (`--lock-fd`), kept across that exec. `config_path`: the machine file a retry scheduled by the pass reads."""
    if not dry_run:
        if update_pass(machine, lock_fd):       # switched: the rest of the pass is the new version's
            restart_from_current(invoked_with, lock_fd)
        try:                                   # a task blocked by hand keeps no worker (no hook runs for that block)
            workers.reconcile(owner_kanban, print, machine.workflow.limits.workers.grace,
                              machine.workflow.limits.workers.kill_wait)
        except (kanban_run.KanbanError, OSError, ValueError, subprocess.SubprocessError) as error:
            alarms.report(f"blocked tasks' workers not checked: {error}")
        try:                                   # what the removed Stop all left blocked: unblocked once
            owner_stop.unblock_leftovers(owner_kanban, controls_path_of_mode(mode_file))
        except (kanban_run.KanbanError, OSError, ValueError, subprocess.SubprocessError) as error:
            alarms.report(f"tasks of the removed Stop all not unblocked: {error}")
        poll_cards(machine, mode_file)
        gate = functools.partial(approvals.gate, controls_path_of_mode(mode_file), notify=notify)
        place = functools.partial(queue_place.place, controls_path_of_mode(mode_file))
        swept = old_code_projects(p for p in machine.projects.values() if delivery.acts(p))
        own = own_checkout(machine)
        head_before = repo_head(own) if own else None
        moved = lambda: head_before is not None and repo_head(own) not in (None, head_before)
        try:
            for run, phase in (kanban_run.sweep(swept, state_dir_of, tracker_for, notify, gate=gate, place=place, wake=blocked_hook.wake_owner_threads, wake_stopped=blocked_hook.wake_stopped,
                                                                                       stop=moved if head_before is not None else None,
                                                queue=queue_to_reconcile(controls_path_of_mode(mode_file)),
                                                **queue_hooks(controls_path_of_mode(mode_file)),
                                                workers=machine.event_workers, schedule=event_scheduler(config_path)).items()
                               if swept else ()):
                print(f"{run} {phase}")
            reconcile.record(config_path or config.default_path(), time.time())
        except Exception as error:
            alarms.report(f"delivery stopped: {type(error).__name__}: {error}")
            if not moved():
                return 1
        if moved():                            # the code this process loaded is not the code on disk: the new process carries on
            if lock_fd is not None:
                os.set_inheritable(lock_fd, True)
            sys.stdout.flush()
            os.execv(sys.executable, [*sys.orig_argv, *(["--lock-fd", str(lock_fd)] if lock_fd is not None and "--lock-fd" not in sys.orig_argv else [])])
    now = datetime.now().astimezone()
    mode = modes.load(mode_file)
    holding = active_runs(machine)
    budget, why = modes.allowed(mode, now, holding, modes.last_start(mode))
    health = doctor_pass(machine, dry_run, controls_path_of_mode(mode_file))
    if health["stop"]:
        budget, why = 0, say("health_stop", names="; ".join(p["name"] for p in health["problems"] if p["blocking"]))
    controls_file = controls_path_of_mode(mode_file)
    if not dry_run:     # before anything starts: a project that has entries review colleagues' PRs leaves the cron job no second review
        pause_taken_over_crons(controls_file, machine.projects)
    if not dry_run and (Path(REVIEW_DRAFTS).exists() or
                        any(controls.load(controls_file, name)["jobs"]["review_colleagues"] for name in machine.projects)):
        try:
            colleague_reviews.run(REVIEW_DRAFTS, functools.partial(approvals.gate, controls_path_of_mode(mode_file), notify=notify),
                                  colleague_reviews.gh_head, colleague_reviews.gh_post, notify, projects={project.name: project for project in old_code_projects(machine.projects.values())},
                                  confirm=colleague_reviews.gh_confirm,
                                  controls_path=controls_file)
        except (subprocess.CalledProcessError, OSError) as error:
            alarms.report(f"colleague reviews not handled: {error}")
    if not dry_run:
        for project in old_code_projects(machine.projects.values()):
            project_jobs = controls.load(controls_path_of_mode(mode_file), project.name)["jobs"]
            if not project_jobs["comments_to_me"] or not delivery.uses_prs(project):
                continue
            try:
                pinned = pin_comments(project)
                if pinned:
                    print(f"{project.name}: {len(pinned)} comment(s) to the owner pinned")
            except (subprocess.CalledProcessError, OSError, ValueError, tracker.TrackerError) as error:
                alarms.report(f"comments to the owner in {project.name} not read: {error}")
    if not dry_run and modes.effective(mode, now)["kind"] != "pause":
        for project in pr_projects(machine):
            if not controls.load(controls_path_of_mode(mode_file), project.name)["jobs"]["stack_sync"]:
                continue
            try:
                for number, what in sync_stacks(machine, project, notify).items():
                    print(f"PR #{number} {what}")
            except (subprocess.CalledProcessError, kanban_run.KanbanError, OSError) as error:
                alarms.report(f"stack sync of {project.name} stopped: {error}")
    project_limits = {name: controls.load(controls_file, name)['max_active'] for name in machine.projects}
    project_active = {name: active_runs(machine, name) for name in machine.projects}
    queue_settings = {name: queue_rule.settings_for(project.workflow, controls.load(controls_file, name)['policy']['priority'])
                      for name, project in machine.projects.items()}
    capacity = {name: 0 if queue_settings[name].intake == "off" else
                budget if limit is None else max(0, min(budget, limit - project_active[name]))
                for name, limit in project_limits.items()}
    queue, waiting, titles = [], [], []
    if not as_json:
        print(f"mode: {modes.describe(mode, now, holding, modes.last_start(mode), language.settings_of(machine)['owner'])}")
    queue_of = queue_intents.load(queue_intents.of_machine(controls_file))
    project = None
    try:
        for project in machine.projects.values():      # what a preview shows: every queued card of a project that is not acted on
            entries = controls.project_queue(queue_of, project.name)
            acts = delivery.acts(project)
            if not entries or (acts and not dry_run) or not old_code_projects([project]):
                continue
            plan = plan_cards(machine, project, entries, mode_file, titles, dry_run)
            if plan is None:
                continue
            ready, planned = plan.ready, plan.planned
            if as_json:
                at_limit = (dry_run and project_limits[project.name] is not None and
                            project_active[project.name] >= project_limits[project.name])
                if at_limit:
                    waiting += [{"project": project.name, "ref": f"{project.key}-{number}".upper(),
                                 "reason": {"kind": "project-limit", "cards": []}} for number, _ in ready]
                else:
                    queue += [{"project": project.name, "ref": f"{project.key}-{number}".upper(),
                               "title": planned.titles[number], "on_prs": stack} for number, stack in ready]
                waiting += [{"project": project.name, "ref": f"{project.key}-{number}".upper(),
                             "reason": {"kind": wait.kind, "cards": list(wait.cards)}}
                            for number, wait in planned.waiting.items()]
                continue
            for name, cards in planned.cycles.items():
                print(f"{project.name}: epic {name!r} has a cycle, not started: {cards}")
            for number, wait in planned.waiting.items():
                print(f"{project.key}-{number}: waits, {wait.kind}" + (f" {list(wait.cards)}" if wait.cards else ""))
            for number, stack in ready:
                print(f"{project.key}-{number}: would start" + (f" on PRs {stack}" if stack else ""))
            if ready:
                try:
                    chosen = pick_pair(machine, argparse.Namespace(worker=None, reviewer=None), project)
                    if chosen[0] == chosen[1]:
                        print(f"{project.name}: reviewer on the writer's account: no other pool open")
                except assign.AssignError as error:
                    print(f"{project.name}: no pair of pools for a start: {error}")
            print(f"{project.name}: {plan.active} active; may start now: {budget if acts else 0}"
                  + (f" ({language.render(why, language.settings_of(machine)['owner'])})" if acts and why else "" if acts else " (preview only)"))
        if not dry_run:
            budget -= start_queued(machine, queue_settings, project_limits, project_active, budget, notify, mode_file,
                                   queue_of, titles)
    except Exception as error:     # not handled above: counters may be half-updated, so nothing more starts in this pass
        alarms.report(f"{project.name if project else 'tick'}: planning or starting stopped: {type(error).__name__}: {error}")
    if as_json:
        print(json.dumps({"queue": queue, "waiting": waiting, "titles": titles, "may_start": budget,
                          "may_start_by_project": capacity, "problems": health["problems"]},
                         ensure_ascii=False))
    return 0


def run_history_command(args, machine):
    """Read-only: prints one page as JSON; a subject, cursor or question that is not valid is `{"ok": false, ...}`."""
    try:
        project = kanban_project(machine, args.project)
    except config.ConfigError:
        print(json.dumps({"ok": False, "error": "unauthorised_subject", "detail": None}))
        return 0
    print(json.dumps(history_view.show(args.kind, project, args.ref, state_dir=state_dir_of(project.repo),
                                        review_file=colleague_reviews.history_path(REVIEW_DRAFTS), after=args.after,
                                        limit=args.limit, question=args.question), ensure_ascii=False))
    return 0


def run_discussion_command(args, machine):
    """Read-only: prints the discussion draft of a subject as JSON; a subject or profile that is not there is `{"ok": false, ...}`."""
    try:
        project = kanban_project(machine, args.project)
    except config.ConfigError:
        print(json.dumps({"ok": False, "error": "unauthorised_subject", "detail": None}))
        return 0
    print(json.dumps(discussion.draft(args.kind, project, args.ref, machine_profile=machine.discussion_profile,
                                      state_dir=state_dir_of(project.repo),
                                      review_file=colleague_reviews.history_path(REVIEW_DRAFTS)), ensure_ascii=False))
    return 0


def kanban_project(machine, run_or_project):
    for name, project in machine.projects.items():
        if run_or_project in (name, project.key) or run_or_project.startswith(f"{project.key}-"):
            return project
    raise config.ConfigError(f"no project for {run_or_project}; projects: {', '.join(machine.projects)}")


def acting_project(project, pull_requests=False):
    """The project of a command that starts, delivers or writes: its delivery must allow it (delivery.acts), the same
    capability the tick checks. `pull_requests`: the command works on a pull request, which a local delivery has none
    of. Called before the tracker, the pool or any mutation is touched."""
    if not delivery.acts(project):
        raise kanban_run.KanbanError(f"project {project.name}: delivery is {project.delivery!r} (preview only): its "
                                     "cards are shown, never started, delivered or written")
    if pull_requests and not delivery.uses_prs(project):
        raise kanban_run.KanbanError(f"project {project.name}: delivery is {project.delivery!r}: it has no pull "
                                     "requests to fix or publish")
    return project


def retry_outbox(machine):
    """Delivers the retro events left in the outbox (a trigger, design §8). With no store bound there is nothing to
    deliver; a store that fails is reported and the command goes on: the events stay for the next trigger."""
    try:
        if machine.retro:
            make_store(machine)
        client_hooks.owner_corrections.unbound(events.flush)
    except Exception as error:
        print(f"harness: retro outbox not delivered: {error}", file=sys.stderr)


def events_argv(config_path=None):
    """The command that runs the inbox: `vataga [--config <path>] events run`, so a detached or scheduled dispatcher reads
    the machine file of the trigger that started it."""
    return [*versions.command_argv(), *(["--config", str(config_path)] if config_path else []), "events", "run"]


def event_scheduler(config_path=None):
    """`schedule(at)` for a dispatcher: one `events run` at `at`, with the trigger's machine file."""
    return lambda at: event_inbox.schedule_run(at, argv=events_argv(config_path))


def event_state(state_dir, record, retried):
    if record["kind"] not in event_inbox.KINDS:
        return "unknown"
    if event_inbox.is_done(state_dir, record["id"]):
        return "done"
    row = retried.get(record["id"])
    return "pending" if row is None else "given_up" if row.get("given_up") else "retry"


def run_events_command(args, machine):
    """`vataga events run|list|show`: dispatch the inbox of every project, list its events with their state, show
    one event with its retry row."""
    projects = list(machine.projects.values())
    directories = {}
    for project in projects:
        directories.setdefault(str(state_dir_of(project.repo)), Path(state_dir_of(project.repo)))
    if args.action == "run":
        notify = notifier(machine)
        gate = functools.partial(approvals.gate, controls_path(args.config), notify=notify)
        place = functools.partial(queue_place.place, controls_path(args.config))
        acting = old_code_projects(p for p in projects if delivery.acts(p))
        handlers = run_events.Handlers(acting, state_dir_of, tracker_for, notify, gate=gate, place=place,
                                       wake=blocked_hook.wake_owner_threads, wake_stopped=blocked_hook.wake_stopped,
                                       **queue_hooks(controls_path(args.config)))
        done = run_events.dispatch(acting, state_dir_of, handlers.table(), notify, workers=machine.event_workers,
                                   schedule=event_scheduler(args.config), retry_given_up=True)
        for run, phase in handlers.changed.items():
            print(f"{run} {phase}")
        print(f"{len(done)} event(s) handled")
        return 0
    rows = []
    for state_dir in directories.values():
        retried = event_inbox.retries(state_dir)
        rows += [(state_dir, record, event_state(state_dir, record, retried), retried.get(record["id"]))
                 for record in event_inbox.read(state_dir)[0]]
    if args.action == "list":
        if args.json:
            print(json.dumps([{**record, "state": state, "retry": row} for _, record, state, row in rows], ensure_ascii=False))
        for _, record, state, row in ([] if args.json else rows):
            print(f"{record['id']}  {record['kind']}  {state}  {record['project']}  {record['subject']}"
                  + (f"  attempts={row['attempts']}" if row else ""))
        return 0
    found = next((row for row in rows if row[1]["id"] == args.id), None)
    if found is None:
        print(f"harness: no event {args.id} in the inbox", file=sys.stderr)
        return 2
    print(json.dumps({"event": found[1], "state": found[2], "retry": found[3]}, indent=2, ensure_ascii=False))
    return 0


def run_kanban_command(args, machine):
    notify = notifier(machine)
    gate = functools.partial(approvals.gate, controls_path(args.config), notify=notify)
    place = functools.partial(queue_place.place, controls_path(args.config))
    try:
        if args.action == "sweep":
            # Lock on the passed fd if provided (held for sweep lifetime).
            lock_fd = getattr(args, "lock_fd", None)
            if lock_fd is not None:
                import fcntl
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            swept = old_code_projects(p for p in machine.projects.values() if delivery.acts(p))
            for run, phase in (kanban_run.sweep(swept, state_dir_of, tracker_for, notify, gate=gate, place=place, wake=blocked_hook.wake_owner_threads, wake_stopped=blocked_hook.wake_stopped,
                                                queue=queue_to_reconcile(controls_path(args.config)),
                                                **queue_hooks(controls_path(args.config)),
                                                workers=machine.event_workers, schedule=event_scheduler(args.config)).items()
                               if swept else ()):
                print(f"{run} {phase}")
            # Clean up the lock file if one was passed (set by ``run_board_done``).
            lock_path = getattr(args, "lock", None)
            if lock_path:
                try:
                    Path(lock_path).unlink()
                except OSError:
                    pass
            return 0
        if args.action == "blocked":
            blocks = [{**b, "project": project.name, "repo": project.repo}
                      for project in machine.projects.values()
                      for b in kanban_run.agent_blocks(state_dir_of(project.repo), project)
                      + [{"kind": "owner_threads", **o} for o in kanban_run.owner_threads(state_dir_of(project.repo))]
                      + [{"kind": "board_task", **b} for b in kanban_run.board_blocks(state_dir_of(project.repo))]]
            print(json.dumps(blocks, indent=2, ensure_ascii=False) if blocks else "")
            return 0
        if args.action == "list":
            views = []
            for project in machine.projects.values():
                for path in kanban_run.run_files(state_dir_of(project.repo)):
                    s = json.loads(path.read_text())
                    if args.json:
                        if s["phase"] in ("PUBLISHED", "MERGED") and not args.all:
                            continue
                        board = kanban_run.board_tasks(s["tasks"])
                        steps = kanban_run.board_tasks([p for shown in board for p in shown.get("parents") or []])
                        views.append(kanban_run.view(s, board, steps=steps))
                    else:
                        print(f"{s['id']:<16}{s['phase']:<15}{kanban_run.pr_url(s) or (s['tasks'] or ['-'])[-1]}  {s['title']}")
            if args.json:
                print(json.dumps(views, ensure_ascii=False))
            return 0
        if args.action == "history":
            project = kanban_project(machine, args.project)
            print(json.dumps(task_history.history(project, state_dir_of(project.repo), args.number), ensure_ascii=False))
            return 0
        if args.action == "start":
            project = acting_project(kanban_project(machine, args.project))
            retry_outbox(machine)
            worker, reviewer = pick_pair(machine, args, project)
            s = kanban_run.start(project, args.number, state_dir_of(project.repo), tracker_for(project), on=args.on,
                                 worker=worker, reviewer=reviewer,
                                 on_prs=[int(n) for n in args.on_pr.split(",") if n.strip()])
            print(f"{s['id']} {s['phase']}: board task {s['tasks'][-1]}, writer {worker}, reviewer {reviewer}, "
                  f"worktree {s['worktree']}, branch {s['branch']}")
            return 0
        if args.action == "fix-pr":
            project = acting_project(kanban_project(machine, args.project), pull_requests=True)
            if not controls.load(controls_path(args.config), project.name)["jobs"]["pr_fixes"]:
                print("harness: review fixes on our PRs are switched off (Automation tab); nothing started")
                return 0
            worker, reviewer = pick_pair(machine, args, project)
            s = kanban_run.fix_pr(project, args.pr, state_dir_of(project.repo), worker=worker, reviewer=reviewer,
                                  tracker=tracker_for(project))
            print(f"{s['id']} {s['phase']}: board task {s['tasks'][-1]}, writer {worker}, reviewer {reviewer}, "
                  f"{len(s['threads'])} threads, worktree {s['worktree']}")
            return 0
        project = kanban_project(machine, args.run)
        if args.action in ("publish", "deliver"):
            acting_project(project, pull_requests=args.action == "publish")
        state_dir = state_dir_of(project.repo)
        if args.action == "publish":
            print(kanban_run.publish(project, state_dir, args.run, notify, tracker=tracker_for(project), gate=gate))
            return 0
        if args.action == "accept":
            if not re.fullmatch(r"[0-9a-f]{40}", args.head):
                raise kanban_run.KanbanError(f"{args.head!r} is not a full commit SHA")
            kanban_run.accept_head(state_dir, args.run, args.head, project)
            print(f"{args.run}: orchestrator:accept on {args.head}")
            return 0
        if args.action == "show":
            print(json.dumps(kanban_run.load(state_dir, args.run, project), indent=2, ensure_ascii=False))
            return 0
        print(run_events.deliver(project, state_dir_of, tracker_for, notify, args.run, workers=machine.event_workers,
                                 schedule=event_scheduler(args.config), gate=gate, place=place, wake_stopped=blocked_hook.wake_stopped,
                                 **queue_hooks(controls_path(args.config))))
        return 0
    except (kanban_run.KanbanError, handoff.HandoffError) as error:
        print(f"harness: {error}", file=sys.stderr)
        return 1


# ─── hooks ────────────────────────────────────────────────────────────────────
# Each hook is a module `vataga.core.<name>` that reads JSON from stdin
# and writes JSON to stdout.  `vataga hook board-done` runs a delivery sweep in
# the background (the sweep may take minutes, the hook must return at once).

HOOK_MODULES = ("board-done", *client_hooks.HOOKS)   # review-round is board-done's detached recorder


def run_hook(args):
    """Fire a board hook. `vataga hook board-done` runs a delivery sweep in the
    background and returns immediately."""
    name = args.name
    if name not in HOOK_MODULES:
        print(f"harness: unknown hook {name!r}; known: {', '.join(HOOK_MODULES)}", file=sys.stderr)
        return 2
    if name == "board-done":
        return run_board_done(args.config)
    return client_hooks.HOOKS[name](args.hook_args)


def _sweep_lock_path():
    """The lock file one tick at a time holds (`versions.sweep_lock_path`)."""
    return versions.sweep_lock_path()


def _sweep_log_path():
    named = os.environ.get("HARNESS_SWEEP_LOG")
    return Path(named) if named else Path.home() / ".hermes" / "logs" / "harness-sweep.log"


def _node_first(env):
    """The project's Node and pnpm come from nvm, ahead of the ones Hermes ships."""
    versions = Path.home() / ".nvm" / "versions" / "node"
    found = sorted((d / "bin" for d in versions.glob("*") if (d / "bin").is_dir()),
                   key=lambda d: [int(n) if n.isdigit() else 0 for n in re.split(r"\D+", d.parent.name)])
    return {**env, "PATH": f"{found[-1]}{os.pathsep}{env.get('PATH', '')}"} if found else env


def _record_review_round(text):
    """Hands the completion payload to a detached `vataga hook review-round`: reading the board and flushing a store
    can stall, and the board-done hook must answer at once (Hermes kills a shell hook after 60 s)."""
    if not text.strip():
        return
    try:
        child = subprocess.Popen([*versions.command_argv(), "hook", "review-round"],
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, text=True, env=versions.child_env(os.environ))
        child.stdin.write(text)
        child.stdin.close()
    except OSError as error:                   # recording is a side effect of the hook, never its failure
        print(f"harness: review_round not recorded: {error}", file=sys.stderr)


def append_board_done(text, machine):
    """The `board.task_done` event of a hook payload, appended to the inbox of the project whose run owns the board
    task; None when the payload names no task or no run of this machine has it (nothing to deliver). A payload that
    names the board's run makes the event deterministic (the same finish is one event); otherwise each hook is one."""
    try:
        extra = (json.loads(text) or {}).get("extra") or {}
        task = extra.get("task_id")
    except (ValueError, AttributeError):
        return None
    if not isinstance(task, str) or not task:
        return None
    for project in machine.projects.values():
        state_dir = state_dir_of(project.repo)
        run = event_inbox.rebuild_index(state_dir)["task_run"].get(task)
        if run is None:
            continue
        which = {"board_run": extra["run_id"]} if extra.get("run_id") else {"nonce": uuid.uuid4().hex}
        record = event_inbox.event("board-hook", "board.task_done", project.name, f"board:{task}", {"task": task, **which},
                                   run=run)
        event_inbox.append(state_dir, record)
        return record
    return None


def run_board_done(config_path=None):
    """Fire the board-done hook: a board task finished, so act at once instead of waiting for a timer. Appends the
    task's `board.task_done` event to the inbox of its project and starts `vataga events run` detached (the
    delivery can take minutes, a hook gets at most 300 s); answers `{}` right away.

    Also starts `vataga tick` in the background as before (the cards that became ready start, the colleague
    reviews are asked: `review-draft` fires this hook with no payload for that). The jobs act as the machine, like
    the timer's: the firing worker's profile (its HERMES_HOME has no corkboard) and board fence (a worker's
    environment may not create board tasks) are dropped. A lock file at ``_sweep_lock_path()`` guarantees one tick at
    a time: the parent locks it and passes the descriptor to the child, so the kernel releases it when the child
    exits (no stale file on crash, no unlink needed). A hook that finds it locked starts no tick: the event is in the
    inbox and `events run` handles it. `HARNESS_SWEEP` replaces the tick command (tests)."""
    import fcntl

    try:
        text = sys.stdin.read()                # the payload names the task that finished
    except (OSError, ValueError):
        text = ""
    appended = None
    try:                                       # the event is the work; a machine that cannot be read starts the tick alone
        appended = append_board_done(text, config.load(config_path or str(config.default_path())))
    except Exception as error:
        print(f"harness: board event not appended: {error}", file=sys.stderr)
    env = versions.child_env(_node_first({k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}))
    log = _sweep_log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    if appended is not None:
        with open(log, "a") as out:
            subprocess.Popen(events_argv(config_path), stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env=env)
    lock = _sweep_lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _record_review_round(text)
            print("{}")
            return 0
        job = os.environ.get("HARNESS_SWEEP")
        argv = (["bash", "-c", f'echo "--- $(date -Is)"; {job}'] if job
                else [*versions.command_argv(), "tick", "--lock-fd", str(fd)])
        with open(log, "a") as out:
            if not job:
                out.write(f"--- {datetime.now().astimezone().isoformat(timespec='seconds')}\\n")
                out.flush()
            subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, pass_fds=(fd,), env=env)
    finally:
        os.close(fd)
    _record_review_round(text)                 # after the sweep is detached: a stalled board or store cannot delay it
    print("{}")
    return 0


CLONE_DIR = Path(__file__).resolve().parent.parent
CLONE_PATHS = ("skills", "defaults", "plugins", "schemas", "docs")   # what `vataga path <name>` prints


def run_path(name):
    """The folder of the harness clone that holds `name` (skills, defaults, ...), so nothing outside hard-codes where
    the clone lives."""
    if name not in CLONE_PATHS:
        print(f"harness: no path {name!r}; known: {', '.join(CLONE_PATHS)}", file=sys.stderr)
        return 2
    print(CLONE_DIR / name)
    return 0


PLUGINS_DIR = Path(__file__).resolve().parent.parent / "plugins"   # ../plugins in the harness clone
HERMES_PLUGINS = Path.home() / ".hermes" / "plugins"
HERMES_PROFILES = Path.home() / ".hermes" / "profiles"
HERMES_HOOKS = Path.home() / ".hermes" / "hooks"             # the default profile's gateway hooks
GATEWAY_HOOKS_DIR = Path(__file__).resolve().parent.parent / "gateway_hooks"


def install_version(source, command, config=None):
    """Installs the HEAD of `source` as a version of vataga (`core/versions.py`). Nothing runs from an older
    version on the first install, so the new one becomes current at once; later it waits for the tick (or `update`).
    The command, the `.pth` file naming `current` and the paths that follow it are put in place. Returns
    `(commit, switched, first)`."""
    root = versions.default_root()
    first = versions.current(root) is None
    commit = versions.install(source, root, pathinstall.user_bin(), command, config=config)
    if first:
        versions.switch(root, commit, pathinstall.user_bin(), command)
    if versions.current(root):
        target, stale = pathinstall.site_dirs()
        pathinstall.write_pth(root / "current" / "src", target, stale)
    return commit, first, root


def run_install(args):
    """Install vataga as a version (`install_version`): the tree of the clone's HEAD with its own venv, the command
    a link through `current`, and the `.pth` file naming `current`. With pip, the distributions that would shadow it
    (the old `agent-harness`, an editable `vataga` of the clone) are removed first. Then link plugins."""
    clone_dir = CLONE_DIR
    if clone_dir.parent.name == ".worktrees" and (clone_dir / ".git").is_file() and not getattr(args, "from_worktree", False):
        print(f"harness: install from the main clone {clone_dir.parent.parent}, or pass --from-worktree", file=sys.stderr)
        return 1
    command = command_names.invoked()
    source = versions.source_of() if versions.own_version() else clone_dir      # run from a version: its clone
    if source is None or not (Path(source) / ".git").exists():
        print(f"{command}: no clone to install from (installed from {source or clone_dir}): run `{command} install` in the clone", file=sys.stderr)
        return 1
    if pathinstall.have_pip(sys.executable):
        stale = [name for name, present in ((pathinstall.OLD_DISTRIBUTION, pathinstall.old_distribution_installed()),
                                            (pathinstall.DISTRIBUTION, pathinstall.installed_from(source)))
                 if present]
        for name in stale:
            gone = subprocess.run([sys.executable, "-m", "pip", "uninstall", "-y", name],
                                  capture_output=True, text=True, timeout=120)
            if gone.returncode:
                print(f"{command}: pip uninstall {name} failed:\n{gone.stderr[-500:]}", file=sys.stderr)
                return 1
    try:
        commit, first, root = install_version(source, command, getattr(args, "config", None))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"{command}: version not installed: {getattr(error, 'stderr', None) or error}", file=sys.stderr)
        return 1
    if first:
        print(f"{command}: installed version {commit[:12]}")
    elif versions.pending(root):
        print(f"{command}: version {commit[:12]} installed; the command still runs {(versions.current(root) or '')[:12]} "
              "until vataga is idle (the tick switches, or `update --switch`)")
    else:
        print(f"{command}: version {commit[:12]} already installed, unchanged")
    if args.no_plugins:
        print("harness: skipping plugins (--no-plugins)")
        return 0
    # link plugins and hooks through `current`: they follow the version that runs, not a tree that is pruned later
    followed = root / "current" / "src" if versions.current(root) else None
    plugins = args.plugins_dir or str((followed or clone_dir) / "plugins")
    return (link_plugins(plugins) or link_gateway_hooks(str((followed or clone_dir) / "gateway_hooks"))
            or run_engine_setup(argparse.Namespace(config=getattr(args, "config", str(config.default_path())), host="hermes")))


def run_update(args, machine):
    """`vataga update`: installs the clone's HEAD as a version beside the running ones; the first install and
    `--switch` also make it the one the command runs, when vataga is idle (`update.apply = "manual"` switches only
    with `--switch`)."""
    clone = Path(args.clone) if args.clone else versions.source_of() or Path(__file__).resolve().parent.parent
    if clone.parent.name == ".worktrees" and (clone / ".git").is_file():
        print(f"{command_names.invoked()}: update from the main clone {clone.parent.parent}, not from a worktree", file=sys.stderr)
        return 1
    command = command_names.invoked()
    try:
        commit, first, root = install_version(clone, command, getattr(args, "config", None))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"{command}: version not installed: {getattr(error, 'stderr', None) or error}", file=sys.stderr)
        return 1
    print(f"{command}: version {commit[:12]} installed")
    apply = "between_runs" if args.switch or first else update_apply(machine, clone)
    switched = versions.apply_pending(list(machine.projects.values()), state_dir_of, apply, root)
    if switched:
        print(f"{command}: now runs version {switched[:12]}")
    elif versions.pending(root):
        print(f"{command}: still runs version {(versions.current(root) or 'none')[:12]}; "
              f"{'`update.apply` is manual: switch with `update --switch`' if apply == 'manual' else 'vataga is busy, the tick switches when it is idle'}")
    return 0


def link_gateway_hooks(hooks_dir):
    """Link each gateway hook of the clone (a folder with HOOK.yaml and handler.py) into ``~/.hermes/hooks/`` and every
    profile's ``hooks/``: Hermes loads the hooks of the folder it serves at gateway start."""
    src = Path(hooks_dir)
    if not src.is_dir():
        print(f"harness: gateway hooks dir not found: {hooks_dir}", file=sys.stderr)
        return 1
    homes = [HERMES_HOOKS, *(p / "hooks" for p in sorted(HERMES_PROFILES.iterdir()) if p.is_dir() and not p.name.startswith("."))] \
        if HERMES_PROFILES.is_dir() else [HERMES_HOOKS]
    for hook in sorted(p for p in src.iterdir() if p.is_dir()):
        for home in homes:
            home.mkdir(parents=True, exist_ok=True)
            _link_or_rename(home / hook.name, hook)
            print(f"linked: {hook.name} → {home / hook.name}")
    return 0


def _link_or_rename(target, source):
    """Create a symlink at ``target`` → ``source``. If target exists as a real
    directory, rename it to ``<target>.pre-split`` first.  Existing symlinks are
    replaced in-place."""
    if target.is_dir() and not target.is_symlink():
        renamed = target.parent / (target.name + ".pre-split")
        target.rename(renamed)
    if target.exists() or target.is_symlink():
        target.unlink()
    os.symlink(str(source.resolve()), str(target))


def link_plugins(plugins_dir):
    """Link each plugin into ``~/.hermes/plugins/<name>/`` (plugin root) and every
    profile's ``~/.hermes/profiles/<name>/plugins/<name>/``.  Existing real
    directories are renamed to ``*.pre-split``."""
    src = Path(plugins_dir)
    if not src.is_dir():
        print(f"harness: plugins dir not found: {plugins_dir}", file=sys.stderr)
        return 1
    HERMES_PLUGINS.mkdir(parents=True, exist_ok=True)
    for plugin_name in sorted(os.listdir(src)):
        plugin_path = src / plugin_name
        if not plugin_path.is_dir():
            continue
        # Global link → plugin root (has plugin.yaml)
        target = HERMES_PLUGINS / plugin_name
        if plugin_path.is_dir():
            _link_or_rename(target, plugin_path)
            print(f"linked: {plugin_name} → {target}")
        # Profile links
        if HERMES_PROFILES.is_dir():
            for profile_dir in sorted(HERMES_PROFILES.iterdir()):
                if not profile_dir.is_dir():
                    continue
                if profile_dir.name.startswith("."):
                    continue
                profile_plugins = profile_dir / "plugins"
                profile_plugins.mkdir(parents=True, exist_ok=True)
                profile_target = profile_plugins / plugin_name
                _link_or_rename(profile_target, plugin_path)
                print(f"linked: {plugin_name} → {profile_target}")
    return 0


def run_workflow_show(machine, name, as_json):
    """`workflow show [<project>]`: the effective document, each value with the layer it comes from."""
    if name is not None and name not in machine.projects:
        raise config.ConfigError(f"no project {name}; projects: {', '.join(machine.projects)}")
    document = machine.projects[name].workflow if name else machine.workflow
    if as_json:
        print(json.dumps({"project": name, "preset": document.preset, "values": document.as_json()}, indent=2))
        return 0
    print(f"workflow of {name or 'the machine'} (preset {document.preset})")
    for path, value, layer in document.rows():
        print(f"{path} = {json.dumps(value)}   ({layer})")
    return 0


def main(argv=None):
    """Runs the command with the board showing the steps of the runs it moves (`run_steps.sync_title`)."""
    before, kanban_run.STEP_HOOK = kanban_run.STEP_HOOK, run_steps.sync_title
    try:
        return run(argv)
    finally:
        kanban_run.STEP_HOOK = before


def reference_of(args):
    """`(loaded settings, Ref)` of `args.reference` (`<repository>#<reference>`); `(None, None)` after saying why it is none."""
    from .engine import refs, settings
    repository = args.reference.rpartition("#")[0]
    try:
        loaded = settings.load(repository, args.config, shipped=shipped.DIR)
        return loaded, refs.parse(loaded, args.reference)
    except (settings.SettingsError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return None, None


def run_engine_facts(args):
    """`engine facts <repository>#<task> [--branch B]`: the facts the engine reads before a decision (read-only)."""
    from .engine import ports, settings
    from .ports.tracker import TrackerError
    from .engine import trackers
    loaded, ref = reference_of(args)
    if ref is None:
        return 2
    repository, number = ref.repository, int(ref.id)
    try:
        tracker, host = trackers.connect(loaded, repository)
        facts = ports.read_facts(tracker, host, number, args.branch, loaded.value(f"repositories.{repository}.base"))
        blockers = tracker.blockers(number)
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    task = facts.task
    print(f"task: #{task.number} {task.title} ({task.state}, status {task.status or 'none'})")
    print(f"blockers: {', '.join(f'#{n}' for n in blockers) or 'none'}")
    for key in ("head", "base", "pr", "checks", "closed"):
        value = getattr(facts, key)
        print(f"{key}: {'none' if value is None else value}")
    return 0


def run_engine_tracker(args):
    """`engine tracker <repository>#<task>`: the task list, the task and its blockers from the repository's tracker (read-only)."""
    from .engine import settings, trackers
    from .ports.tracker import TrackerError
    loaded, ref = reference_of(args)
    if ref is None:
        return 2
    repository, number = ref.repository, int(ref.id)
    try:
        found = trackers.probe(loaded, repository, number)
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    task = found.task
    entries = [(f"#{e.task.number} {e.task.title}" if e.kind == "task" else f"epic {e.epic.id} {e.epic.title}") for e in found.queue]
    print(f"queue: {', '.join(entries) or 'none'}")
    print(f"task: #{task.number} {task.title} ({task.state}, status {task.status or 'none'})")
    print(f"blockers: {', '.join(f'#{n}' for n in found.blockers) or 'none'}")
    return 0


def run_engine_step(args):
    """`engine step <repository>#<task>`: one step of the task's workflow, recorded in its journal."""
    from .engine import run as engine_run, settings
    from .ports.tracker import TrackerError
    loaded, ref = reference_of(args)
    if ref is None:
        return 2
    repository, number = ref.repository, int(ref.id)
    try:
        engine = engine_run.connect(loaded, repository)
        print(engine_run.render(engine_run.step(engine, ref)))
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def engine_of(args):
    """The engine of the reference `args.reference` (`<repository>#<reference>`) and its `Ref`; None and None on a bad one."""
    from .engine import run as engine_run
    loaded, ref = reference_of(args)
    if ref is None:
        return None, None
    return engine_run.connect(loaded, ref.repository), ref


def run_engine_answer(args):
    """`engine answer <reference> <option> [text]`: the owner's answer to the question of the reference, then one step."""
    from .engine import inbox, run as engine_run, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        from .engine import daemon
        if daemon.running(engine.state):        # the daemon moves the task on, under its queue
            qid = inbox.sole_qid(ref.text(), inbox.journal_of(engine, ref).read())
            if qid is None:
                raise inbox.AnswerError(f"nothing is asked of the owner on {args.reference}")
            inbox.answer_qid(engine, qid, args.option, args.text)
            print(f"answered {args.reference}: the daemon moves it on")
        else:
            print(engine_run.render(inbox.answer(engine, ref, args.option, args.text)))
    except inbox.AnswerError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_finding(args):
    """`engine finding add <repository> <file:line> --seen T --why T`: enter a finding once; the daemon starts its workflow."""
    from .engine import findings, run as engine_run, settings
    from .ports.tracker import TrackerError
    try:
        loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
        finding = findings.make(args.location, args.seen, args.why)
        findings.workflow_of(loaded, args.repository)      # refused before anything is connected
        ref, entered = findings.enter(engine_run.connect(loaded, args.repository), finding)
    except ValueError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print(f"{'entered' if entered else 'already entered'} {ref.text()}")
    return 0


def run_engine_repin(args):
    """`engine repin <reference>`: move a task that is asking to the scheme the settings hold now (refused when its recorded path does not hold)."""
    from .engine import inbox, repin, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        found = repin.repin(engine, ref)
        print(f"repinned {args.reference} to {found['hash']}" if found["differs"] else f"{args.reference} is already on {found['hash']}")
    except inbox.AnswerError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_chat(args):
    """`engine chat <reference>`: the agent session of the reference's last role, in the chosen adapter's CLI."""
    from .engine import inbox, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        argv, env, folder = inbox.chat_command(engine, ref)
    except inbox.AnswerError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return subprocess.run(argv, env={**os.environ, **env}, cwd=folder if folder and os.path.isdir(folder) else None).returncode


def engines_of(args):
    """`(loaded settings, state folder, {repository: engine})` of the machine's served repositories."""
    from .engine import daemon, journal
    found = daemon.Daemon(args.config, log=lambda text: print(text, file=sys.stderr))
    return found.loaded, found.state if found.state is not None else journal.state_root(), found.engines()


def running_refs(loaded, state, engines):
    """The references with a started process (agent or check) not finished, whose round runs and has no stop recorded, in journal order."""
    from .engine import refs, run
    from .engine.inbox import last_ended
    from .engine.journal import Journal
    found = []
    for repository, name in Journal.all(state):
        engine = engines.get(repository)
        if engine is None:
            continue
        try:
            ref = refs.of_name(loaded, repository, name)
        except ValueError:
            continue
        entries = Journal(repository, name, state).read()
        live = entries[last_ended(entries) + 1:]
        if run.runs_something(engine, ref) and run.running_handles(live) and not run.stopping_of(entries):
            found.append(ref)
    return found


def owner_action(engine, ref, path, direct, doing):
    """An owner's action on a task: `POST path` to the running daemon's local listener, else `direct(engine, ref)` on the state."""
    from .engine import api, daemon
    if daemon.running(engine.state):
        try:
            api.ask_local(engine.loaded, path, {"ref": ref.text()})
            return
        except api.LocalRefused:
            raise
        except OSError as error:
            print(f"engine: the daemon is running but does not answer ({error}): {doing} {ref.text()} on the state", file=sys.stderr)
    direct(engine, ref)


def run_engine_restart(args):
    """`engine restart <reference>`: the owner starts a task that ended by their stop again, through the running daemon's local listener,
    else `inbox.restart_task` on the state. Exit 1 naming the reference when its last round did not end by the stop."""
    from .engine import api, inbox, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        try:
            owner_action(engine, ref, "/api/task/restart", inbox.restart_task, "restarting")
        except (inbox.AnswerError, api.LocalRefused) as error:
            print(f"engine: {ref.text()}: {error}", file=sys.stderr)
            return 1
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print(f"restarted {ref.text()}")
    return 0


def run_engine_stop(args):
    """`engine stop <reference>` / `engine stop --all`: the owner's stop of a running task, through the running daemon's local listener, else
    `inbox.stop_task` on the state. One line per stopped reference; exit 1 naming the reference on a refusal."""
    from .engine import api, inbox, settings
    from .ports.tracker import TrackerError
    if bool(args.reference) == bool(args.all):
        print("engine: name one reference, or --all", file=sys.stderr)
        return 2
    code = 0
    try:
        if args.all:
            loaded, state, engines = engines_of(args)
            wanted = [(engines[ref.repository], ref) for ref in running_refs(loaded, state, engines)]
        else:
            engine, ref = engine_of(args)
            if engine is None:
                return 2
            wanted = [(engine, ref)]
        for engine, ref in wanted:
            try:
                owner_action(engine, ref, "/api/task/stop", inbox.stop_task, "stopping")
            except (inbox.AnswerError, api.LocalRefused) as error:
                print(f"engine: {ref.text()}: {error}", file=sys.stderr)
                code = 1
                continue
            print(f"stopped {ref.text()}")
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return code


def run_engine_daemon(args):
    """`engine daemon`: keep the queue, notice changes and move workflows on, in the foreground until stopped."""
    from .engine import daemon, settings
    from .ports.tracker import TrackerError
    try:
        return daemon.run_daemon(args.config)
    except daemon.AlreadyRunning as error:
        print(error, file=sys.stderr)
        return 1
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_funnel(args):
    """`engine funnel on|off|status`: the Tailscale Funnel in front of the public listener."""
    from .engine import funnel, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        command = funnel.argv(args.funnel_action, loaded)
        done = funnel.execute(command)
    except (settings.SettingsError, OSError, subprocess.SubprocessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print((done.stdout or "").rstrip())
    if done.returncode:
        print((done.stderr or "").rstrip(), file=sys.stderr)
        return done.returncode
    if args.funnel_action != "status" and loaded.value("funnel.enabled") != (args.funnel_action == "on"):
        print(f"note: the daemon sets the Funnel from funnel.enabled at its start; set funnel.enabled = "
              f"{str(args.funnel_action == 'on').lower()} in {loaded.files[settings.MACHINE]} to keep this", file=sys.stderr)
    return 0


def run_engine_adapter(args):
    """`engine adapter check <name> --repository <r>`: every method of the ports the adapter serves, one line each (exit 1 on a failure)."""
    from .engine import adapter_check, settings
    try:
        loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
        lines = adapter_check.check(loaded, args.name, args.repository, args.task, args.pr, args.write)
    except adapter_check.Refused as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    for one in lines:
        print(f"{one.port}.{one.method}: {one.outcome}" + (f" ({one.detail})" if one.detail else ""))
    return 1 if any(one.outcome == adapter_check.FAILED for one in lines) else 0


def run_engine_webhook(args):
    """`engine webhook on|off|status <repository>`: the repository's webhook on its code host (the owner's command; the daemon never runs it).
    `on` also sets `repositories.<name>.webhooks.<provider>` in the machine's engine.toml, `off` resets it."""
    from .engine import machine_file, settings, webhooks
    from .engine.adapters import github
    try:
        loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
        provider = webhooks.provider_of(loaded, args.repository)
        if provider is None:
            print(f"engine: repositories.{args.repository}.code_host is {loaded.repository_value(args.repository, 'code_host')!r}, which has no webhooks",
                  file=sys.stderr)
            return 1
        url = webhooks.url_of(loaded, provider)
        if url is None:
            print("engine: web.api_url (the Funnel URL, machine layer) is not set: the host has nowhere to deliver", file=sys.stderr)
            return 1
        http, slug = webhooks.connect(loaded, args.repository), webhooks.PROVIDERS[provider].slug_of(loaded, args.repository)
        key = f"webhooks.{provider}"
        if args.webhook_action == "status":
            found = webhooks.status(http, slug, url, provider)
            print(f"{slug}: " + ("no webhook to " + url if found is None else
                                f"webhook {found['id']} to {url}, {'active' if found['active'] else 'inactive'}, "
                                f"{'events as shipped' if found['current'] else 'events or settings differ: run `on`'} ({', '.join(found['events'])})"))
            print(f"repositories.{args.repository}.{key} = {str(loaded.repository_value(args.repository, key)).lower()}")
            return 0
        if args.webhook_action == "on":
            print(f"{slug}: webhook {webhooks.on(http, slug, url, webhooks.secret(loaded), provider)} ({url})")
        else:
            print(f"{slug}: webhook {webhooks.off(http, slug, url, provider)} ({url})")
        wanted = args.webhook_action == "on"
        if loaded.repository_value(args.repository, key) != wanted:
            file = settings.engine_file(loaded.files[settings.MACHINE])
            keys = ("repositories", args.repository, "webhooks", provider)
            machine_file.transaction(file, machine_file.read(file)[1], lambda text: machine_file.apply(text, [machine_file.Change(keys, wanted)]))
            print(f"set repositories.{args.repository}.{key} = {str(wanted).lower()} in {file}")
    except (settings.SettingsError, machine_file.Stale, machine_file.Unsupported, OSError, github.GitHubError, tracker.TrackerError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_open(args):
    """`engine open`: the standalone window, the default browser at the local listener with the token in the fragment."""
    from .engine import api, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        url = f"http://{api.HOST}:{loaded.value('api.port')}/#auth={api.token(loaded)}"
    except (settings.SettingsError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.run([opener, url], check=True)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"engine: could not run {opener}: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_endpoint(args):
    """`engine endpoint --json`: where the local API is and which file holds its token (never the token itself)."""
    from .core import legacy
    from .engine import settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        print(json.dumps({"api": f"http://127.0.0.1:{loaded.value('api.port')}",
                          "token_file": str(legacy.file(Path(loaded.value("api.token_file")).expanduser())),
                          "answer_wait": loaded.value("inbox.answer_wait")}))      # how long the API may hold an answer
    except (settings.SettingsError, OSError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


def run_engine_install(args):
    """`engine install`: write the user systemd unit `vataga-engine.service`; nothing is enabled or started."""
    from .engine import daemon
    file = daemon.install(args.config, args.unit_dir)
    print(f"wrote {file}\nstart it with: systemctl --user daemon-reload && systemctl --user enable --now {daemon.UNIT}")
    return 0


def run_engine_setup(args):
    """`engine setup --host hermes`: `telegram.via = "hermes"` into the machine's engine.toml, only when the file does not set
    `telegram.via` yet; an explicit value is never overwritten."""
    import tomllib
    from .engine import machine_file, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        file = settings.engine_file(args.config)
        try:
            present = "via" in tomllib.loads(file.read_text()).get("telegram", {})
        except FileNotFoundError:
            present = False
        if present:
            print(f"engine: telegram.via is set in {file}: left as it is")
            return 0
        machine_file.set_values(file, {"via": args.host}, loaded.value("api.edit_retries"), table="telegram")
    except (settings.SettingsError, machine_file.Busy, machine_file.Unsupported, OSError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print(f"engine: telegram.via = {args.host!r} written to {file}")
    return 0


def run_engine_lists(args):
    """`engine tasks|queue|inbox|report`: the running daemon's local API answers; with none (or none that answers), the lists are built
    from the journals and `<state>/daemon/facts.json` (with the time of the last read). Neither asks the tracker or the code host."""
    from .engine import api, daemon, inbox, journal, settings, store, take
    from .engine import run as engine_run
    from .engine.daemon import Row
    from .ports.tracker import TrackerError
    try:
        found = daemon.Daemon(args.config, log=lambda text: print(text, file=sys.stderr))
        asked = None
        if daemon.running(found.state):
            path = {"tasks": "/api/tasks", "queue": "/api/queue", "inbox": "/api/inbox",
                    "report": "/api/report" + (f"?week={week}" if (week := getattr(args, "week", None)) else "")}[args.action]
            try:
                asked = api.ask_local(found.loaded, path)
            except OSError as error:
                print(f"engine: the daemon is running but does not answer ({error}): listing from the files", file=sys.stderr)
        if asked is not None:
            tasks = lambda rows: [Row(r["ref"], r["title"], r["step"], r["state"], r["since"] or "", r["last_output"] or "", r["pr"] or "none",
                                      r["workflow"], r["id"], r["number"]) for r in rows]
            if args.action == "tasks":
                lines = daemon.render_tasks(tasks(asked))
            elif args.action == "queue":
                lines = daemon.render_queue(found.loaded, tasks(asked["tasks"]), asked)
            elif args.action == "inbox":
                lines = inbox.render([inbox.Item(i["ref"], i["id"], i["title"], i["step"], i["options"], i["pr"], i["output"] or "", i["head"],
                                                 i["workflow"], i["number"], branch=i["branch"] or "", qid=i["qid"]) for i in asked]) or ["the inbox is empty"]
            else:
                lines = json.dumps(asked, indent=2).splitlines()
        else:
            state = found.state if found.state is not None else journal.state_root()
            facts = store.load(state).references
            lines = [f"last read: {store.read_time(facts)} (from {store.path_of(state)}; no daemon answers)"]
            if args.action in ("tasks", "queue"):
                rows = daemon.task_rows(found.loaded, found.engines(), state, facts)
                lines += (daemon.render_queue(found.loaded, rows, take.report(found.loaded, found.engines(), store.load(state).queues))
                          if args.action == "queue" else daemon.render_tasks(rows))
            elif args.action == "inbox":
                engines = {}

                def engine_of_repository(repository):
                    if repository not in engines:
                        try:
                            engines[repository] = engine_run.connect(settings.load(repository, args.config, shipped=shipped.DIR), repository)
                        except (settings.SettingsError, TrackerError, OSError, ValueError) as error:
                            print(f"engine: {repository}: {error}", file=sys.stderr)
                            engines[repository] = None
                    return engines[repository]
                lines += inbox.render(inbox.listing(state, engine_of_repository, facts.get)) or ["the inbox is empty"]
            else:
                status, body = api.weekly(found.loaded, state, facts, getattr(args, "week", None))
                if status != 200:
                    print(f"engine: {body['error']}", file=sys.stderr)
                    return 1
                lines += json.dumps(body, indent=2).splitlines()
    except (settings.SettingsError, TrackerError, OSError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def run_engine_command(args):
    """`engine role-probe`, `engine settings show`, `engine facts` and `engine step`: all read the engine's layered settings."""
    from .engine import probe, settings
    try:
        if args.action == "facts":
            return run_engine_facts(args)
        if args.action == "tracker":
            return run_engine_tracker(args)
        if args.action == "step":
            return run_engine_step(args)
        if args.action == "daemon":
            return run_engine_daemon(args)
        if args.action == "install":
            return run_engine_install(args)
        if args.action == "open":
            return run_engine_open(args)
        if args.action == "endpoint":
            return run_engine_endpoint(args)
        if args.action == "funnel":
            return run_engine_funnel(args)
        if args.action == "webhook":
            return run_engine_webhook(args)
        if args.action == "adapter":
            return run_engine_adapter(args)
        if args.action == "setup":
            return run_engine_setup(args)
        if args.action in ("queue", "tasks", "inbox", "report"):
            return run_engine_lists(args)
        if args.action == "answer":
            return run_engine_answer(args)
        if args.action == "repin":
            return run_engine_repin(args)
        if args.action == "stop":
            return run_engine_stop(args)
        if args.action == "restart":
            return run_engine_restart(args)
        if args.action == "finding":
            return run_engine_finding(args)
        if args.action == "chat":
            return run_engine_chat(args)
        if args.action == "providers":
            from .engine import providers
            loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
            from .engine.journal import state_root
            return providers.report([args.role] if args.role else loaded.names("roles"), loaded, state=state_root())
        if args.action == "settings":
            print("\n".join(settings.load(args.repository, args.config, shipped=shipped.DIR).lines()))
            return 0
        if args.action == "scheme":
            from .engine import scheme_cli
            loaded_for = lambda repository: settings.load(repository, args.config, shipped=shipped.DIR)
            if args.scheme_action == "check":
                return scheme_cli.check(loaded_for, args.repository, sys.stdout)
            return scheme_cli.show(loaded_for, args.repository, args.workflow, sys.stdout)
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
    except settings.SettingsError as error:
        print(f"engine: {error}", file=sys.stderr)
        if args.action == "scheme":
            print(f"path={error.path} key={error.key} repository={error.repository or args.repository}", file=sys.stderr)
        return 2
    provider, _, name = args.model.partition(":")
    if not name:
        print(f"engine: --model is provider:model, not {args.model!r}", file=sys.stderr)
        return 2
    if args.role not in loaded.names("roles"):
        print(f"engine: no role {args.role!r} in the settings (known: {', '.join(loaded.names('roles'))})", file=sys.stderr)
        return 2
    if provider not in loaded.names("providers"):
        print(f"engine: no provider {provider!r} in the settings (known: {', '.join(loaded.names('providers'))})", file=sys.stderr)
        return 2
    return probe.run(args.role, args.model, args.folder, loaded, effort=args.effort)


def run(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["run-until"]:
        return run_until.main(argv[1:])   # its own options, a command after `--`
    if argv[:1] == ["connect"]:
        return connect_project.main(argv[1:])
    if argv[:1] == ["hook"] and len(argv) > 1 and not argv[1].startswith("-"):
        name = argv[1]
        if name not in HOOK_MODULES:
            print(f"harness: unknown hook {name!r}; known: {', '.join(HOOK_MODULES)}", file=sys.stderr)
            return 2
        if name in client_hooks.HOOKS:
            return client_hooks.HOOKS[name](argv[2:])   # a hook needs no machine config
    parser = argparse.ArgumentParser(prog=command_names.invoked(), description="Runs tracker cards on the Hermes Kanban board and reports the subscription limits.")
    parser.add_argument("--config", default=str(config.default_path()), help="machine config (TOML)")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="limit windows of every pool and whether it may take a turn")
    status.add_argument("--json", action="store_true")
    spend = commands.add_parser("report", help="tokens per 1%% of each limit window, per pool and model")
    spend.add_argument("projects", nargs="*", help="projects of the machine config (default: all)")
    spend.add_argument("--days", type=float, default=7, help="span to count (default: 7 days)")
    spend.add_argument("--json", action="store_true", help="the rows as JSON (what --also reads from another machine)")
    spend.add_argument("--also", action="append", default=[], metavar="HOST",
                       help="ssh host with its own harness: add its rows, one table with a machine column")
    spend.add_argument("--by", default="pool,model", help="comma list of turn fields to group by: pool, model, "
                       "role, effort (default: pool,model)")
    tick = commands.add_parser("tick", help="everything the harness does by itself: deliver finished runs, start the "
                               "ready cards of the projects' epics as the work mode allows (every trigger calls this)")
    tick.add_argument("--dry-run", action="store_true", help="print what would start; deliver and start nothing")
    tick.add_argument("--json", action="store_true", help="with --dry-run: the queue as JSON, for the desktop tab")
    tick.add_argument("--lock-fd", type=int, help="file descriptor of a lock the caller took (held while the tick runs)")
    reconcile_parser = commands.add_parser("reconcile", help="re-check every live run and queued entry through events, "
                                           "dispatch them, then start the ready cards and run the jobs (what the timer runs)")
    reconcile_parser.add_argument("--lock-fd", type=int, help="file descriptor of a lock the caller took (kept across a restart)")
    timer = commands.add_parser("timer", help="set the cron job harness-tick to reconcile_every and the reconcile script")
    timer.add_argument("--show", action="store_true", help="print the schedule the job has now")
    draft = commands.add_parser("review-draft", help="register a drafted review of a colleague's PR; it is posted "
                                "after the owner's Yes (approval post_review)")
    draft.add_argument("--repo", required=True)
    draft.add_argument("--pr", type=int, required=True)
    draft.add_argument("--sha", required=True, help="the head the review was written for")
    draft.add_argument("--review", required=True, help="the draft as JSON (colleague_reviews.py)")
    draft.add_argument("--run", help="the board run that wrote the draft (its id, from its brief); the cron job gives none")
    draft.add_argument("--author", required=True)
    draft.add_argument("--title", required=True)
    draft.add_argument("--summary", required=True, help="verdict and blocker count, for the owner's question")
    hist = commands.add_parser("history", help="one page of the read-only history of a task or a colleague PR review (JSON)")
    hist.add_argument("kind", choices=history_view.KINDS)
    hist.add_argument("project")
    hist.add_argument("ref", type=int, help="the card number (task) or the PR number (review)")
    hist.add_argument("--after", help="the cursor the previous page returned")
    hist.add_argument("--limit", type=int, help=f"events per page (1 to {history_view.MAX_LIMIT})")
    hist.add_argument("--question", help="show the events of exactly this owner question")
    hist.add_argument("--json", action="store_true", help="accepted for the plugin API; the output is always JSON")
    talk = commands.add_parser("discussion", help="the draft of a separate discussion with an orchestrator about a task or a colleague PR review (JSON, read-only)")
    talk.add_argument("kind", choices=history_view.KINDS)
    talk.add_argument("project")
    talk.add_argument("ref", type=int, help="the card number (task) or the PR number (review)")
    talk.add_argument("--json", action="store_true", help="accepted for the plugin API; the output is always JSON")
    flow = commands.add_parser("workflow", help="the workflow document: the limits and merge settings of a project")
    flow.add_argument("action", choices=("show",))
    flow.add_argument("project", nargs="?", help="a project of the machine config (default: the machine's own document)")
    flow.add_argument("--json", action="store_true", help="the values as JSON, each with its layer")
    setting = commands.add_parser("project-setting", help="one push rule of a project (what its pre-push hook reads)")
    setting.add_argument("project")
    setting.add_argument("key", choices=("remote", "commit_author", "card_max_lines", "card_forbidden"))
    check = commands.add_parser("doctor", help="check every integration against the live system (doctor.py)")
    path = commands.add_parser("path", help="print the folder of the harness clone that holds the named files")
    path.add_argument("name", help=f"one of: {', '.join(CLONE_PATHS)}")
    retro = commands.add_parser("retro", help="the retro's review data: collect it, report what waits, read and keep it "
                                "through the retro store (design §4)")
    retro_actions = retro.add_subparsers(dest="action", required=True)
    for name, text in (("collect", "fetch what is new for every source (pull request comments, owner messages)"),
                       ("status", "what waits for the retro")):
        one = retro_actions.add_parser(name, help=text)
        one.add_argument("--project", help="only this project")
        if name == "collect":
            one.add_argument("--repo", help="only this GitHub repository (OWNER/NAME)")
        else:
            one.add_argument("--json", action="store_true", help="machine-readable")
    read = retro_actions.add_parser("read", help="the rows of an event kind, one JSON object per line")
    read.add_argument("kind", help="pr_comment, owner_correction, role_report, review_round, ...")
    read.add_argument("--project", help="only this project")
    read.add_argument("--unassessed", action="store_true", help="only rows no finding cites")
    led = retro_actions.add_parser("ledger", help="a ledger (`sources`, `findings`): get, put (replace) or add from stdin")
    led.add_argument("ledger_action", choices=("get", "put", "add"))
    led.add_argument("key")
    retro_actions.add_parser("report", help="store the report on stdin").add_argument("name")
    commands.add_parser("watch", help="watch GitHub (the owner's notifications, the projects' repository events) and "
                        "run a tick when something changes; runs until stopped (a user service)")
    poll = commands.add_parser("poll", help="read the cards of the queued epics and of the runs and append the card.* "
                               "events of what changed; the tick does it every poll_every, the watch after a change")
    poll.add_argument("--force", action="store_true", help="poll now, whatever poll_every says")
    note = commands.add_parser("notify", help="send the owner a message through the machine's owner channel")
    note.add_argument("text", nargs="?")
    mode = commands.add_parser("mode", help="the work mode: when tick may start new cards")
    mode_actions = mode.add_subparsers(dest="action", required=True)
    mode_actions.add_parser("show", help="the mode in force and what runs").add_argument("--json", action="store_true")
    mode_set = mode_actions.add_parser("set", help="switch the mode (started cards always finish)")
    mode_set.add_argument("kind", choices=modes.KINDS)
    mode_set.add_argument("--max-active", type=int, default=2, help="cards at once (1..4, default 2)")
    mode_set.add_argument("--start", help="window start, HH:MM")
    mode_set.add_argument("--end", help="window end, HH:MM")
    mode_set.add_argument("--every", type=int, help="window: minutes between two starts")
    mode_set.add_argument("--today", action="store_true", help="until midnight, then back to the mode before")
    ctl = commands.add_parser("controls", help="the owner's controls: queue, jobs, approvals (the desktop tab edits them)")
    ctl_actions = ctl.add_subparsers(dest="action", required=True)
    ctl_actions.add_parser("show", help="the controls in force").add_argument("--json", action="store_true")
    ctl_actions.add_parser("set", help="apply a JSON change: {\"queue\": [...]} | {\"jobs\": {...}} | "
                           "{\"approvals\": {...}}").add_argument("change")
    ctl_actions.add_parser("migrate", help="move the queue, skip, policy.priority and approvals.merge of controls.json into "
                           "the queue store and the workflow settings, once (the rest stays in the file)")
    queue = commands.add_parser("queue", help="the work queue's one-time moves")
    queue_actions = queue.add_subparsers(dest="action", required=True)
    queue_adopt_parser = queue_actions.add_parser("adopt", help="hand a job's work to the queue entries and remove the job")
    queue_adopt_parser.add_argument("what", choices=["colleague-reviews"])
    commands.add_parser("stop", help="take no new cards (`[queue] intake = off`); running runs end as the project's `stop.running` says")
    commands.add_parser("start", help="take new cards again (`[queue] intake = on`)")
    item = commands.add_parser('item', help='list and settle open items')
    item_actions = item.add_subparsers(dest='action', required=True)
    item_list = item_actions.add_parser('list')
    item_list.add_argument('subject', nargs='?')
    item_list.add_argument('--open', action='store_true')
    item_list.add_argument('--waiting', action='store_true')
    item_list.add_argument('--json', action='store_true')
    item_mark = item_actions.add_parser('mark')
    item_mark.add_argument('subject')
    item_mark.add_argument('id')
    item_mark.add_argument('status', choices=('done', 'not-doing'))
    item_mark.add_argument('detail')
    item_mark.add_argument('--by', default='owner')
    item_answer = item_actions.add_parser('answer')
    item_answer.add_argument('subject')
    item_answer.add_argument('id')
    item_answer.add_argument('qid', nargs='?')
    item_answer.add_argument('text')
    trk = commands.add_parser("tracker", help="the tracker's epics and open cards, for the queue picker")
    trk_actions = trk.add_subparsers(dest="action", required=True)
    for name, text in (("epics", "the project's epics"), ("cards", "the project's open cards")):
        one = trk_actions.add_parser(name, help=text)
        one.add_argument("project")
        one.add_argument("--json", action="store_true")
    move = trk_actions.add_parser("set-status", help="move a card to a status through the project's tracker")
    move.add_argument("project")
    move.add_argument("number", type=int)
    move.add_argument("status")
    eng = commands.add_parser("engine", help="the engine's own commands")
    eng_actions = eng.add_subparsers(dest="action", required=True)
    probe = eng_actions.add_parser("role-probe", help="run one role once as an agent in a folder and print its verdict and session")
    probe.add_argument("--role", required=True)
    probe.add_argument("--model", required=True, metavar="PROVIDER:MODEL")
    probe.add_argument("--folder", required=True)
    probe.add_argument("--effort", default=None, help="reasoning effort (default: the role's setting, else medium)")
    eng_facts = eng_actions.add_parser("facts", help="read the facts of a task and its PR from GitHub (read-only)")
    eng_facts.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_facts.add_argument("--branch", default=None, help="the task's branch: its PR, head and checks are read too")
    eng_tracker = eng_actions.add_parser("tracker", help="read the task list, a task and its blockers from the repository's tracker, a plugin's too (read-only)")
    eng_tracker.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_step = eng_actions.add_parser("step", help="read the facts and the journal, decide, do one step of the task and record it")
    eng_step.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_actions.add_parser("daemon", help="keep the queue, notice changes and move workflows on (foreground; the unit runs this)")
    eng_funnel = eng_actions.add_parser("funnel", help="the Tailscale Funnel in front of the public listener: on, off or status")
    eng_funnel.add_argument("funnel_action", choices=["on", "off", "status"])
    eng_adapter = eng_actions.add_parser("adapter", help="an adapter program (adapters.<name>) against the ports it serves")
    eng_adapter.add_argument("adapter_action", choices=["check"])
    eng_adapter.add_argument("name")
    eng_adapter.add_argument("--repository", required=True)
    eng_adapter.add_argument("--task", type=int, default=None, help="the task the reads use (default: the first of the queue)")
    eng_adapter.add_argument("--pr", type=int, default=None, help="the pull request the reads use (default: the first open one)")
    eng_adapter.add_argument("--write", action="store_true", help="in a sandbox repository: split the task, set the child's status, close it")
    eng_webhook = eng_actions.add_parser("webhook", help="the repository's webhook on its code host that wakes the daemon: on, off or status")
    eng_webhook.add_argument("webhook_action", choices=["on", "off", "status"])
    eng_webhook.add_argument("repository")
    eng_setup = eng_actions.add_parser("setup", help="set up the engine for the agent host that runs it: telegram.via in the machine's engine.toml, only when it is not set there")
    eng_setup.add_argument("--host", required=True, choices=["hermes"])
    eng_endpoint = eng_actions.add_parser("endpoint", help="print where the local API is and the token file's path, as JSON (never the token)")
    eng_endpoint.add_argument("--json", action="store_true", help="accepted for symmetry: the output is always JSON")
    eng_actions.add_parser("open", help="open the page in the default browser, signed in to the local daemon")
    eng_install = eng_actions.add_parser("install", help="write the user systemd unit vataga-engine.service (nothing is started)")
    eng_install.add_argument("--unit-dir", default=None, help="where to write it (default: ~/.config/systemd/user)")
    eng_actions.add_parser("queue", help="the queue: mode, parallel and the tasks in the owner's order")
    eng_actions.add_parser("tasks", help="each task: its step, since when, the last agent output, its PR")
    eng_actions.add_parser("inbox", help="what the engine asks of the owner: task, step, question, options, PR, last output")
    eng_actions.add_parser("report", help="the week's merges, ends, rounds and owner answers").add_argument("--week", default=None, help="YYYY-Www (default: this week)")
    eng_answer = eng_actions.add_parser("answer", help="answer a task's question, then run one step of it")
    eng_answer.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_answer.add_argument("option")
    eng_answer.add_argument("text", nargs="?", default=None, help="a text for the worker or the record")
    eng_repin = eng_actions.add_parser("repin", help="move a task that is asking to the scheme the settings hold now")
    eng_repin.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_stop = eng_actions.add_parser("stop", help="stop a task's running agent or check (or every running one with --all)")
    eng_stop.add_argument("reference", nargs="?", default=None, metavar="REPOSITORY#TASK")
    eng_stop.add_argument("--all", action="store_true", help="every reference with a running agent or check")
    eng_restart = eng_actions.add_parser("restart", help="start a task that ended by the owner's stop again, from its first node")
    eng_restart.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_finding = eng_actions.add_parser("finding", help="findings: add one (`finding add`), entered once; the workflow of the settings starts on it")
    eng_finding.add_argument("finding_action", choices=["add"])
    eng_finding.add_argument("repository")
    eng_finding.add_argument("location", metavar="FILE:LINE")
    eng_finding.add_argument("--seen", required=True, help="what was seen")
    eng_finding.add_argument("--why", required=True, help="why it looks wrong")
    eng_chat = eng_actions.add_parser("chat", help="open the agent session of a task in Hermes")
    eng_chat.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_providers = eng_actions.add_parser("providers", help="for each role, which model is within its provider's limits (read-only)")
    eng_providers.add_argument("--role", default=None, help="one role (default: every role)")
    eng_providers.add_argument("--repository", default=None, help="the settings repository's layer to read too")
    eng_settings = eng_actions.add_parser("settings", help="the engine's settings")
    eng_settings.add_argument("settings_action", choices=["show"], help="show: every value with its layer")
    eng_settings.add_argument("repository")
    eng_scheme = eng_actions.add_parser("scheme", help="the schemes of a repository's workflows: check (counts, facts, host needs, warnings) or show (edges with their layer)")
    eng_scheme.add_argument("scheme_action", choices=["check", "show"])
    eng_scheme.add_argument("repository")
    eng_scheme.add_argument("workflow", nargs="?", default=None, help="show: the workflow")
    kb = commands.add_parser("kanban", help="one tracker card on the Hermes Kanban board: worker, reviewer, then PR")
    kb_actions = kb.add_subparsers(dest="action", required=True)
    kb_start = kb_actions.add_parser("start", help="worktree on the PR branch, prepare, the board task")
    kb_start.add_argument("project")
    kb_start.add_argument("number", type=int)
    kb_start.add_argument("--on", metavar="RUN", help="stack on a run whose PR is open (e.g. acme-1511)")
    kb_start.add_argument("--on-pr", default="", metavar="N[,N]",
                          help="stack on open PRs (e.g. 455,456): branch from the lowest, merge the others in")
    kb_start.add_argument("--worker", metavar="PROFILE", help="the writer's profile (default: the least busy pool)")
    kb_start.add_argument("--reviewer", metavar="PROFILE",
                          help="the reviewer's profile (default: the least busy pool of another family)")
    kb_fix = kb_actions.add_parser("fix-pr", help="our open PR's review threads: assess and fix on its branch")
    kb_fix.add_argument("project")
    kb_fix.add_argument("pr", type=int)
    kb_fix.add_argument("--worker", metavar="PROFILE", help="the writer's profile (default: the least busy pool)")
    kb_fix.add_argument("--reviewer", metavar="PROFILE",
                        help="the reviewer's profile (default: the least busy pool of another family)")
    kb_actions.add_parser("publish", help="a verified fix run whose open threads the orchestrator decided: push the "
                          "fixes, post replies, ask reviewers again").add_argument("run")
    kb_accept = kb_actions.add_parser("accept", help="the orchestrator's decision to accept a PR head: `orchestrator:accept` "
                                      "on that head, which `merge.requires` may list")
    kb_accept.add_argument("run")
    kb_accept.add_argument("head", help="the full SHA of the PR head")
    kb_actions.add_parser("deliver", help="board task done: verify, push, open the PR").add_argument("run")
    kb_actions.add_parser("show", help="the run's state").add_argument("run")
    kb_history = kb_actions.add_parser("history", help="the ordered history of a card and its fix, sync and QA runs (JSON, read-only)")
    kb_history.add_argument("project")
    kb_history.add_argument("number", type=int)
    sweep = kb_actions.add_parser("sweep", help="deliver every run whose board task is done (for cron)")
    sweep.add_argument("--lock", help="lock file path to clean up after the sweep")
    sweep.add_argument("--lock-fd", type=int, help="file descriptor to lock (held for sweep lifetime)")
    kb_actions.add_parser("blocked", help="runs whose board task waits for an answer (JSON; empty when none)")
    kb_list = kb_actions.add_parser("list", help="every kanban run of every project")
    kb_list.add_argument("--json", action="store_true", help="the runs as the desktop card shows them")
    kb_list.add_argument("--all", action="store_true", help="with --json: published runs too")
    inbox = commands.add_parser("events", help="the event inbox: run (handle what is in it), list, show")
    inbox.add_argument("action", choices=("run", "list", "show"))
    inbox.add_argument("id", nargs="?", help="show: the event id")
    inbox.add_argument("--json", action="store_true", help="list: the events as JSON")
    requeue = commands.add_parser("board-requeue", help="put a board task the unblock-loop breaker parked in "
                                  "triage back in the work pool")
    requeue.add_argument("args", nargs="*", metavar="task-id")
    commands.add_parser("weekly-report", help="write the week's spend report to ~/.hermes/harness-reports/")
    hook = commands.add_parser("hook", help="fire a client or board hook (JSON on stdin)")
    hook.add_argument("name", help="the hook: board-done, " + ", ".join(client_hooks.HOOKS))
    hook.add_argument("hook_args", nargs="*", help="the hook's own arguments")
    commands.add_parser("connect", help="connect a project or task worktree to the config repository: "
                        "skills, roles, client hooks, AGENTS.md (--canonical PATH for a worktree)", add_help=False)
    commands.add_parser("run-until", help="run a long action until its first decisive outcome", add_help=False)
    install = commands.add_parser("install", help="install the harness package and link plugins into ~/.hermes/plugins/ and every profile")
    install.add_argument("--no-plugins", action="store_true",
                         help="only install the harness package, skip plugin linking")
    install.add_argument("--from-worktree", action="store_true",
                         help="allow installation from a worktree instead of the main clone")
    install.add_argument("--plugins-dir", default=None,
                         help="path to the plugins source directory (default: ../plugins in the harness clone)")
    update = commands.add_parser("update", help="install the clone's HEAD as a version of vataga beside the running ones and switch to it")
    update.add_argument("--switch", action="store_true", help="switch to the new version now (when vataga is idle), whatever `update.apply` says")
    update.add_argument("--clone", default=None, help="the clone to install from (default: the one the installed versions came from)")
    args = parser.parse_args(argv)
    handover.use(args.config)       # the engine's machine file is the one beside this command's machine file
    invoked_with[:] = list(sys.argv[1:] if argv is None else argv)
    if args.command in ("tick", "reconcile") and not getattr(args, "dry_run", False) \
            or (args.command == "events" and args.action == "run"):
        work_under_current_version(list(invoked_with), getattr(args, "lock_fd", None))

    # These need no machine configuration of their own (weekly-report hands its config on to `report`).
    if args.command == "engine":
        return run_engine_command(args)
    if args.command == "board-requeue":
        return board_requeue.run(args.args)
    if args.command == "weekly-report":
        print(weekly_report.run(Path.home(), ["--config", args.config]))
        return 0
    if args.command == "hook":
        return run_hook(args)
    if args.command == "path":
        return run_path(args.name)
    if args.command == "install":
        return run_install(args)

    try:
        machine = config.load(args.config)
        if machine.retro:
            from .retro.registry import make_store
            try:
                make_store(machine)
            except Exception as error:      # a store that is away: retro still collects into the outbox
                if args.command != "retro":
                    raise
                print(f"harness: retro store not reachable: {error}", file=sys.stderr)
        tracker.load_plugins(machine.tracker_plugins)
        alarms.sink = notifier(machine)
        if args.command == "update":
            return run_update(args, machine)
        if args.command == 'item':
            return run_item_command(args, machine)
        if args.command == "kanban":
            return run_kanban_command(args, machine)
        if args.command == "events":
            return run_events_command(args, machine)
        if args.command == "history":
            return run_history_command(args, machine)
        if args.command == "discussion":
            return run_discussion_command(args, machine)
        if args.command == "review-draft":
            problem = colleague_reviews.head_problem(args.repo, args.pr, args.sha)
            if problem:
                print(f"review-draft: {problem}; nothing registered", file=sys.stderr)
                return 1
            colleague_reviews.add(REVIEW_DRAFTS, repo=args.repo, pr=args.pr, sha=args.sha, review_file=args.review,
                                  author=args.author, title=args.title, summary=args.summary,
                                  origin=colleague_reviews.origin_from_env(os.environ), run=args.run)
            subprocess.Popen([*versions.command_argv(), "hook", "board-done"],   # ask now
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=versions.child_env(os.environ))
            return 0
        if args.command == "workflow":
            return run_workflow_show(machine, args.project, args.json)
        if args.command == "project-setting":
            if args.project not in machine.projects:
                raise config.ConfigError(f"no project {args.project}; projects: {', '.join(machine.projects)}")
            value = getattr(machine.projects[args.project], args.key)
            print(" ".join(value) if isinstance(value, (tuple, list)) else (value if value is not None else ""))
            return 0
        if args.command == "retro":
            return collect.run(args, machine) if args.action in ("collect", "status") else workflow.run(args, machine)
        if args.command == "watch":
            return watch.run(machine, config=args.config)
        if args.command == "poll":
            poll_cards(machine, mode_path(args.config), force=args.force)
            return 0
        if args.command == "doctor":
            result = doctor.run(doctor.checks(machine, controls_path(args.config)))
            for problem in result["problems"]:
                print(f"{'✗' if problem['blocking'] else '!'} {problem['name']}: {problem['detail']}")
            print("ok" if not result["problems"] else ("new cards stop" if result["stop"] else "warnings only"))
            return 1 if result["stop"] else 0
        if args.command == "tick":
            if args.lock_fd is not None:
                import fcntl
                fcntl.flock(args.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                return run_tick(machine, notifier(machine), args.dry_run, mode_path(args.config),
                                as_json=args.json and args.dry_run, lock_fd=args.lock_fd, config_path=args.config)
            except Exception as error:
                alarms.report(f"tick crashed: {type(error).__name__}: {error}")
                return 1
        if args.command == "reconcile":
            return run_reconcile(machine, args.config, lock_fd=args.lock_fd)
        if args.command == "timer":
            return run_timer(machine, args.show)
        if args.command == "mode":
            return run_mode_command(args, machine, mode_path(args.config))
        if args.command == "queue":
            return run_queue_adopt(args.config)
        if args.command == "controls" and args.action == "migrate":
            return run_controls_migrate(args.config)
        if args.command == "controls":
            path = controls_path(args.config)
            try:
                current = set_controls(path, args.change, machine.projects) if args.action == "set" else controls.load(path)
            except controls.ControlsError as error:
                print(f"harness: {error}", file=sys.stderr)
                return 2
            current = dict(current, queue=queue_intents.load(queue_intents.of_machine(path)), projects=list(machine.projects), per_project=controls.overrides(path), max_active_limit=modes.MAX_ACTIVE,
                           effective={name: {key: value for key, value in controls.load(path, name).items()
                                             if key in ("jobs", "approvals", "policy", "max_active")} for name in machine.projects})
            print(json.dumps(current, ensure_ascii=False) if getattr(args, "json", False) or args.action == "set"
                  else json.dumps(current, ensure_ascii=False, indent=2))
            return 0
        if args.command in ("stop", "start"):
            return run_switch(args.command, machine, args.config or config.default_path())
        if args.command == "tracker" and args.action == "set-status":
            return run_set_status(machine, args.project, args.number, args.status)
        if args.command == "tracker":
            return run_tracker_command(machine, args.project, args.action, args.json)
        if args.command == "notify":
            if args.text is None:
                notify_items(machine, notifier(machine))
            else:
                notifier(machine)(args.text)
            return 0
        if args.command == "report":
            names = args.projects or list(machine.projects)
            journals = [state_dir_of(machine.projects[n].repo) / "journal.jsonl" for n in names]
            since = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
            by = tuple(f.strip() for f in args.by.split(",") if f.strip())
            rows = report.spend([j for j in journals if j.exists()], since=since, by=by)
            if args.json:
                print(json.dumps(report.rows_to_json(rows)))
                return 0
            if args.also:
                rows = report.tag(rows, socket.gethostname().split(".")[0][:10])
                for host in args.also:
                    remote = subprocess.run(
                        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                         f"vataga report --days {args.days} --by {args.by} --json"],
                        capture_output=True, text=True, timeout=90)
                    if remote.returncode:
                        raise config.ConfigError(f"{host}: {(remote.stderr or remote.stdout).strip()[-300:]}")
                    rows.update(report.rows_from_json(json.loads(remote.stdout), host))
                by = ("machine", *by)
                print(report.table(rows, by=by))
                print("5h % and week % are per machine (each includes what the other used meanwhile): do not add "
                      "them; tokens and turns are the machine's own.")
                return 0
            print(report.table(rows, by=by))
            return 0
    except (config.ConfigError, git_tools.TargetError, tracker.TrackerError, assign.AssignError) as error:
        parser.exit(2, f"harness: {error}\n")
    rows = pool_status(machine, datetime.now(timezone.utc))
    if args.json:
        json.dump({"pools": rows, "runs": run_rows(machine)}, sys.stdout, indent=2)
        print()
    else:
        print_table(rows)
        for row in run_rows(machine):
            print(run_steps.line(row))
        for line in card_status_lines(machine):
            print(line)
    return 0
