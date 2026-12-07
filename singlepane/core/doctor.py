"""singlepane doctor: the integrations checked against the live system, not against fakes.

Each check is `(name, blocking, fn)`; `fn()` returns `(ok, detail)`. A failed blocking check stops new cards (the
work cannot reach the owner or cannot run); a failed warning is reported and work goes on. The tick runs the
doctor on every pass and reports each problem through the owner channel (alarms.report); `singlepane doctor` prints
them. The model check calls the model, so it is cached for an hour while it passes and not repeated for 10 minutes after a failure.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..accounts.endpoint import Reading
from ..accounts.governor import pool_verdict, pressure
from ..accounts.usage import UsageError, read_pool
from . import approvals

OWNER_MADE = ("Stopped by the owner", "Paused by the owner")
SILENCE = timedelta(minutes=15)
HOME = Path.home() / ".hermes"


def run(checks):
    problems = []
    for name, blocking, fn in checks:
        try:
            ok, detail = fn()
        except Exception as error:      # a check that cannot run is a failed check
            ok, detail = False, str(error)
        if not ok:
            problems.append({"name": name, "blocking": blocking, "detail": detail})
    return {"problems": problems, "stop": any(p["blocking"] for p in problems)}


def cached(path, key, fn, ttl, pause):
    """`fn` at most once per `ttl` while it passes; after a failure the failure stands for `pause` without a new
    call, then `fn` is asked again."""
    path = Path(path)
    failed_key = key + "_failed"

    def check(now):
        try:
            seen = json.loads(path.read_text())
        except (OSError, ValueError):
            seen = {}
        last = seen.get(key)
        if last and now - datetime.fromisoformat(last) < ttl:
            return True, ""
        failure = seen.get(failed_key)
        if failure and now - datetime.fromisoformat(failure["at"]) < pause:
            return False, failure["detail"]
        ok, detail = fn()
        seen.pop(key, None)
        seen.pop(failed_key, None)
        if ok:
            seen[key] = now.isoformat()
        else:
            seen[failed_key] = {"at": now.isoformat(), "detail": detail}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(seen))
        return ok, "" if ok else detail
    return check


def unanswered(shown_tasks, now):
    """Titles of tasks still blocked or in triage after SILENCE, excluding owner-made blocks."""
    out = []
    for shown in shown_tasks:
        if (shown.get("task") or {}).get("status") not in ("blocked", "triage"):
            continue
        blocks = [e for e in shown.get("events") or [] if e.get("kind") in ("blocked", "block_loop_detected")]
        if not blocks:
            continue
        last = blocks[-1]
        if str((last.get("payload") or {}).get("reason") or "").startswith(OWNER_MADE):
            continue
        at = last.get("created_at") or 0
        if now.timestamp() - at < SILENCE.total_seconds():
            continue
        out.append(shown["task"].get("title") or shown["task"]["id"])
    return out


# --- the live checks -------------------------------------------------------------------------------------------

def clean_env():
    """The machine's environment, as the timer and the hooks run the harness (no worker profile, no board fence)."""
    return {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}


def sh(*argv, timeout=60, env=None, cwd=None):
    done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, env=env or clean_env(), cwd=cwd)
    return done.returncode, (done.stdout + done.stderr).strip()


def run_json(*argv, timeout=60, env=None):
    """`(0, parsed stdout)`, or `(code, text)` when the command failed or printed no JSON: a line on stderr is not
    part of the answer."""
    done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, env=env or clean_env())
    if done.returncode:
        return done.returncode, (done.stdout + done.stderr).strip()
    try:
        return 0, json.loads(done.stdout)
    except ValueError as error:
        return 1, f"{argv[0]} printed no JSON ({error}): {(done.stdout + done.stderr)[-200:]}"


def owner_channel(channel):
    def check():
        if channel != "desktop":
            return True, ""
        code, out = sh("hermes", "corkboard", "list")
        return code == 0, "" if code == 0 else f"`hermes corkboard list`: {out[-200:]}"
    return check


