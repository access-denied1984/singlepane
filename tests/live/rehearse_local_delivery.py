#!/usr/bin/env python3
"""A live rehearsal of the local delivery on a throwaway Forgejo and a throwaway Git repository.

  rehearse_local_delivery.py <api base of the sandbox repo> <token file>

The API base is `http://127.0.0.1:<port>/api/v1/repos/<owner>/<repo>` of an empty sandbox repository; the script
refuses anything that is not loopback, so the production tracker can never be the target. It makes the labels and cards
through the harness's own card process (`Workflow.reconcile_labels`, `Workflow.create`), builds a temporary Git
repository with a bare `origin`, runs the strategy through `kanban_run.start` and `deliver` and reads everything back:
the first-parent merge, the head's ancestry, the card's status and journal, and that the remote's refs did not change.
The Hermes board is a stand-in script (the board is not the subject); no production tracker, repository or board is
touched. Exit code 0 only when every check held."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_harness.core import delivery, handoff, kanban_run, planning  # noqa: E402
from agent_harness.ports import tracker  # noqa: E402
from agent_harness.settings.config import Project  # noqa: E402
from agent_harness.adapters.forgejo.forgejo_plan import ForgejoPort  # noqa: E402

ACME = Path(__file__).resolve().parents[1] / "fixtures" / "config_repo" / "projects" / "acme.toml"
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


def main(api, token_file):
    host = urllib.parse.urlsplit(api).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit(f"refusing {api}: a rehearsal runs on a loopback sandbox only")
    work = Path(tempfile.mkdtemp(prefix="rehearsal-498-")).resolve()
    try:
        return rehearse(api, token_file, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def rehearse(api, token_file, work):
    statuses = tomllib.loads(ACME.read_text(encoding="utf-8"))["statuses"]
    origin, repo = work / "origin.git", work / "repo"
    git(work, "init", "-q", "--bare", "-b", "master", str(origin))
    git(work, "clone", "-q", str(origin), str(repo))
    (repo / ".forgejo" / "issue_template").mkdir(parents=True)
    (repo / ".forgejo" / "issue_template" / "task.md").write_text(
        "---\nname: Задача\n---\nИсполнитель: —\nЖивая проверка: <что проверить>\n\n## Цель\nЧто нужно сделать.\n",
        encoding="utf-8")
    (repo / "x.py").write_text("x = 1\nline = 1\n")
    (repo / ".gitignore").write_text(".worktrees\nok.flag\n")
    git(repo, "add", "-A")
    git(repo, *ID, "commit", "-q", "-m", "base")
    git(repo, "push", "-q", "origin", "master")
    remote_before = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    master_base = git(repo, "rev-parse", "master")
    # a repository hook as in the real one: no attribution lines
    hooks = work / "hooks"
    hooks.mkdir()
    hook = hooks / "commit-msg"
    hook.write_text("#!/bin/sh\ngrep -Eiq 'co-authored-by' \"$1\" && exit 1\nexit 0\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    git(repo, "config", "core.hooksPath", str(hooks))
    board = work / "hermes"
    board.write_text(f"#!{sys.executable}\n{BOARD}")
    board.chmod(board.stat().st_mode | stat.S_IEXEC)
    os.environ.update(HARNESS_HERMES=str(board), FAKE_BOARD=str(work / "board.json"))

    project = Project(name="sandbox", repo=str(repo), key="reh", target="master", delivery="local", tracker="forgejo",
                      token_file=str(token_file), api=api, statuses=statuses, identity="anon <anon@localhost>", utc=True,
                      prepare="true", verify="test -f ok.flag")
    client = tracker.build(project)
    flow = client.workflow(modules={"agent": "агент"})
    print("labels:", len(flow.reconcile_labels()))
    body = "Живая проверка: {live}\n\n## Цель\n{goal}\n"
    names = {}
    for task_id, live in (("REH.1", "—"), ("REH.2", "на стенде"), ("REH.3", "—"), ("REH.4", "—")):
        names[task_id] = flow.create(task_id, f"Card {task_id}", "ready", body.format(live=live, goal="Make x faster."),
                                     ["agent"], owner_word="rehearsal").number
    n1, n2, n3, n4 = (names[k] for k in ("REH.1", "REH.2", "REH.3", "REH.4"))
    port = tracker.build(project).handoff_port(project)

    # the planner: the live card stays on the manual boundary, the others are ready
    plan = planning.plan(ForgejoPort(flow), [{"kind": "card", "number": n} for n in (n1, n2, n3, n4)],
                         delivery.for_project(project))
    check("planner: ready cards are the three without a live step", plan.ready == [n1, n3, n4], str(plan.ready))
    check("planner: the live card waits as `live`", plan.waiting.get(n2) and plan.waiting[n2].kind == "live")

    state = work / "state"
    notes = []

    def start(number):
        return kanban_run.start(project, number, state, client, worker="w", reviewer="r")

    def commit(s, message, text="x = 2\nline = 1\n"):
        tree = Path(s["worktree"])
        (tree / "x.py").write_text(text)
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "-m", message)
        (tree / "ok.flag").write_text("")
        tasks = json.loads((work / "board.json").read_text())
        tasks[s["tasks"][-1]]["task"]["status"] = "done"
        (work / "board.json").write_text(json.dumps(tasks))

    def deliver(number):
        return kanban_run.deliver(project, state, f"reh-{number}", client, notes.append,
                                  open_pr=lambda **_: sys.exit("a pull request was opened"))

    # a live card is not started
    try:
        start(n2)
        check("start of the live card is refused", False)
    except kanban_run.KanbanError as error:
        check("start of the live card is refused", "live" in str(error), str(error)[:80])
    check("the live card was not claimed", port.look(n2).holder is None)

    # the race with /task: another session holds the card first
    flow.claim(n3, "hermes:task-session")
    try:
        start(n3)
        check("a card claimed by /task is not started", False)
    except kanban_run.KanbanError as error:
        check("a card claimed by /task is not started", "hermes:task-session" in str(error), str(error)[:80])
    check("the /task claim is intact and no worktree was made",
          port.look(n3).holder == "hermes:task-session" and not (repo / ".worktrees" / f"reh-{n3}").exists())

    # the full path on card 1
    s = start(n1)
    look = port.look(n1)
    check("claimed before work, by the run's executor", look.holder == f"harness:reh-{n1}" and not look.takeable,
          look.holder)
    try:
        start(n1)
        check("a second start of the same card makes no second run", False)
    except kanban_run.KanbanError as error:
        check("a second start of the same card makes no second run", "already" in str(error))
    commit(s, f"perf(x): make x fast\n\nTask: {look.reference}")
    head = git(s["worktree"], "rev-parse", "HEAD")
    phase = deliver(n1)
    state1 = kanban_run.load(state, f"reh-{n1}")
    merge = git(repo, "rev-list", "--merges", "--first-parent", "-1", "master")
    check("run is MERGED", phase == "MERGED", phase)
    check("master got one --no-ff merge whose second parent is the head",
          git(repo, "rev-parse", f"{merge}^2") == head and git(repo, "rev-parse", "master") == merge, merge[:9])
    check("merge title carries the card", git(repo, "log", "-1", "--format=%s", merge) == f"Merge {look.reference}: Card REH.1",
          git(repo, "log", "-1", "--format=%s", merge))
    check("head is an ancestor of the local master",
          subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, "master"]).returncode == 0)
    check("recorded SHA is the merge", state1["merged"] == merge)
    after = port.look(n1)
    task = flow.task(n1)
    check("card read back: closed as merged, executor cleared", (after.settled, task.statuses, after.holder)
          == (True, ("merged",), None), f"{task.statuses} {task.state}")
    journal = [c["body"] for c in flow.claims.journal(n1)]
    check("journal: one claim and one release", journal.count(f"Занята: harness:reh-{n1}") == 1
          and journal.count(f"Освобождена: harness:reh-{n1}") == 1, str(journal))
    check("the main tree is clean and on master", git(repo, "status", "--porcelain") == ""
          and git(repo, "branch", "--show-current") == "master")

    # a stop between the merge and the status, then the repeat without a second merge
    s4 = start(n4)
    look4 = port.look(n4)
    commit(s4, f"perf(x): again\n\nTask: {look4.reference}", "x = 3\nline = 1\n")
    real = client.handoff_port(project)

    class Flaky:
        """The tracker answers the status write with an error once, as a lost answer would."""
        failed = False

        def __getattr__(self, name):
            return getattr(real, name)

        def finish(self, number, executor):
            if not Flaky.failed:
                Flaky.failed = True
                raise handoff.SettlePending("the status write failed (rehearsed)")
            return real.finish(number, executor)

    flaky = Flaky()
    client.handoff_port = lambda project: flaky
    merges_before = git(repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
    phase = deliver(n4)
    merges_mid = git(repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
    check("the failed status write leaves STATUS_PENDING, one more merge",
          phase == "STATUS_PENDING" and len(merges_mid) == len(merges_before) + 1, phase)
    check("the card is neither free nor finished", (port.look(n4).holder, port.look(n4).settled)
          == (f"harness:reh-{n4}", False))
    phase = deliver(n4)
    merges_after = git(repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
    check("the repeat finishes the status without a second merge", phase == "MERGED" and merges_after == merges_mid,
          phase)
    check("card 4 read back as merged", flow.task(n4).statuses == ("merged",) and port.look(n4).settled)

    # the remote
    remote_after = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    check("the remote's refs are unchanged", remote_after == remote_before, remote_after.replace("\n", "; "))
    check("origin/master in the repo is still the base", git(repo, "rev-parse", "origin/master") == master_base)
    check("local master moved", git(repo, "rev-parse", "master") != master_base)
    print("master log:\n" + git(repo, "log", "--oneline", "--graph", "-8", "master"))
    print("owner messages:", *notes, sep="\n  ")
    failed = [name for name, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks held" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
