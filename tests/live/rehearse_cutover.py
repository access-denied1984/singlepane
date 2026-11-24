#!/usr/bin/env python3
"""A live rehearsal of the cutover of a acme-shaped project to the harness's queue, on a throwaway Forgejo and a
throwaway Git repository.

  rehearse_cutover.py <api base of the sandbox repo> <token file> --reader-token FILE --blind-token FILE

The API base is `http://127.0.0.1:<port>/api/v1/repos/<owner>/<repo>` of an empty sandbox repository; the script refuses
anything that is not loopback. Everything under test is the harness's CLI as a subprocess, each call a new process (a
restart): `tick --dry-run --json`, `tick`, `stop`, `stop-all`, `start`, `kanban start`, `kanban sweep`, `kanban show`,
`controls set`. The script reads back Git (refs, first-parent merges, the remote's refs) and the tracker (statuses,
executor lines, the claim journal). `HOME` is a temporary directory, `gh` is not on `PATH`, and the Hermes board is a
stand-in script (it keeps `hermes kanban` away from the real board, which `stop-all` would otherwise block).

Not played here, because there is no server for it: the step `qa` (an Allocation from the project's server and a
qa on the board). The doctor of the tick is the one thing a `tick` driver replaces: the real `harness doctor` is
run once separately by the operator (it calls the model and the gateway). Exit code 0 only when every check held; without both tokens the 403 scenes cannot run and the exit code is 2
(incomplete). Each 403 scene runs the tick through a loopback recording proxy and needs the tick's own request answered with
exactly 403: its GET of the issues for the read, its claim POST of a comment on the card for the write.

Scenes: the order of the old queue (the `Очередь:` line of a queue card) against the new one (the tick's plan);
a tick over an epic, a single card and a batch; a repeated tick and a restart over a pending run; `stop` and
`stop-all` with `start`; a `403` on the tracker read and on the write; a card held by another executor (the lease);
the return to the manual path through the same CLI; a preview project beside the local one.
"""
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2] / "harness"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_harness.ports import tracker  # noqa: E402  setup only: the cards, the labels and their readback
from agent_harness.settings.config import Project  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rehearse_batch_delivery import ID, git, toml_of, ACME  # noqa: E402
import tomllib  # noqa: E402

BOARD = r'''
import json, os, sys
board = os.environ["FAKE_BOARD"]
args = sys.argv[1:]
tasks = json.load(open(board)) if os.path.exists(board) else {}
def save():
    json.dump(tasks, open(board, "w"))
if args[:2] == ["kanban", "create"]:
    task_id = f"t_{len(tasks) + 1}"
    tasks[task_id] = {"task": {"id": task_id, "status": "ready"}, "runs": [], "events": []}
    save()
    print(json.dumps({"id": task_id}))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(tasks[args[2]]))
elif args[:2] == ["kanban", "list"]:
    print(json.dumps([t["task"] for t in tasks.values()]))
elif args[:2] == ["kanban", "block"]:
    tasks[args[2]]["task"]["status"] = "blocked"
    tasks[args[2]]["events"].append({"kind": "blocked", "payload": {"reason": args[3]}})
    save()
elif args[:2] == ["kanban", "unblock"]:
    tasks[args[2]]["task"]["status"] = "ready"
    save()
'''
DRIVER = r'''
import sys
sys.path.insert(0, sys.argv[1])
from agent_harness import cli
cli.doctor_pass = lambda machine, dry_run: {"problems": [], "stop": False}      # the real doctor is run apart
cli.pick_pair = lambda machine, args: (getattr(args, "worker", None) or "w", getattr(args, "reviewer", None) or "r")
sys.exit(cli.main(sys.argv[2:]))
'''
checks = []


def check(name, condition, detail=""):
    detail = detail if isinstance(detail, str) else repr(detail)
    checks.append((name, bool(condition)))
    print(f"{'ok  ' if condition else 'FAIL'} {name}" + (f"  [{detail}]" if detail else ""))