def probe_profile(profile):
    try:
        code, out = sh("hermes", "-p", profile, "chat", "-q", "Reply with the single word: ok", timeout=180)
    except subprocess.TimeoutExpired:
        return False, f"model check timed out on profile {profile}"
    ok = code == 0 and any(line.strip().lower() == "ok" for line in out.splitlines())
    return ok, "" if ok else f"model check got no reply from profile {profile}"


def pool_model(machine, now):
    """Check account limits before consulting the probe cache or starting a model session."""
    candidates = []
    for pool in machine.pools.values():
        if not pool.profile or pool.by_name_only or pool.kind == "endpoint":
            continue
        try:
            windows = read_pool(pool, now)
        except (UsageError, OSError, ValueError, subprocess.TimeoutExpired):
            continue
        if isinstance(windows, Reading):
            continue
        five_hour, week = windows
        if pool_verdict(windows, now, machine.limits)[0]:
            candidates.append((pressure(five_hour, week, now, machine.limits), pool.profile))
    if not candidates:
        return False, "no eligible cloud pool for the model check"
    _, profile = min(candidates)
    check = cached(HOME / "harness-doctor.json", f"model_pool:{profile}", lambda: probe_profile(profile),
                   timedelta(hours=1), timedelta(minutes=10))
    return check(now)


def webhook_route():
    from . import blocked_hook
    import urllib.request
    body = json.dumps({"event_type": "harness_doctor_probe"}).encode()
    request = urllib.request.Request(blocked_hook.URL, data=body, method="POST",
                                     headers=blocked_hook.signed_headers(body, blocked_hook.route_secret()))
    with urllib.request.urlopen(request, timeout=20) as response:
        answer = json.loads(response.read() or b"{}")
    ok = answer.get("status") == "ignored"
    return ok, "" if ok else f"route kanban-blocked answered {answer}"


def user_service(name):
    def check():
        if not (Path.home() / ".config" / "systemd" / "user" / f"{name}.service").exists():
            return True, ""
        code, out = sh("systemctl", "--user", "is-active", name)
        return code == 0, "" if code == 0 else f"service {name}: {out}"
    return check


def tick_timer():
    code, out = sh("hermes", "cron", "list")
    if "harness-tick" not in out:
        return False, "cron harness-tick is missing"
    block = out[out.index("harness-tick"):].split("\n\n")[0]
    return "paused" not in block.lower(), "cron harness-tick is paused"


def desktop_copy():
    source = HOME / "plugins" / "singlepane" / "desktop" / "plugin.js"
    copy = HOME / "desktop-plugins" / "singlepane" / "plugin.js"
    if not source.exists() or not copy.exists():
        return True, ""
    same = source.read_bytes() == copy.read_bytes()
    return same, "" if same else "the desktop tab runs an old copy: Capabilities → Plugins → Rescan"


def github():
    code, out = sh("gh", "auth", "status")
    return code == 0, "" if code == 0 else f"gh is not logged in: {out[-200:]}"


def tracker_reachable(project, attempts=3, sleep=time.sleep):
    """A call that fails is repeated: one dropped connection must not stop every card."""
    def check():
        from ..ports import tracker
        for attempt in range(attempts):
            try:
                tracker.build(project).reachable()
                return True, ""
            except Exception:
                if attempt == attempts - 1:
                    raise
                sleep(2 ** attempt)
    return check


def tracker_capabilities(project):
    """The project's selected tracker inputs against what its client offers: a selected one the client cannot serve
    is a failure; a method the project does not use is not."""
    def check():
        from ..ports import tracker
        client = tracker.build(project)
        if project.tracker_notifications == "provider" and not tracker.capability(client, "notifications"):
            return False, (f"tracker {project.tracker} offers no notifications input, but {project.name} selects it "
                           "(tracker_notifications = \"provider\"): set tracker_notifications = \"none\"; "
                           "GitHub's own comments are still read")
        return True, ""
    return check


