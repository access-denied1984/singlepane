"""The harness command line."""
import argparse
import json
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import architect_modes, config, epic, kanban_run, report, task_loop, tracker, turn, usage
from .governor import verdict


def read_pool(pool, now):
    """(five_hour, week) of a pool, read from its provider."""
    if pool.client == "claude":
        return usage.claude_usage(pool.env.get("CLAUDE_CONFIG_DIR", "~/.claude"), now, binary=pool.binary)
    return usage.codex_usage(pool.binary)


def pool_status(machine, now):
    rows = []
    for pool in machine.pools.values():
        row = {"pool": pool.name, "client": pool.client, "five_hour": None, "five_hour_resets": None,
               "week": None, "week_resets": None}
        try:
            five_hour, week = read_pool(pool, now)
        except (usage.UsageError, OSError, ValueError) as error:
            rows.append({**row, "open": False, "reason": f"unreadable: {error}"})
            continue
        is_open, reason = verdict(five_hour, week, now, machine.limits)
        rows.append({**row, "five_hour": five_hour.used_pct, "week": week.used_pct,
                     "five_hour_resets": five_hour.resets_at and five_hour.resets_at.isoformat(),
                     "week_resets": week.resets_at and week.resets_at.isoformat(),
                     "open": is_open, "reason": reason})
    return rows


def print_table(rows):
    def pct(value):
        return "?" if value is None else f"{value}%"

    def at(value):
        return value[5:16].replace("T", " ") if value else "-"

    print(f"{'pool':<18}{'5h':>5}  {'resets':<12}{'week':>6}  {'resets':<12} state")
    for r in rows:
        state = "open" if r["open"] else f"closed: {r['reason']}"
        print(f"{r['pool']:<18}{pct(r['five_hour']):>5}  {at(r['five_hour_resets']):<12}{pct(r['week']):>6}  "
              f"{at(r['week_resets']):<12} {state}")


def state_dir_of(repo):
    """`<git common dir>/harness`: operational state stays with the repository, outside its worktrees."""
    common = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            check=True, capture_output=True, text=True).stdout.strip()
    return Path(common) / "harness"


FINISHED = {"DONE"}
CRITIC_MODES = {"card": "card check", "design": "design review", "revision": "revised cards",
                "audit": "final audit"}


def current_step(s):
    """Who works on a running epic now, in words: `reviewer: EC-9, round 2`."""
    step = s.get("pending")
    if s.get("phase") != "RUN" or not step:
        return None
    kind = step.get("type")
    if kind == "worker":
        task = next((t for t in s.get("tasks", []) if t["id"] == step.get("task")), None) or {}
        state = task.get("task") or {}
        role = (state.get("next") or {}).get("role", "worker")
        return f"{role}: {step['task']}" + (f", round {state.get('rounds')}" if role == "reviewer" else "")
    if kind == "critic":
        return f"critic: {CRITIC_MODES.get(step.get('mode'), step.get('mode'))}"
    if kind == "architect":
        return "architect: " + ("revision" if step.get("revision") else "design")
    return f"orchestrator: {step.get('kind')}"


def epics_overview(machine, include_finished=False):
    """Every epic of every project of the machine: phase, open question, current task, tasks."""
    rows = []
    for name, project in machine.projects.items():
        try:
            folder = state_dir_of(project.repo) / "epics"
        except (subprocess.CalledProcessError, OSError):
            continue
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            s = json.loads(path.read_text())
            if s.get("phase") in FINISHED and not include_finished:
                continue
            waiting = s.get("waiting") or {}
            rows.append({"id": s.get("id", path.stem), "project": name, "phase": s.get("phase"),
                         "title": s.get("title"), "current": s.get("current"),
                         "question": waiting.get("question"), "question_from": waiting.get("from"),
                         "options": waiting.get("options"), "recommendation": waiting.get("recommendation"),
                         "last": s.get("last"),
                         "budget": s.get("budget"), "resets_at": s.get("resets_at"),
                         "step": current_step(s), "step_since": s.get("pending_at") if current_step(s) else None,
                         "tasks": [{"id": t["id"], "title": t["title"], "status": t["status"]}
                                   for t in s.get("tasks", [])]})
    return rows


