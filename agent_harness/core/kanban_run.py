"""One tracker card run on the Hermes Kanban board.

The board does the work: the worker profile writes and commits the change, the reviewer profile reviews it to
approval (`kanban_request_review` / `kanban_request_changes`). The harness does what the board does not:

- `start`: reads the card from the tracker, makes the task worktree on the PR branch from the project's target
  (or from a parent run's PR branch, a stacked PR), runs the project's `prepare`, puts a real copy of the
  project's `AGENTS.md` in it (Hermes skips a context file that links outside the git root), and creates the
  board task with the card and the project's rules for this run.
- `deliver`: once the board task is done, runs the project's `verify` on the clean head; on success pushes the
  branch and opens the PR (labels and reviewers from the project's areas); on failure gives the worker a
  follow-up task with the output, at most `MAX_VERIFY_FIXES` times, then asks the owner.
- `sweep`: delivers every run whose board task is done; a script-only cron job runs it.

State: `<git dir>/harness/kanban/<run>.json`; the run id is `<key>-<number>`.
"""
import json
import os
import re
import subprocess
from pathlib import Path

from . import pr_rules
from .epic import gh_open_pr, git, resolve_target, slug

MAX_VERIFY_FIXES = 2
WORKER = "worker"
REVIEWER = "reviewer"


class KanbanError(Exception):
    pass


def hermes():
    return os.environ.get("HARNESS_HERMES", "hermes")