def worker_hooks(profiles):
    def check():
        missing = []
        for profile in profiles:
            config = HOME / "profiles" / profile / "config.yaml"
            text = config.read_text() if config.exists() else ""
            missing += [f"{profile}: {hook}" for hook in ("kanban_task_blocked", "kanban_task_completed")
                        if hook not in text]
        return not missing, "hooks missing: " + ", ".join(missing)
    return check


def project_rules(projects):
    """Every worker brief says "Follow AGENTS.md": a project repository without one makes the worker stop."""
    def check():
        missing = [f"{p.name}: no AGENTS.md in {p.repo} (build it: scripts/build-agents-md.py)"
                   for p in projects if not (Path(p.repo) / "AGENTS.md").is_file()]
        return not missing, "; ".join(missing)
    return check


def deprecated_merge_keys(projects, controls_file):
    """The old merge keys, `merge_approval` of a project and `approvals.merge` of the controls, are replaced by
    `merge.approver` and `merge.mode` of the workflow; they still decide where the workflow does not set the new ones. They are reported wherever they are set, whatever
    their value and whether or not the new key is set too."""
    def check():
        found = [f"{p.name}: merge_approval = {p.merge_approval!r} (use [workflow.merge] approver)" for p in projects
                 if getattr(p, "merge_approval_set", False)]
        try:
            stored = json.loads(Path(controls_file).read_text()) if controls_file else {}
        except (OSError, ValueError):
            stored = {}
        scopes = {"all projects": stored.get("approvals") or {},
                  **{name: (own or {}).get("approvals") or {} for name, own in (stored.get("per_project") or {}).items()
                     if isinstance(own, dict)}}
        found += [f"{scope}: approvals.merge = {values['merge']!r} in the controls (use [workflow.merge] mode)"
                  for scope, values in scopes.items() if isinstance(values, dict) and "merge" in values]
        return not found, "deprecated, still read: " + "; ".join(found)
    return check


def old_qa_step(projects, state_dir_of=None):
    """The runs still inside the old step `qa`: a run whose `qa` record the role `qa` did not make (no `role` in it)
    and that is not over: its check has no verdict yet, or its lease is not released. A run waiting in a role's stand
    route (`route_wait.stand`) was made by the role, whether or not its record names it. The old code path stays until
    this is green."""
    from . import kanban_run, run_steps

    def old(record):
        if not isinstance(record, dict) or not record.get("task") or record.get("role"):
            return False
        return not record.get("verdict") or bool(record.get("allocation") and not record.get("closed"))

    def check():
        found = []
        for project in projects:
            try:
                files = kanban_run.run_files((state_dir_of or kanban_run.state_dir_of)(project.repo))
            except (subprocess.SubprocessError, OSError):      # a project whose repository is gone holds no run
                continue
            for path in files:
                try:
                    run = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                if (isinstance(run, dict) and run.get("phase") not in run_steps.OVER and old(run.get("qa"))
                        and not (run.get("route_wait") or {}).get("stand")):
                    found.append(f"{project.name}: {run.get('id') or path.stem}")
        return not found, "runs still in the old QA step: " + "; ".join(found)
    return check


def controls_queue(controls_file):
    """The owner's queue lives in the queue store; a `queue` key still in the controls file is read by nothing, so a
    wish kept only there is silently ignored until it is moved (`controls migrate`) and the key removed."""
    def check():
        try:
            stored = json.loads(Path(controls_file).read_text()) if controls_file else {}
        except (OSError, ValueError):
            stored = {}
        if not isinstance(stored, dict) or "queue" not in stored:
            return True, ""
        return False, ("controls.json still has a `queue` key, which nothing reads any more: run `controls migrate` "
                       "if it has not run yet (a queue it moved is in the queue store already), then remove the key")
    return check


