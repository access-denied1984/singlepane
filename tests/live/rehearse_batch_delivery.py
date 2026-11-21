#!/usr/bin/env python3
"""A live rehearsal of the batch delivery through the harness's public commands, on a throwaway Forgejo and a
throwaway Git repository.

  rehearse_batch_delivery.py <api base of the sandbox repo> <token file>

The API base is `http://127.0.0.1:<port>/api/v1/repos/<owner>/<repo>` of an empty sandbox repository; the script
refuses anything that is not loopback, so the production tracker can never be the target. The cards are made through
the harness's own card process (setup), a machine file for a `delivery = "local"` sandbox project is written to a
temporary directory, and then everything under test is the harness's CLI as a subprocess: `harness tick --dry-run
--json`, `harness kanban start`, `harness kanban sweep`, `harness kanban show`. The script imports nothing of the
delivery (no batch_delivery, no kanban_run): it reads back Git (the batch ref, the first-parent merges, the remote's
refs) and the tracker (statuses, executor lines, the batch line). The Hermes board is a stand-in script (the board is
not the subject), and the worker is played by this script: a commit in the run's worktree and the board task done.

Four scenes: a `preview` project that never starts; `plain` (no live step; a status write fails after the merge and the
next sweep finishes it without a second merge); `blocked` (a live step and a changed delivery path: nothing merges,
the run shows WAITING); `word` (a live step, no delivery path: the merge waits for the owner's word, then merges and
the cards await the live check). Nothing plays the game, talks to a stand server or takes a lease.
In the sandbox the harness token and the owner are one account (`owner_logins`); in production they must differ.
Exit code 0 only when every check held.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2] / "harness"
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_harness import tracker  # noqa: E402  setup only: the cards, the labels, the readback of the card process
from agent_harness.config import Project  # noqa: E402

ACME = Path(__file__).resolve().parents[3] / "projects" / "acme.toml"
ID = ("-c", "user.name=anon", "-c", "user.email=anon@localhost")
BOARD = r'''
import json, os, sys
board = os.environ["FAKE_BOARD"]
args = sys.argv[1:]
tasks = json.load(open(board)) if os.path.exists(board) else {}
if args[:2] == ["kanban", "create"]:
    task_id = f"t_{len(tasks) + 1}"
    tasks[task_id] = {"task": {"id": task_id, "status": "ready"}, "runs": [], "events": []}
    json.dump(tasks, open(board, "w"))
    print(json.dumps({"id": task_id}))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(tasks[args[2]]))
'''
checks = []


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "TZ": "UTC"}).stdout.strip()


def check(name, condition, detail=""):
    checks.append((name, bool(condition)))
    print(f"{'ok  ' if condition else 'FAIL'} {name}" + (f"  [{detail}]" if detail else ""))


def toml_of(table, path=()):
    """A TOML text of nested dicts of strings, booleans, integers and lists of strings."""
    lines, nested = [], []
    for key, value in table.items():
        if isinstance(value, dict):
            nested.append((key, value))
        else:
            lines.append(f"{json.dumps(key)} = {json.dumps(value, ensure_ascii=False)}")
    out = ([f"[{'.'.join(json.dumps(p) for p in path)}]"] if path else []) + lines + [""]
    for key, value in nested:
        out += toml_of(value, (*path, key)).splitlines()
    return "\n".join(out) + "\n"


def main(api, token_file):
    host = urllib.parse.urlsplit(api).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit(f"refusing {api}: a rehearsal runs on a loopback sandbox only")
    work = Path(tempfile.mkdtemp(prefix="rehearsal-499-")).resolve()
    try:
        return rehearse(api, token_file, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def rehearse(api, token_file, work):
    acme = tomllib.loads(ACME.read_text(encoding="utf-8"))
    check("production acme stays a preview", acme["delivery"] == "preview")
    origin, repo = work / "origin.git", work / "repo"
    git(work, "init", "-q", "--bare", "-b", "master", str(origin))
    git(work, "clone", "-q", str(origin), str(repo))
    (repo / ".forgejo" / "issue_template").mkdir(parents=True)
    (repo / ".forgejo" / "issue_template" / "task.md").write_text(
        "---\nname: Задача\n---\nИсполнитель: —\nЖивая проверка: <что проверить>\n\n## Цель\nЧто нужно сделать.\n",
        encoding="utf-8")
    (repo / "server").mkdir()
    for name, text in (("server/app.py", "app = 1\n"), ("x.py", "x = 1\n"), ("y.py", "y = 1\n"), ("z.py", "z = 1\n")):
        (repo / name).write_text(text)
    (repo / ".gitignore").write_text(".worktrees\nok.flag\n")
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
    stand_in = work / "hermes"
    stand_in.write_text(f"#!{sys.executable}\n{BOARD}")
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IEXEC)
    board = work / "board.json"
    auth = {"Authorization": f"token {Path(token_file).read_text().strip()}"}

    # setup: the machine file of a sandbox project that delivers locally, and a preview project
    machine = work / "machine.toml"
    base = {"repo": str(repo), "tracker": "forgejo", "token_file": str(token_file), "api": api,
            "identity": "anon <anon@localhost>", "utc": True}
    machine.write_text(toml_of({"projects": {
        "sandbox": {**base, "key": "reh", "target": "master", "delivery": "local", "prepare": "true",
                    "verify": "test -f ok.flag", "owner_logins": ["sandbox"], "statuses": acme["statuses"]},
        "preview": {**base, "key": "pre", "target": "master", "delivery": "preview", "statuses": acme["statuses"]}}}),
        encoding="utf-8")
    project = Project(name="sandbox", repo=str(repo), key="reh", target="master", delivery="local", tracker="forgejo",
                      token_file=str(token_file), api=api, statuses=acme["statuses"])
    client = tracker.build(project)
    flow = client.workflow(modules={"agent": "агент"})
    print("labels:", len(flow.reconcile_labels()))

    env = {**os.environ, "HARNESS_HERMES": str(stand_in), "FAKE_BOARD": str(board)}
    env.pop("PYTHONPATH", None)

    def harness(*args):
        done = subprocess.run([sys.executable, str(HARNESS), "--config", str(machine), *args], capture_output=True,
                              text=True, env=env, timeout=300)
        return done.returncode, done.stdout, done.stderr

    def plan(numbers):
        (work / "controls.json").write_text(json.dumps({"queue": [
            {"kind": "card", "project": "sandbox", "number": n} for n in numbers]}))
        code, out, err = harness("tick", "--dry-run", "--json")
        found = json.loads(out.strip().splitlines()[-1]) if code == 0 and out.strip() else {"queue": [], "waiting": []}
        return [item["ref"] for item in found["queue"]], {item["ref"]: item["reason"]["kind"] for item in found["waiting"]}

    def card(task_id, live):
        body = f"Живая проверка: {live}\n\n## Цель\nMake it so.\n"
        return flow.create(task_id, f"Card {task_id}", "ready", body, ["agent"], owner_word="rehearsal").number

    def make_batch(tag, live, branch):
        numbers = [card(f"{tag}.{i}", live) for i in (1, 2, 3)]
        flow.block(numbers[1], numbers[0])
        flow.block(numbers[2], numbers[1])
        holder = flow.create(f"{tag}.0", f"Queue {tag}", "epic", f"Партия: {branch}\nОчередь: {tag}.1, {tag}.2, {tag}.3\n"
                             "Живая проверка: —\n\n## Цель\nA batch.\n", ["agent"], owner_word="rehearsal").number
        git(repo, "branch", branch, "master")
        return numbers, holder

    def status(number):
        return flow.task(number).statuses

    def ref(name):
        return git(repo, "rev-parse", f"refs/heads/{name}")

    def merges(name):
        return git(repo, "rev-list", "--merges", "--first-parent", name).splitlines()

    def shown(number):
        code, out, _ = harness("kanban", "show", f"reh-{number}")
        return json.loads(out) if code == 0 else {}

    def start(number):
        return harness("kanban", "start", "sandbox", str(number), "--worker", "w", "--reviewer", "r")

    def worker(number, path, text, ok_flag=False):
        """The worker's turn, played here: a commit with the card's trailer and the board task done."""
        s = shown(number)
        tree = Path(s["worktree"])
        if path:
            (tree / path).write_text(text)
            git(tree, "add", path)
            task = flow.task(number)
            git(tree, *ID, "commit", "-q", "-m", f"feat: {task.name}\n\nTask: {task.task_id} #{number}")
        if ok_flag:
            (tree / "ok.flag").write_text("")
        tasks = json.loads(board.read_text())
        tasks[s["tasks"][-1]]["task"]["status"] = "done"
        board.write_text(json.dumps(tasks))
        return s

    def sweep():
        code, out, err = harness("kanban", "sweep")
        return code, out.strip(), err

    def asks(number):
        return [c["body"] for c in flow.claims.journal(number) if c["body"].startswith("Жду слова владельца")]

    # ------------------------------------------------------------ the preview project never starts
    probe = card("W.1", "—")
    code, out, err = harness("kanban", "start", "preview", str(probe), "--worker", "w", "--reviewer", "r")
    check("a preview project refuses `kanban start`, nothing claimed",
          code == 1 and "preview" in err and flow.claims.holder(probe) is None, err.strip()[-80:])

    # ------------------------------------------------------------ plain: a status write fails after the merge
    branch = "batch/p-1"
    (p1, p2, p3), holder = make_batch("P", "—", branch)
    ready, waits = plan([p1, p2, p3])
    check("tick plan: the first member is ready, the second is blocked by it, the check task waits for the batch",
          ready == [f"REH-{p1}"] and waits.get(f"REH-{p2}") in ("blocked", "external-blocker") and waits.get(f"REH-{p3}") == "batch-waiting",
          f"{ready} {waits}")
    code, out, err = start(p3)
    check("the check task cannot be started before its members (public start refuses it)",
          code == 1 and "batch" in err and flow.claims.holder(p3) is None, err.strip()[-90:])
    code, out, err = start(p1)
    s1 = shown(p1)
    check("`kanban start` of a member: its worktree is cut from the batch head, not master",
          code == 0 and git(s1["worktree"], "rev-parse", "HEAD") == ref(branch), out.strip()[-60:])
    master = ref("master")
    worker(p1, "x.py", "x = 2\n")
    code, out, err = sweep()
    check("`kanban sweep`: the member is merged into the batch branch (not master) and is in-batch in Forgejo",
          code == 0 and f"reh-{p1} IN_BATCH" in out and ref("master") == master and status(p1) == ("in-batch",)
          and len(merges(branch)) == 1 and flow.claims.holder(p1) is None, out)
    check("the member's run records the merge", shown(p1).get("merged") == ref(branch))
    ready, waits = plan([p2, p3])
    check("tick plan: the second member is ready now, the check task still waits",
          ready == [f"REH-{p2}"] and waits.get(f"REH-{p3}") == "batch-waiting", f"{ready} {waits}")
    start(p2)
    worker(p2, "y.py", "y = 2\n")
    sweep()
    check("the second member is in-batch too", status(p2) == ("in-batch",) and len(merges(branch)) == 2)
    code, out, err = start(p3)
    s3 = shown(p3)
    check("the check task starts last, on the batch branch itself",
          code == 0 and git(s3["worktree"], "branch", "--show-current") == branch, out.strip()[-60:])
    # a failing tracker write after the merge: the status label `merged` is gone
    labels = json.loads(urllib.request.urlopen(urllib.request.Request(f"{api}/labels", headers=auth)).read())
    gone = next(item for item in labels if item["name"] == "status/merged")
    urllib.request.urlopen(urllib.request.Request(f"{api}/labels/{gone['id']}", method="DELETE", headers=auth))
    head = ref(branch)
    worker(p3, None, None, ok_flag=True)
    code, out, err = sweep()
    mid = merges("master")
    check("a status that cannot be written after the merge leaves STATUS_PENDING, one merge, the line stays",
          f"reh-{p3} STATUS_PENDING" in out and len(mid) == 1 and git(repo, "rev-parse", f"{mid[0]}^2") == head
          and f"Партия: {branch}" in flow.task(holder).body, out)
    check("...and the cards are neither freed nor closed by a guess",
          status(p1) == ("in-batch",) and flow.task(p1).open and flow.claims.holder(p3) == f"harness:reh-{p3}")
    flow.reconcile_labels()                                   # the label comes back
    (Path(s3["worktree"]) / "ok.flag").unlink()                # a second final check would fail: it must not run
    code, out, err = sweep()
    check("the next sweep finishes the statuses without a second merge or a second final check",
          f"reh-{p3} MERGED" in out and merges("master") == mid
          and all(status(n) == ("merged",) and not flow.task(n).open for n in (p1, p2, p3)), out)
    check("the batch line is off the queue card, last", "Партия: —" in flow.task(holder).body)

    # ------------------------------------------------------------ blocked: a live step and a delivery path
    branch = "batch/b-1"
    (b1, b2, b3), holder2 = make_batch("L", "проверяется сценарием в L.3", branch)
    ready, waits = plan([b1])
    check("tick plan: a member with a live line is a ready batch member under the local delivery", ready == [f"REH-{b1}"],
          f"{ready} {waits}")
    start(b1)
    worker(b1, "server/app.py", "app = 2\n")
    sweep()
    start(b2)
    worker(b2, "y.py", "y = 3\n")
    sweep()
    check("both members of the live batch are in-batch", status(b1) == ("in-batch",) and status(b2) == ("in-batch",))
    start(b3)
    worker(b3, None, None, ok_flag=True)
    master = ref("master")
    code, out, err = sweep()
    wait = shown(b3).get("waiting", "")
    check("blocked: a live check before the merge, no channel the harness trusts: the run shows WAITING",
          code == 0 and f"reh-{b3}" not in out and "live" in wait and "доверяет" in wait
          and shown(b3)["phase"] == "RUNNING", wait[:90])
    check("...nothing merged, the members and the line untouched, the checker still held",
          ref("master") == master and status(b1) == ("in-batch",) and status(b3) == ("in-progress",)
          and f"Партия: {branch}" in flow.task(holder2).body and flow.claims.holder(b3) == f"harness:reh-{b3}")
    code, out2, err2 = sweep()
    check("a second sweep changes nothing and tells the owner nothing new",
          ref("master") == master and "доверяет" not in err2 and shown(b3).get("waiting") == wait)

    # ------------------------------------------------------------ word: a live step, no delivery path
    branch = "batch/w-1"
    (w1, w2, w3), holder3 = make_batch("A", "проверяется сценарием в A.3", branch)
    start(w1)
    worker(w1, "x.py", "x = 3\n")
    sweep()
    start(w2)
    worker(w2, "z.py", "z = 3\n")
    sweep()
    start(w3)
    worker(w3, None, None, ok_flag=True)
    master = ref("master")
    sweep()
    wait = shown(w3).get("waiting", "")
    check("no word: the run shows WAITING for the owner's word, the checker is awaiting-merge, nothing merged",
          "слов" in wait and ref("master") == master and status(w3) == ("awaiting-merge",)
          and len(asks(w3)) == 1 and asks(w3)[0].endswith(ref(branch)), wait[:80])
    sweep()
    check("a second sweep asks nothing again and merges nothing", len(asks(w3)) == 1 and ref("master") == master)
    flow.issues.comment(w3, "Слово владельца: влей партию A")       # the owner's word, as the owner writes it
    code, out, err = sweep()
    check("with the owner's word the batch merges and every card awaits the live check, none is verified",
          f"reh-{w3} MERGED" in out and all(status(n) == ("awaiting-live-check",) for n in (w1, w2, w3))
          and len(merges("master")) == 2, str([status(n) for n in (w1, w2, w3)]))
    check("the run says the live check is not done", shown(w3).get("live_pending") is True)

    # ------------------------------------------------------------ the remote and the tree
    remote_after = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    check("the remote's refs are unchanged", remote_after == remote_before, remote_after.replace("\n", "; "))
    check("the main tree is clean and on master", git(repo, "status", "--porcelain") == ""
          and git(repo, "branch", "--show-current") == "master")
    print("master log:\n" + git(repo, "log", "--oneline", "--graph", "-10", "master"))
    failed = [name for name, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks held" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