def kanban(*args):
    done = subprocess.run([hermes(), "kanban", *args], capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise KanbanError(f"hermes kanban {args[0]}: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout


def runs_dir(state_dir):
    return Path(state_dir) / "kanban"


def load(state_dir, run_id):
    path = runs_dir(state_dir) / f"{run_id}.json"
    if not path.exists():
        raise KanbanError(f"no kanban run {run_id} in {runs_dir(state_dir)}")
    return json.loads(path.read_text())


def save(state_dir, s):
    path = runs_dir(state_dir) / f"{s['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2, ensure_ascii=False))
    tmp.replace(path)


def shell(command, cwd, timeout=1800):
    done = subprocess.run(["bash", "-c", command], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout + done.stderr)[-3000:]


def brief(project, issue, s):
    verify = (project.verify or "").replace("{base}", s["base_sha"])
    lines = [
        f"Repository worktree: {s['worktree']} (branch {s['branch']}, base commit {s['base_sha']}). Follow AGENTS.md "
        "in that directory and the guides its code guide table lists.",
        "",
        issue["body"].strip(),
        "",
        "## How to work",
        "- TDD as AGENTS.md says: list the cases, write the failing tests first, run them red, then the code.",
        *([f"- Project notes: {project.notes.strip()}"] if project.notes else []),
        *([f"- Before you hand off, run the project check: `{verify}`"] if verify else []),
        f"- Commit on {s['branch']} with explicit paths; the message is a Conventional Commit ending with "
        f"`[{s['ref']}]`. Never push, never open a PR, never write to the tracker: the harness does that.",
        f"- When done, call kanban_request_review with reviewer \"{s['reviewer']}\"; put what changed and the "
        "commands you ran with their results in the handoff.",
    ]
    return "\n".join(lines)


def start(project, number, state_dir, tracker, on=None, worker=WORKER, reviewer=REVIEWER):
    run_id = f"{project.key}-{number}"
    if (runs_dir(state_dir) / f"{run_id}.json").exists():
        raise KanbanError(f"{run_id} already has a kanban run; see `harness kanban show {run_id}`")
    issue = tracker.issue(number)
    if issue.get("state") == "closed":
        raise KanbanError(f"{run_id} is closed in the tracker")
    repo = Path(project.repo)
    target, source = resolve_target(repo, project.target)
    base_ref, parent = source, None
    if on:
        parent = load(state_dir, on)
        if parent.get("phase") != "PR_OPEN":
            raise KanbanError(f"{on} has no open PR to stack on (phase {parent.get('phase')})")
        git(repo, "fetch", "origin", parent["branch"])
        base_ref = f"origin/{parent['branch']}"
    ref = f"{project.key}-{number}".upper()
    branch = f"{project.branch_type}/{project.key}-{number}/{slug(issue['title'])}".lower()
    worktree = Path(state_dir) / "worktrees" / run_id
    git(repo, "worktree", "add", "-q", "-b", branch, str(worktree), base_ref)
    if (repo / "AGENTS.md").is_file() and not (worktree / "AGENTS.md").exists():
        (worktree / "AGENTS.md").write_text((repo / "AGENTS.md").read_text())
    agents = repo / "docs" / "agents"
    if agents.exists() and not (worktree / "docs" / "agents").exists():
        (worktree / "docs").mkdir(exist_ok=True)
        (worktree / "docs" / "agents").symlink_to(agents.resolve())
    s = {"id": run_id, "ref": ref, "number": number, "title": issue["title"], "phase": "PREPARE", "target": target,
         "base": base_ref, "base_sha": git(repo, "rev-parse", "--short", base_ref), "branch": branch,
         "worktree": str(worktree), "parent": on, "worker": worker, "reviewer": reviewer, "tasks": [], "fixes": 0}
    save(state_dir, s)
    if project.prepare:
        code, tail = shell(project.prepare, worktree)
        if code:
            s.update(phase="PREPARE_FAILED", error=tail)
            save(state_dir, s)
            raise KanbanError(f"{run_id}: prepare failed:\n{tail}")
    created = json.loads(kanban("create", f"{ref} {issue['title']}", "--body", brief(project, issue, s),
                                "--assignee", worker, "--workspace", f"dir:{worktree}",
                                "--completion-contract", "local-only", "--max-runtime", "2h", "--max-retries", "1",
                                "--idempotency-key", f"harness:{run_id}", "--json"))
    s["tasks"].append(created["id"])
    s["phase"] = "RUNNING"
    save(state_dir, s)
    return s


def board_task(task_id):
    return json.loads(kanban("show", task_id, "--json"))


def handoff(shown, profile):
    """The first summary the implementer handed to review (the whole change; later ones are fixes): the PR text."""
    for run in shown.get("runs", []):
        if run.get("profile") == profile and run.get("outcome") == "review_requested" and run.get("summary"):
            return run["summary"]
    return shown.get("latest_summary") or ""


def deliver(project, state_dir, run_id, tracker, notify, open_pr=gh_open_pr):
    s = load(state_dir, run_id)
    if s["phase"] not in ("RUNNING", "VERIFY_FIX"):
        return s["phase"]
    shown = board_task(s["tasks"][-1])
    status = shown["task"]["status"]
    if status == "blocked":
        reason = next((e.get("payload", {}).get("reason") for e in reversed(shown.get("events", []))
                       if e.get("kind") == "blocked"), None) or "see the board"
        if s.get("told_blocked") != s["tasks"][-1]:
            s["told_blocked"] = s["tasks"][-1]
            save(state_dir, s)
            notify(f"❓ {s['ref']} waits for you: {reason}\nAnswer: hermes kanban comment {s['tasks'][-1]} \"<text>\" "
                   f"then hermes kanban unblock {s['tasks'][-1]}")
        return s["phase"]
    if status != "done":
        return s["phase"]
    worktree = Path(s["worktree"])
    if git(worktree, "status", "--porcelain"):
        return verify_failed(project, state_dir, s, "The worktree has uncommitted changes after review: commit "
                             "them (or remove them), then request review again.", notify)
    head = git(worktree, "rev-parse", "HEAD")
    if git(worktree, "rev-list", "--count", f"{s['base']}..HEAD") == "0":
        s.update(phase="NO_CHANGES")
        save(state_dir, s)
        notify(f"❓ {s['ref']}: the board task is done but the branch has no commits. Look at "
               f"`hermes kanban show {s['tasks'][-1]}`.")
        return s["phase"]
    if project.verify:
        code, tail = shell(project.verify.replace("{base}", s["base_sha"]), worktree)
        s.setdefault("verify", []).append({"sha": head, "exit": code, "tail": tail[-800:]})
        if code:
            return verify_failed(project, state_dir, s, f"The project check failed at {head[:9]}:\n\n```\n{tail}\n```",
                                 notify)
    summary = handoff(board_task(s["tasks"][0]) if len(s["tasks"]) > 1 else shown, s["worker"])
    git(worktree, "push", "-q", "-u", "origin", f"HEAD:refs/heads/{s['branch']}")
    base = s["target"]
    if s.get("parent"):
        parent = load(state_dir, s["parent"])
        if parent.get("phase") == "PR_OPEN":
            base = parent["branch"]
    subject = git(worktree, "log", "--reverse", "--format=%s", f"{s['base']}..HEAD").splitlines()[0]
    title = pr_title(subject, s["ref"])
    link = getattr(tracker, "url", lambda number: "")(s["number"])
    stacked = load(state_dir, s["parent"]).get("pr") if base != s["target"] else None
    verify = project.verify.replace("{base}", s["base_sha"]) if project.verify else None
    body = pr_body(s["ref"], link, summary or s["title"], verify, stacked)
    changed = git(worktree, "diff", "--name-only", f"{s['base']}...HEAD").splitlines()
    areas = pr_rules.touched(changed, project.areas)
    url = open_pr(repo=worktree, base=base, head=s["branch"], title=title, body=body,
                  labels=pr_rules.labels(areas, project.labels),
                  reviewers=pr_rules.reviewers(areas, project.areas, author=None))
    s.update(phase="PR_OPEN", pr=url, pushed=head)
    save(state_dir, s)
    notify(f"✅ {s['ref']} {s['title']}: PR {url} (base {base}). Merging is yours.")
    return s["phase"]


def pr_title(subject, ref):
    """The team's PR title: `<type>: <specific change> [<ref>]`, so a commit's scope `feat(user):` is dropped."""
    subject = re.sub(r"^(\w+)\([^)]*\)(!?):", r"\1\2:", subject)
    subject = re.sub(r"\s*\[[^\]]*\]\s*$", "", subject)
    return f"{subject} [{ref}]"


def pr_body(ref, link, summary, verify, stacked):
    """The team's PR text: task link, What changed, Checks with the observed result, Notes when needed."""
    changed = summary.strip()
    if not changed.lstrip().startswith("-"):
        changed = f"- {changed}"
    lines = [f"[{ref}]({link})" if link else f"[{ref}]", "", "## What changed", changed, "", "## Checks",
             f"- `{verify}` — passed (exit 0)." if verify else "- No project check is configured."]
    if stacked:
        lines += ["", "## Notes", f"- Stacked on {stacked}: merge that PR first."]
    return "\n".join(lines)


def verify_failed(project, state_dir, s, reason, notify):
    if s["fixes"] >= MAX_VERIFY_FIXES:
        s["phase"] = "WAITING_OWNER"
        save(state_dir, s)
        notify(f"❓ {s['ref']}: the project check still fails after {s['fixes']} fixes. Worktree {s['worktree']}.")
        return s["phase"]
    s["fixes"] += 1
    created = json.loads(kanban("create", f"{s['ref']} fix: the project check", "--body",
                                f"{reason}\n\nFix it in {s['worktree']} on {s['branch']}, commit, run the check again, "
                                f"then call kanban_request_review with reviewer \"{s['reviewer']}\". Never push.",
                                "--assignee", s["worker"], "--workspace", f"dir:{s['worktree']}",
                                "--parent", s["tasks"][-1], "--completion-contract", "local-only",
                                "--max-runtime", "1h", "--max-retries", "1",
                                "--idempotency-key", f"harness:{s['id']}:fix{s['fixes']}", "--json"))
    s["tasks"].append(created["id"])
    s["phase"] = "VERIFY_FIX"
    save(state_dir, s)
    return s["phase"]


def sweep(projects, state_dir_of, tracker_for, notify, open_pr=gh_open_pr):
    """Delivers every run of every project whose board task is done; returns `{run: phase}` of what changed."""
    changed = {}
    for project in projects:
        state_dir = state_dir_of(project.repo)
        for path in sorted(runs_dir(state_dir).glob("*.json")):
            s = json.loads(path.read_text())
            if s["phase"] not in ("RUNNING", "VERIFY_FIX"):
                continue
            try:
                phase = deliver(project, state_dir, s["id"], tracker_for(project), notify, open_pr=open_pr)
            except (KanbanError, subprocess.CalledProcessError) as error:
                notify(f"⛔ {s['ref']}: delivery failed: {error}")
                continue
            if phase != s["phase"]:
                changed[s["id"]] = phase
    return changed