def run_task_command(args, machine):
    repo = Path(args.repo).resolve()
    state_dir = state_dir_of(repo)
    task = task_loop.Task(id=args.id, card=Path(args.card).read_text(), base=args.base,
                          trailer=args.trailer or f"Task: {args.id}", identity=args.identity, utc=args.utc)
    pick = task_loop.make_picker(machine, read_pool, journal=state_dir / "journal.jsonl",
                                   rotation=state_dir / "rotation.json")
    outcome = task_loop.run_task(task, repo, state_dir, pick)
    json.dump({"status": outcome.status, "reason": outcome.reason, "worktree": outcome.worktree,
               "result": outcome.data}, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0 if outcome.status == "DONE" else 1


def tracker_for(project):
    try:
        return tracker.build(project)
    except tracker.TrackerError as error:
        raise config.ConfigError(str(error)) from error


def notifier(machine):
    def notify(text):
        if not machine.owner_channel:
            print(f"[owner] {text}", file=sys.stderr)
            return
        sent = subprocess.run(["hermes", "send", "-q", "-t", machine.owner_channel, text], capture_output=True,
                              text=True, timeout=60)
        if sent.returncode:
            print(f"harness: owner message not sent ({sent.stderr.strip()[-200:]}):\n{text}", file=sys.stderr)
    return notify


def run_epic_command(args, machine):
    if args.action == "start":
        project = machine.projects.get(args.project)
        if project is None:
            raise config.ConfigError(f"no project {args.project} in the machine config")
    else:
        project = config.project_for_epic(machine, args.epic)
    state_dir = state_dir_of(project.repo)
    if args.action == "pause":
        epic.request_pause(state_dir, args.epic)
        print(f"{args.epic}: pauses before its next step")
        return 0
    pick = task_loop.make_picker(machine, read_pool, journal=state_dir / "journal.jsonl",
                                   rotation=state_dir / "rotation.json")
    parts = dict(state_dir=state_dir, tracker=tracker_for(project), pick=pick, notify=notifier(machine))
    if args.action == "start":
        run = epic.Epic(project, args.issue, **parts)
        ids = [int(n) for n in (args.ids or "").split(",") if n.strip()]
        status = run.start_group(ids or None, args.group, on=args.on) if (args.group or ids) \
            else run.start(on=args.on)
    else:
        run = epic.Epic.load(project, args.epic, **parts)
        if args.action == "show":
            print(json.dumps(run.s, indent=2, ensure_ascii=False))
            return 0
        status = {"answer": lambda: run.answer(" ".join(args.text)), "resume": run.resume,
                  "deliver": run.deliver, "finish": run.finish, "restack": run.restack}[args.action]()
    if getattr(args, "wait", 0):
        status = epic.settle(status, lambda: epic.Epic.load(project, run.id, **parts),
                             max_wait=timedelta(hours=args.wait))
    print(status)
    return 0


def run_architect_command(args, machine):
    project = machine.projects.get(args.project)
    if project is None:
        raise config.ConfigError(f"no project {args.project} in the machine config")
    tracker_ = tracker_for(project)
    if args.mode == "apply":
        for line in architect_modes.apply_proposal(args.proposal, tracker_, yes=args.yes, force=args.force):
            print(line)
        return 0
    state_dir = state_dir_of(project.repo)
    ids = [int(n) for n in (args.ids or "").split(",") if n.strip()]
    items = architect_modes.gather(tracker_, args.group, ids)
    pick = task_loop.make_picker(machine, read_pool, journal=state_dir / "journal.jsonl",
                                   rotation=state_dir / "rotation.json")
    try:
        result = architect_modes.run_mode(args.mode, project, tracker_, items, " ".join(args.instruction), state_dir, pick)
    except architect_modes.ModeError as error:
        raise config.ConfigError(str(error)) from error
    if result["status"] == "QUESTION":
        print("The architect asks:", result["question"], *(result["options"] or []),
              f"recommended: {result['recommendation']}", sep="\n")
    else:
        print(result["status"], result["path"], *([str(result["counts"])] if "counts" in result else []))
        if args.mode == "rework":
            print(f"To see the plan: harness architect apply {args.project} {result['path']}")
    return 0


def kanban_project(machine, run_or_project):
    for name, project in machine.projects.items():
        if run_or_project in (name, project.key) or run_or_project.startswith(f"{project.key}-"):
            return project
    raise config.ConfigError(f"no project for {run_or_project}; projects: {', '.join(machine.projects)}")


def run_kanban_command(args, machine):
    notify = notifier(machine)
    try:
        if args.action == "sweep":
            for run, phase in kanban_run.sweep(list(machine.projects.values()), state_dir_of, tracker_for,
                                               notify).items():
                print(f"{run} {phase}")
            return 0
        if args.action == "list":
            views = []
            for project in machine.projects.values():
                for path in kanban_run.run_files(state_dir_of(project.repo)):
                    s = json.loads(path.read_text())
                    if args.json:
                        if s["phase"] in ("PUBLISHED",) and not args.all:
                            continue
                        board = []
                        for task_id in s["tasks"]:
                            try:
                                board.append(kanban_run.board_task(task_id))
                            except kanban_run.KanbanError:
                                pass
                        views.append(kanban_run.view(s, board))
                    else:
                        print(f"{s['id']:<16}{s['phase']:<15}{s.get('pr') or s['tasks'][-1]}  {s['title']}")
            if args.json:
                print(json.dumps(views, ensure_ascii=False))
            return 0
        if args.action == "start":
            project = kanban_project(machine, args.project)
            s = kanban_run.start(project, args.number, state_dir_of(project.repo), tracker_for(project), on=args.on,
                                 worker=args.worker, reviewer=args.reviewer,
                                 on_prs=[int(n) for n in args.on_pr.split(",") if n.strip()])
            print(f"{s['id']} {s['phase']}: board task {s['tasks'][-1]}, worktree {s['worktree']}, branch {s['branch']}")
            return 0
        if args.action == "fix-pr":
            project = kanban_project(machine, args.project)
            s = kanban_run.fix_pr(project, args.pr, state_dir_of(project.repo))
            print(f"{s['id']} {s['phase']}: board task {s['tasks'][-1]}, {len(s['threads'])} threads, "
                  f"worktree {s['worktree']}")
            return 0
        project = kanban_project(machine, args.run)
        state_dir = state_dir_of(project.repo)
        if args.action == "publish":
            print(kanban_run.publish(project, state_dir, args.run, notify))
            return 0
        if args.action == "show":
            print(json.dumps(kanban_run.load(state_dir, args.run), indent=2, ensure_ascii=False))
            return 0
        print(kanban_run.deliver(project, state_dir, args.run, tracker_for(project), notify))
        return 0
    except kanban_run.KanbanError as error:
        print(f"harness: {error}", file=sys.stderr)
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness", description="Runs epics with role sessions under limits.")
    parser.add_argument("--config", default=str(config.DEFAULT_PATH), help="machine config (TOML)")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="limit windows of every pool and whether it may take a turn")
    status.add_argument("--json", action="store_true")
    task = commands.add_parser("task", help="run one task card: worker in its own worktree, review to GO")
    task.add_argument("--repo", required=True, help="the project's checkout")
    task.add_argument("--card", required=True, help="file with the task card")
    task.add_argument("--id", required=True)
    task.add_argument("--base", default="master")
    task.add_argument("--trailer", help="line every commit message ends with (default: Task: <id>)")
    task.add_argument("--identity", help='commit identity, "name <mail>"')
    task.add_argument("--utc", action="store_true", help="commit dates must be +0000")
    epics = commands.add_parser("epics", help="every open epic of every project: phase, question, tasks")
    epics.add_argument("--json", action="store_true")
    epics.add_argument("--all", action="store_true", help="finished epics too")
    spend = commands.add_parser("report", help="tokens per 1%% of each limit window, per pool and model")
    spend.add_argument("projects", nargs="*", help="projects of the machine config (default: all)")
    spend.add_argument("--days", type=float, default=7, help="span to count (default: 7 days)")
    spend.add_argument("--json", action="store_true", help="the rows as JSON (what --also reads from another machine)")
    spend.add_argument("--also", action="append", default=[], metavar="HOST",
                       help="ssh host with its own harness: add its rows, one table with a machine column")
    spend.add_argument("--by", default="pool,model", help="comma list of turn fields to group by: pool, model, "
                       "role, effort (default: pool,model)")
    arch = commands.add_parser("architect", help="the architect on existing cards: analyze (a report) or rework (a proposal)")
    modes = arch.add_subparsers(dest="mode", required=True)
    for name, text in (("analyze", "read cards/code and write a report; nothing is written to the tracker"),
                       ("rework", "propose changes to existing cards; nothing is written until `apply --yes`")):
        sub = modes.add_parser(name, help=text)
        sub.add_argument("project")
        sub.add_argument("--group", help="a tracker group (an epic, by its name): its cards are the input")
        sub.add_argument("--ids", help="comma list of issue numbers")
        sub.add_argument("instruction", nargs="+", help="what the owner wants, in words")
    apply_ = modes.add_parser("apply", help="apply a rework proposal to the tracker (dry run without --yes)")
    apply_.add_argument("project")
    apply_.add_argument("proposal")
    apply_.add_argument("--yes", action="store_true")
    apply_.add_argument("--force", action="store_true", help="also overwrite cards edited since the proposal")
    compare = commands.add_parser("compare", help="which worker does the tasks better: rounds, rejects, checks, tokens")
    compare.add_argument("projects", nargs="*", help="project names (default: all)")
    cost = commands.add_parser("cost", help="turns, tokens and cost of one epic per role")
    cost.add_argument("epic")
    kb = commands.add_parser("kanban", help="one tracker card on the Hermes Kanban board: worker, reviewer, then PR")
    kb_actions = kb.add_subparsers(dest="action", required=True)
    kb_start = kb_actions.add_parser("start", help="worktree on the PR branch, prepare, the board task")
    kb_start.add_argument("project")
    kb_start.add_argument("number", type=int)
    kb_start.add_argument("--on", metavar="RUN", help="stack on a run whose PR is open (e.g. acme-1511)")
    kb_start.add_argument("--on-pr", default="", metavar="N[,N]",
                          help="stack on open PRs (e.g. 455,456): branch from the lowest, merge the others in")
    kb_start.add_argument("--worker", default=kanban_run.WORKER)
    kb_start.add_argument("--reviewer", default=kanban_run.REVIEWER)
    kb_fix = kb_actions.add_parser("fix-pr", help="our open PR's review threads: assess and fix on its branch")
    kb_fix.add_argument("project")
    kb_fix.add_argument("pr", type=int)
    kb_actions.add_parser("publish", help="the owner's «ок <PR>»: push the fixes, post replies, ask reviewers again"
                          ).add_argument("run")
    kb_actions.add_parser("deliver", help="board task done: verify, push, open the PR").add_argument("run")
    kb_actions.add_parser("show", help="the run's state").add_argument("run")
    kb_actions.add_parser("sweep", help="deliver every run whose board task is done (for cron)")
    kb_list = kb_actions.add_parser("list", help="every kanban run of every project")
    kb_list.add_argument("--json", action="store_true", help="the runs as the desktop card shows them")
    kb_list.add_argument("--all", action="store_true", help="with --json: published runs too")
    epic_parser = commands.add_parser("epic", help="run a tracker issue as an epic with an orchestrator")
    actions = epic_parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="start the epic of an issue")
    start.add_argument("project")
    start.add_argument("issue", type=int)
    start.add_argument("--ids", help="comma list of issue numbers already written as cards: run them in that order "
                                     "(the positional number names the run)")
    start.add_argument("--group", help="an epic by its name (a tracker group): its open cards become the tasks "
                                       "(the positional number only names the run)")
    start.add_argument("--on", metavar="RUN", help="stack on an earlier run of this project that is in PR_OPEN: the "
                                                   "branch is cut from its PR branch and the PR opens on top of it")
    answer = actions.add_parser("answer", help="answer the epic's question to the owner")
    answer.add_argument("epic")
    answer.add_argument("text", nargs="+")
    resume = actions.add_parser("resume", help="take the step a closed pool or a pause held back")
    resume.add_argument("epic")
    actions.add_parser("pause", help="stop the epic before its next step").add_argument("epic")
    for parser_ in (start, answer, resume):
        parser_.add_argument("--wait", type=float, default=0, metavar="HOURS",
                             help="when no pool is open, sleep until one reopens if within HOURS, then go on")
    for name, text in (("deliver", "merge the ready epic into its target and push (delivery = pr: open a pull request)"),
                       ("finish", "after the pull request was merged: close the issues, remove local branches"),
                       ("restack", "stacked run: rebase its branch onto its parent's merge or new commits"),
                       ("show", "the epic's state")):
        actions.add_parser(name, help=text).add_argument("epic")
    args = parser.parse_args(argv)

    try:
        machine = config.load(args.config)
        tracker.load_plugins(machine.tracker_plugins)
        if args.command == "task":
            return run_task_command(args, machine)
        if args.command == "epic":
            return run_epic_command(args, machine)
        if args.command == "kanban":
            return run_kanban_command(args, machine)
        if args.command == "epics":
            rows = epics_overview(machine, include_finished=args.all)
            if args.json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                for r in rows:
                    tasks = ", ".join(f"{t['id']} {t['status']}" for t in r["tasks"])
                    print(f"{r['id']:<10}{r['phase']:<16}{r['title'] or ''}  [{tasks}]"
                          + (f"\n          question: {r['question']}" if r["question"] else ""))
            return 0
        if args.command == "architect":
            return run_architect_command(args, machine)
        if args.command == "compare":
            names = args.projects or list(machine.projects)
            states, journals = [], []
            for name in names:
                state_dir = state_dir_of(machine.projects[name].repo)
                states += [json.loads(p.read_text()) for p in sorted((state_dir / "epics").glob("*.json"))]
                if (state_dir / "journal.jsonl").exists():
                    journals.append(state_dir / "journal.jsonl")
            print(report.compare_table(report.compare_rows(states, journals)))
            print("\n" + report.role_table(report.role_rows(journals)))
            return 0
        if args.command == "cost":
            project = config.project_for_epic(machine, args.epic)
            state_dir = state_dir_of(project.repo)
            path = state_dir / "epics" / f"{args.epic}.json"
            if not path.exists():
                raise config.ConfigError(f"no epic {args.epic} in {state_dir}")
            journal = state_dir / "journal.jsonl"
            rows = report.epic_cost([journal] if journal.exists() else [], json.loads(path.read_text()))
            print(report.cost_table(rows))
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
                         f"~/agent-playbook/harness/harness report --days {args.days} --by {args.by} --json"],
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
    except (config.ConfigError, epic.EpicError, tracker.TrackerError, turn.TurnError) as error:
        parser.exit(2, f"harness: {error}\n")
    rows = pool_status(machine, datetime.now(timezone.utc))
    if args.json:
        json.dump(rows, sys.stdout, indent=2)
        print()
    else:
        print_table(rows)
    return 0