def orchestrator_answers():
    code, tasks = run_json("hermes", "kanban", "list", "--json")
    if code:
        return False, f"board not read: {tasks[-200:]}"
    shown = []
    for task in tasks:
        if task.get("status") in ("blocked", "triage"):
            c, card = run_json("hermes", "kanban", "show", task["id"], "--json")
            if c == 0:
                shown.append(card)
    now = datetime.now(timezone.utc)
    silent = unanswered(shown, now)
    for card in shown:
        if not unanswered([card], now):
            continue
        task = card["task"]
        event = [e for e in card.get("events", []) if e.get("kind") in ("blocked", "block_loop_detected")][-1]
        reason = (event.get("payload") or {}).get("reason") or "—"
        question = f"Причина: {reason}\nЗапуск harness: {task.get('current_run_id') or event.get('run_id') or '—'}\nНужно продолжить?"
        approvals.ask(f"harness:blocked:{task['id']}", task.get("title") or task["id"], question,
                      since=event.get("created_at") or 0)
    return not silent, "tasks still blocked or in triage after 15 minutes: " + "; ".join(silent)


def harness_command():
    """`singlepane` found on PATH runs: the timer and the hooks call it by that name."""
    path = shutil.which("singlepane")
    if not path:
        return False, "singlepane is not on PATH: run `singlepane install`"
    code, out = sh(path, "--help")
    return code == 0, "" if code == 0 else f"{path} does not run: {out[-200:]}"


def harness_import():
    """`import singlepane.api` works from a directory that is not the clone (the Desktop plugins import it)."""
    with tempfile.TemporaryDirectory(prefix="harness-doctor-") as outside:
        env = {k: v for k, v in clean_env().items() if k != "PYTHONPATH"}  # the wrapper exports it; plugins have none
        code, out = sh(sys.executable, "-c", "import singlepane.api", cwd=outside, env=env)
    return code == 0, "" if code == 0 else f"import singlepane.api fails outside the clone: {out[-200:]}"


def interpreters(files=None):
    """The launcher (`singlepane` on PATH) and the engine's unit run an interpreter that exists: one removed with the
    virtual environment that ran the install fails every hook, so the file and the missing path are named."""
    if files is None:
        from ..engine import daemon
        found = shutil.which("singlepane")
        files = [Path(found)] if found else []
        files.append(daemon.unit_dir() / daemon.UNIT)
    gone = []
    for file in files:
        try:
            text = Path(file).read_text()
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            if line.startswith("ExecStart="):
                words = shlex.split(line[len("ExecStart="):].replace("%%", "%"))
            elif line.startswith("exec "):
                words = shlex.split(line)[1:]
            else:
                continue
            if words and not os.access(words[0], os.X_OK):
                gone.append(f"{file}: {words[0]} does not exist")
    return not gone, "; ".join(gone)


def checks(machine, controls_file=None):
    profiles = sorted({pool.profile for pool in machine.pools.values() if pool.profile})
    out = [("singlepane command", True, harness_command),
           ("singlepane import", True, harness_import),
           ("interpreters", True, interpreters),
           ("owner channel", True, owner_channel(machine.owner_channel)),
           ("model pool", True, lambda: pool_model(machine, datetime.now(timezone.utc))),
           ("webhook route", True, webhook_route),
           ("worker hooks", True, worker_hooks(profiles)),
           ("project rules", True, project_rules(list(machine.projects.values()))),
           ("deprecated merge keys", False, deprecated_merge_keys(list(machine.projects.values()), controls_file)),
           ("old QA step", False, old_qa_step(list(machine.projects.values()))),
           ("controls queue", False, controls_queue(controls_file)),
           ("tick timer", False, tick_timer),
           ("GitHub watch", False, user_service("harness-watch")),
           ("desktop tab", False, desktop_copy),
           ("orchestrator", False, orchestrator_answers)]
    if any(p.delivery == "pr" for p in machine.projects.values()):
        out.append(("GitHub login", True, github))
    out += [(f"tracker of {p.name}", True, tracker_reachable(p)) for p in machine.projects.values()]
    out += [(f"tracker inputs of {p.name}", False, tracker_capabilities(p)) for p in machine.projects.values()]
    return out