class Recorder:
    """A loopback forwarding proxy in front of the sandbox: the tick's config points at it, so it sees the method, the
    path, the answered status and the token of every request the tick process itself sent (and nothing else)."""

    def __init__(self, upstream):
        parts = urllib.parse.urlsplit(upstream)
        self.upstream = f"{parts.scheme}://{parts.netloc}"
        self.entries = []
        recorder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _forward(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if self.command != "GET" else None
                headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
                request = urllib.request.Request(recorder.upstream + self.path, data=body, method=self.command,
                                                 headers=headers)
                try:
                    with urllib.request.urlopen(request, timeout=60) as answer:
                        code, data = answer.status, answer.read()
                except urllib.error.HTTPError as refused:
                    code, data = refused.code, refused.read()
                recorder.entries.append((self.command, self.path, code, self.headers.get("Authorization", "")))
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _forward

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.api = f"http://127.0.0.1:{self.server.server_port}{parts.path}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def tick_met_403(entries, path, number):
    """Did the tick's own recorded requests meet a 403 where the scene needs it? `read`: a GET of the issues answered
    403. `write`: a POST of the comment on this card (the claim) answered 403, and no POST of it was accepted."""
    if path == "read":
        hits = [e for e in entries if e[0] == "GET" and urllib.parse.urlsplit(e[1]).path.endswith("/issues")]
        return (bool(hits) and all(e[2] == 403 for e in hits)), f"{[(m, p, c) for m, p, c, _ in entries][-4:]}"
    hits = [e for e in entries if e[0] == "POST" and urllib.parse.urlsplit(e[1]).path.endswith(f"/issues/{number}/comments")]
    return (bool(hits) and all(e[2] == 403 for e in hits)), f"{[(m, p, c) for m, p, c, _ in entries][-4:]}"


def main(api, token_file, reader=None, blind=None):
    if not (reader and blind):
        print("INCOMPLETE: the 403 scenes (a read and a write) are mandatory; pass --reader-token and --blind-token",
              file=sys.stderr)
        return 2
    host = urllib.parse.urlsplit(api).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit(f"refusing {api}: a rehearsal runs on a loopback sandbox only")
    work = Path(tempfile.mkdtemp(prefix="rehearsal-500-")).resolve()
    try:
        return rehearse(api, token_file, work, reader, blind)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def rehearse(api, token_file, work, reader, blind):
    acme = tomllib.loads(ACME.read_text(encoding="utf-8"))
    check("production acme stays a preview", acme["delivery"] == "preview")
    origin, repo = work / "origin.git", work / "repo"
    git(work, "init", "-q", "--bare", "-b", "master", str(origin))
    git(work, "clone", "-q", str(origin), str(repo))
    (repo / ".forgejo" / "issue_template").mkdir(parents=True)
    (repo / ".forgejo" / "issue_template" / "task.md").write_text(
        "---\nname: Задача\n---\nИсполнитель: —\nЖивая проверка: <что проверить>\n\n## Цель\nЧто нужно сделать.\n",
        encoding="utf-8")
    for name, text in (("a.py", "a = 1\n"), ("b.py", "b = 1\n"), ("c.py", "c = 1\n"), ("x.py", "x = 1\n"),
                       ("y.py", "y = 1\n"), ("z.py", "z = 1\n"), ("AGENTS.md", "rules\n")):
        (repo / name).write_text(text)
    (repo / ".gitignore").write_text(".worktrees\nok.flag\nAGENTS.md\n")
    git(repo, "add", "-A")
    git(repo, *ID, "commit", "-q", "-m", "base")
    git(repo, "push", "-q", "origin", "master")
    remote_before = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    hooks = work / "hooks"
    hooks.mkdir()
    hook = hooks / "commit-msg"
    hook.write_text("#!/bin/sh\ngrep -Eiq 'co-authored-by' \"$1\" && exit 1\nexit 0\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    git(repo, "config", "core.hooksPath", str(hooks))
    bin_dir, home = work / "bin", work / "home"
    bin_dir.mkdir()
    home.mkdir()
    stand_in = bin_dir / "hermes"
    stand_in.write_text(f"#!{sys.executable}\n{BOARD}")
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IEXEC)
    (work / "driver.py").write_text(DRIVER)
    board = work / "board.json"
    auth = {"Authorization": f"token {Path(token_file).read_text().strip()}"}
    path = ":".join([str(bin_dir), "/usr/bin", "/bin"])
    check("no `gh` on the rehearsal's PATH", shutil.which("gh", path=path) is None)

    # ---- setup: the sandbox project (local delivery), a preview project and, per token, the failing variants
    machine = work / "machine.toml"
    base = {"repo": str(repo), "tracker": "forgejo", "token_file": str(token_file), "api": api,
            "identity": "anon <anon@localhost>", "utc": True}
    acme_table = {k: v for k, v in acme.items() if k in ("statuses", "deliveries")}

    def machine_text(name, token, key="reh", api=api):
        return toml_of({"projects": {
            name: {**{**base, "api": api}, "key": key, "target": "master", "delivery": "local", "prepare": "true",
                   "verify": "test -f ok.flag", "token_file": str(token), "statuses": acme_table["statuses"]},
            "preview": {**base, "key": "pre", "target": "master", "delivery": "preview",
                        "statuses": acme_table["statuses"]}}})
    machine.write_text(machine_text("sandbox", token_file), encoding="utf-8")
    project = Project(name="sandbox", repo=str(repo), key="reh", target="master", delivery="local", tracker="forgejo",
                      token_file=str(token_file), api=api, statuses=acme["statuses"])
    flow = tracker.build(project).workflow(modules={"agent": "агент"})
    print("labels:", len(flow.reconcile_labels()))
    controls_file = work / "controls.json"

    env = {"PATH": path, "HOME": str(home), "HARNESS_HERMES": str(stand_in), "FAKE_BOARD": str(board),
           "FAKE_KANBAN_LOG": str(work / "kanban.log"), "TZ": "UTC", "LANG": "C.UTF-8"}

    def harness(*args, config=machine):
        done = subprocess.run([sys.executable, str(work / "driver.py"), str(HARNESS.parent), "--config", str(config),
                               *args], capture_output=True, text=True, env=env, timeout=300)
        return done.returncode, done.stdout, done.stderr

    def queue(entries):
        controls_file.write_text(json.dumps({"queue": entries}))

    def cards_q(numbers, project_name="sandbox"):
        return [{"kind": "card", "project": project_name, "number": n} for n in numbers]

    def plan(config=machine):
        code, out, err = harness("tick", "--dry-run", "--json", config=config)
        found = json.loads(out.strip().splitlines()[-1]) if code == 0 and out.strip() else {"queue": [], "waiting": []}
        return [item["ref"] for item in found["queue"]], {item["ref"]: item["reason"]["kind"] for item in found["waiting"]}

    def tick(config=machine):
        return harness("tick", config=config)

    def card(task_id, live="—", parent=None, blocked_by=()):
        body = f"Живая проверка: {live}\n\n## Цель\nMake it so.\n"
        return flow.create(task_id, f"Card {task_id}", "ready", body, ["agent"], parent=parent,
                           blocked_by=list(blocked_by), owner_word="rehearsal").number

    def status(number):
        return flow.task(number).statuses

    def ref(name):
        return git(repo, "rev-parse", f"refs/heads/{name}")

    def merges(name="master"):
        return git(repo, "rev-list", "--merges", "--first-parent", name).splitlines()

    def shown(number):
        code, out, _ = harness("kanban", "show", f"reh-{number}")
        return json.loads(out) if code == 0 else {}

    def claims(number):
        return [c["body"] for c in flow.claims.journal(number) if c["body"].startswith(flow.form.claim_prefix.strip())]

    def worker(number, name, text):
        """The worker's turn, played here: a commit with the card's trailer and the board task done."""
        s = shown(number)
        tree = Path(s["worktree"])
        (tree / name).write_text(text)
        git(tree, "add", name)
        task = flow.task(number)
        git(tree, *ID, "commit", "-q", "-m", f"feat: {task.name}\n\nTask: {task.task_id} #{number}")
        (tree / "ok.flag").write_text("")
        tasks = json.loads(board.read_text())
        tasks[s["tasks"][-1]]["task"]["status"] = "done"
        board.write_text(json.dumps(tasks))

    def phase(number):
        return shown(number).get("phase")

    # ---- cards: an epic with two members (the second blocked by the first), a single card, a batch of three
    flow_epic = flow.create("E.0", "Epic E", "epic", "Живая проверка: —\n\n## Цель\nAn epic.\n", ["agent"],
                            owner_word="rehearsal").number
    e1 = card("E.1", parent="E.0")
    e2 = card("E.2", parent="E.0", blocked_by=["E.1"])
    s1 = card("S.1")
    s2 = card("S.2")
    p1, p2, p3 = card("P.1"), card("P.2"), card("P.3")
    flow.block(p2, p1)
    flow.block(p3, p2)
    holder = flow.create("P.0", "Queue P", "epic", "Партия: batch/p-1\nОчередь: P.1, P.2, P.3\n"
                         "Живая проверка: —\n\n## Цель\nA batch.\n", ["agent"], owner_word="rehearsal").number
    git(repo, "branch", "batch/p-1", "master")
    number_of = {"E.1": e1, "E.2": e2, "S.1": s1, "S.2": s2, "P.1": p1, "P.2": p2, "P.3": p3}
    name_of = {v: k for k, v in number_of.items()}

    # ---- the order: the old queue (the `Очередь:` line of the queue card) against the new one (the tick's plan)
    old = [number_of[x.strip()] for x in flow.task(holder).body.split("Очередь:")[1].splitlines()[0].split(",")]
    queue([{"kind": "card", "project": "sandbox", "number": s1},
           {"kind": "epic", "project": "sandbox", "name": str(flow_epic)}, *cards_q([p1, p2, p3])])
    ready, waits = plan()
    new = [int(r.split("-")[1]) for r in ready]
    print("old queue (Очередь: line):", [name_of[n] for n in old])
    print("new plan (tick, ready now):", [name_of[n] for n in new], "waiting:", {r: k for r, k in waits.items()})
    check("the plan lists the single card, the epic's first card and the batch's first card, in the owner's order",
          ready == [f"REH-{s1}", f"REH-{e1}", f"REH-{p1}"], ready)
    check("the dependent cards wait, with their reasons, and the check task waits for the batch",
          waits.get(f"REH-{e2}") == "blocked" and waits.get(f"REH-{p2}") in ("blocked", "external-blocker")
          and waits.get(f"REH-{p3}") == "batch-waiting", waits)
    print("difference old/new: the old line holds", [name_of[n] for n in old], "as one strand; the new plan adds",
          [name_of[n] for n in new if n not in old], "and orders the strands by the owner's queue")
    check("a dry tick starts and claims nothing", all(status(n) == ("ready",) for n in number_of.values())
          and not any(claims(n) for n in number_of.values()))

    # ---- a real tick: at most two runs at once, in the plan's order; nothing from the preview project
    code, out, err = tick()
    started = [n for n in number_of.values() if claims(n)]
    check("a real tick starts the first two cards of the plan only (max_active 2), each claimed once",
          code == 0 and sorted(started) == sorted([s1, e1]) and all(len(claims(n)) == 1 for n in started)
          and f"REH-{s1}" in err and "ACME" not in err, f"{code} {err[-160:]}")
    check("their runs are RUNNING and their cards are in-progress", phase(s1) == "RUNNING" and status(s1) == ("in-progress",))
    code, out, err = tick()
    check("a repeated tick (a new process) claims nothing and starts nothing",
          code == 0 and sorted(n for n in number_of.values() if claims(n)) == sorted([s1, e1]) and all(len(claims(n)) == 1 for n in (s1, e1)))

    # ---- delivery of the single card, a pending run, repeated ticks
    master0 = ref("master")
    worker(s1, "x.py", "x = 2\n")
    code, out, err = tick()
    check("the next tick delivers the single card: one merge into the local master, `merged` in Forgejo",
          code == 0 and f"reh-{s1} MERGED" in out and len(merges()) == 1 and status(s1) == ("merged",)
          and git(repo, "rev-parse", "master^1") == master0, out.strip()[-120:])
    after = merges()
    for _ in range(2):
        tick()
    check("repeated ticks neither merge nor claim it again", merges() == after and len(claims(s1)) == 1)
    labels = json.loads(urllib.request.urlopen(urllib.request.Request(f"{api}/labels", headers=auth)).read())
    gone = next(item for item in labels if item["name"] == "status/merged")
    urllib.request.urlopen(urllib.request.Request(f"{api}/labels/{gone['id']}", method="DELETE", headers=auth))
    worker(e1, "a.py", "a = 2\n")
    code, out, err = tick()
    pending = merges()
    check("a status that cannot be written after the merge leaves the run STATUS_PENDING with one merge",
          phase(e1) == "STATUS_PENDING" and len(pending) == 2 and status(e1) == ("in-progress",), out + err[-150:])
    for _ in range(2):                                                 # a repeated tick, then a restart: new processes
        tick()
    check("a repeated tick and a restart over the pending run: no second merge, no second claim, no release",
          merges() == pending and len(claims(e1)) == 1 and flow.claims.holder(e1) == f"harness:reh-{e1}")
    flow.reconcile_labels()                                           # the label comes back
    code, out, err = tick()
    check("with the label back, the next tick finishes the statuses and still merges nothing more",
          phase(e1) == "MERGED" and status(e1) == ("merged",) and merges() == pending, out.strip()[-100:])

    # ---- stop and stop-all
    ready, waits = plan()
    code, out, err = tick()                                           # e2 (unblocked) and p1 start, S.2 is not queued
    check("the unblocked card of the epic and the batch's first card start, each claimed once",
          flow.claims.holder(e2) == f"harness:reh-{e2}" and flow.claims.holder(p1) == f"harness:reh-{p1}"
          and len(claims(e2)) == len(claims(p1)) == 1, ready)
    queue([*cards_q([s2, p2, p3])])
    code, out, err = harness("stop")
    check("`stop` takes no new cards", code == 0 and "no new cards" in out, out.strip())
    claimed_before = {n: len(claims(n)) for n in number_of.values()}
    tick()
    check("a tick under `stop` claims nothing new", {n: len(claims(n)) for n in number_of.values()} == claimed_before
          and not claims(s2))
    worker(p1, "y.py", "y = 2\n")
    tick()
    check("a started card is still delivered under `stop` (into the batch branch, not master)",
          status(p1) == ("in-batch",) and len(merges("batch/p-1")) == 1 and len(merges()) == len(pending))
    code, out, err = harness("stop-all")
    tasks = json.loads(board.read_text())
    blocked_by_owner = [t for t in tasks.values() if t["task"]["status"] == "blocked"]
    live_before = {k for k, v in tasks.items() if v["task"]["status"] == "blocked"}
    check("`stop-all` blocks the board tasks that work and does not touch the cards, Git or the leases",
          code == 0 and blocked_by_owner and flow.claims.holder(e2) == f"harness:reh-{e2}" and status(e2) == ("in-progress",), out.strip())
    tick()
    check("a tick after `stop-all` still claims nothing", not claims(s2))
    code, out, err = harness("start")
    tasks = json.loads(board.read_text())
    check("`start` resumes exactly the tasks `stop-all` stopped",
          code == 0 and not [k for k in live_before if tasks[k]["task"]["status"] == "blocked"], out.strip())

    # ---- the epic's last card, then the batch through the tick: the check task is the last, master moves only from it
    queue(cards_q([p2, p3]))
    worker(e2, "a.py", "a = 3\n")
    tick()
    check("the epic's second card is merged after its blocker, in order", status(e2) == ("merged",), status(e2))
    master_before_batch, merges_before_batch = ref("master"), len(merges())
    code, out, err = tick()
    check("the tick takes the batch's second card next (the first is in the batch)",
          flow.claims.holder(p2) == f"harness:reh-{p2}" and phase(p2) == "RUNNING", plan())
    worker(p2, "z.py", "z = 2\n")
    tick()
    check("the second member is in-batch and master has not moved", status(p2) == ("in-batch",) and ref("master") == master_before_batch)
    code, out, err = tick()
    check("the check task is taken last, on the batch branch itself",
          phase(p3) == "RUNNING" and git(shown(p3)["worktree"], "branch", "--show-current") == "batch/p-1", out + err[-100:])
    worker(p3, "c.py", "c = 2\n")
    code, out, err = tick()
    batch_merges = merges()
    check("the check task merges the batch into master once, every card is merged, the batch line is off",
          len(batch_merges) == merges_before_batch + 1 and all(status(n) == ("merged",) for n in (p1, p2, p3))
          and "Партия: —" in flow.task(holder).body, out.strip()[-120:])
    for _ in range(2):
        tick()
    check("repeated ticks over the delivered batch merge and claim nothing", merges() == batch_merges)

    # ---- negative: a card held by another executor (the lease), and 403 on the tracker
    s6 = card("S.6")
    flow.claims.claim(s6, "someone-else")
    queue(cards_q([s6]))
    ready, waits = plan()
    code, out, err = tick()
    check("a real tick over a card another executor holds does not take it: the lease stays, the owner is told once",
          code == 0 and flow.claims.holder(s6) == "someone-else" and phase(s6) is None and "someone-else" in err
          and not (repo / ".worktrees" / f"reh-{s6}").exists(), err.strip()[-160:])
    code, out, err = tick()
    check("the next tick does not ask again (the card is skipped until the owner edits `next-skipped.json`)",
          code == 0 and "someone-else" not in err and flow.claims.holder(s6) == "someone-else", err.strip()[-120:])
    code, out, err = harness("kanban", "start", "sandbox", str(s6), "--worker", "w", "--reviewer", "r")
    check("a card held by another executor is never started: the plan shows it, `kanban start` is refused, the lease stays",
          code == 1 and flow.claims.holder(s6) == "someone-else",
          f"{waits} {err.strip()[-100:]}")
    s3 = card("S.3")
    queue(cards_q([s3]))
    for label, token_path, path, what in (("a token that cannot read issues", blind, "read", "reads nothing"),
                                          ("a token that reads but cannot write", reader, "write", "claims nothing")):
        cfg = work / f"machine-{path}.toml"
        recorder = Recorder(api)
        try:
            cfg.write_text(machine_text("sandbox", token_path, api=recorder.api), encoding="utf-8")
            code, out, err = tick(config=cfg)
            seen = list(recorder.entries)
        finally:
            recorder.close()
        met, detail = tick_met_403(seen, path, s3)
        check(f"{label}: the tick's own {'GET of the issues' if path == 'read' else 'claim POST on the card'} was "
              f"answered with exactly 403 (seen by the recorder on the tick's requests)", met, detail)
        check(f"{label}: the tick used the scene's token on its requests",
              bool(seen) and all(e[3] == f"token {Path(token_path).read_text().strip()}" for e in seen), "")
        tree = repo / ".worktrees" / f"reh-{s3}"
        check(f"{label}: the tick {what} (a 403 is no start, no worktree, no run, no claim)",
              not claims(s3) and not tree.exists() and status(s3) == ("ready",), (out + err).strip()[-160:])
        if path == "read":
            check("the blind tick says the cards cannot be read (it met the 403, not another early error)",
                  "cards cannot be read" in out, out.strip()[-160:])

    # ---- the return to the manual path: the queue is empty, the same CLI starts and delivers a card by hand
    queue([])
    cards_before = {n: len(claims(n)) for n in number_of.values()}
    code, out, err = tick()
    check("with an empty queue a tick starts nothing", code == 0 and {n: len(claims(n)) for n in number_of.values()} == cards_before)
    s4 = card("S.4")
    code, out, err = harness("kanban", "start", "sandbox", str(s4), "--worker", "w", "--reviewer", "r")
    check("the manual `kanban start` works through the same CLI", code == 0 and phase(s4) == "RUNNING", err.strip()[-100:])
    worker(s4, "b.py", "b = 2\n")
    code, out, err = harness("kanban", "sweep")
    check("the manual `kanban sweep` delivers it", f"reh-{s4} MERGED" in out and status(s4) == ("merged",), out + err[-100:])
    s5 = card("S.5")
    queue(cards_q([s5], "preview"))
    ready, waits = plan()
    code, out, err = tick()
    check("a preview project beside it: the plan shows its card, a real tick never claims or starts it",
          code == 0 and ready == [f"PRE-{s5}"] and not claims(s5) and status(s5) == ("ready",), f"{ready} {out.strip()[-80:]}")

    # ---- the remote and the tree
    remote_after = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    check("the remote's refs are unchanged", remote_after == remote_before, remote_after.replace("\n", "; "))
    check("the main tree is clean and on master", git(repo, "status", "--porcelain") == ""
          and git(repo, "branch", "--show-current") == "master")
    print("master log:\n" + git(repo, "log", "--oneline", "--graph", "-12", "master"))
    failed = [name for name, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks held" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    args = sys.argv[1:]
    options = {}
    for flag in ("--reader-token", "--blind-token"):
        if flag in args:
            i = args.index(flag)
            options[flag] = args[i + 1]
            del args[i:i + 2]
    if len(args) != 2:
        sys.exit(__doc__)
    sys.exit(main(args[0], args[1], options.get("--reader-token"), options.get("--blind-token")))
