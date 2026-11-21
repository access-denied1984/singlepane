#!/usr/bin/env python3
"""A live rehearsal of the batch delivery on a throwaway Forgejo and a throwaway Git repository.

  rehearse_batch_delivery.py <api base of the sandbox repo> <token file>

The API base is `http://127.0.0.1:<port>/api/v1/repos/<owner>/<repo>` of an empty sandbox repository; the script
refuses anything that is not loopback, so the production tracker can never be the target. It makes the labels and the
cards through the harness's own card process, builds a temporary Git repository with a bare `origin`, and runs the
batch strategy (batch_delivery.py) through the Forgejo adapter of the batch port, reading everything back: the batch
ref, the first-parent merges, each card's status and executor line, the batch line, the journal, and that the
remote's refs did not change. The live step is not run: the handoff is prepared and judged with a stand-in channel and
a stand-in lease, and nothing plays the game, talks to a stand server or takes a lease. Exit code 0 only when every
check held.

Three batches: `before` (a delivery path changed: the live check of the head comes first), `plain` (no live step; a
status write fails midway and the repeat finishes it without a second merge) and `after` (the merge waits for the
owner's word, the check follows).
"""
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
from agent_harness import batch_delivery, handoff, live_handoff, tracker  # noqa: E402
from agent_harness.config import Project  # noqa: E402
from agent_harness.forgejo_local import ForgejoBatch  # noqa: E402

ACME = Path(__file__).resolve().parents[3] / "projects" / "acme.toml"
ID = ("-c", "user.name=anon", "-c", "user.email=anon@localhost")
IDENTITY = "anon <anon@localhost>"
checks = []


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "TZ": "UTC"}).stdout.strip()


def check(name, condition, detail=""):
    checks.append((name, bool(condition)))
    print(f"{'ok  ' if condition else 'FAIL'} {name}" + (f"  [{detail}]" if detail else ""))


def raises(kind, action):
    try:
        action()
    except kind as error:
        return error
    return None


class Channel:
    """A stand-in for the channel that permits live effects; the real one does not exist yet."""

    def permits(self, handoff_, step):
        return True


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
    statuses = acme["statuses"]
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
    (repo / ".gitignore").write_text(".worktrees\n")
    git(repo, "add", "-A")
    git(repo, *ID, "commit", "-q", "-m", "base")
    git(repo, "push", "-q", "origin", "master")
    remote_before = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    project = Project(name="sandbox", repo=str(repo), key="reh", target="master", delivery="local", tracker="forgejo",
                      token_file=str(token_file), api=api, statuses=statuses, identity=IDENTITY, utc=True, owner_logins=("sandbox",))
    batch_delivery.require_local(project)
    client = tracker.build(project)
    flow = client.workflow(modules={"agent": "агент"})
    print("labels:", len(flow.reconcile_labels()))
    port = client.handoff_port(project)

    def card(task_id, live):
        body = f"Живая проверка: {live}\n\n## Цель\nMake it so.\n"
        return flow.create(task_id, f"Card {task_id}", "ready", body, ["agent"], owner_word="rehearsal").number

    def make_batch(tag, lives, branch):
        """Three cards (B.1 <- B.2 <- B.3 by blocks) and the queue card that carries the batch line."""
        numbers = [card(f"{tag}.{i}", live) for i, live in zip((1, 2, 3), lives)]
        flow.block(numbers[1], numbers[0])
        flow.block(numbers[2], numbers[1])
        holder = flow.create(f"{tag}.0", f"Queue {tag}", "epic", f"Партия: {branch}\nОчередь: {tag}.1, {tag}.2, {tag}.3\n"
                             "Живая проверка: —\n\n## Цель\nA batch.\n", ["agent"], owner_word="rehearsal").number
        git(repo, "branch", branch, "master")
        return numbers, holder

    def commit_task(number, branch, name, path, text, tag):
        tree = repo / ".worktrees" / name
        git(repo, "worktree", "add", "-q", "-b", f"task/{name}", str(tree), branch)
        (tree / path).write_text(text)
        git(tree, "add", path)
        look = port.look(number)
        git(tree, *ID, "commit", "-q", "-m", f"feat: {name}\n\nTask: {look.reference}")
        return tree

    def status(number):
        return flow.task(number).statuses

    def merges(name):
        return git(repo, "rev-list", "--merges", "--first-parent", name).splitlines()

    def integrate(number, tree, branch, **kw):
        return batch_delivery.integrate_member(repo, port, number, tree, branch=branch,
                                               executor=f"harness:reh-{number}", identity=IDENTITY, utc=True, wait=5,
                                               **kw)

    def checker(number, branch, name):
        return batch_delivery.open_checker(repo, port, number, repo / ".worktrees" / name, branch=branch)

    def deliver(number, branch, tree, **kw):
        kw.setdefault("run_tests", lambda path: subprocess.run(["test", "-f", str(Path(path) / "x.py")]).returncode == 0)
        return batch_delivery.deliver(repo, port, number, branch=branch, target="master", worktree=tree,
                                      executor=f"harness:reh-{number}", identity=IDENTITY, utc=True, wait=5, **kw)

    def claim(number):
        port.claim(number, f"harness:reh-{number}")

    # ---------------------------------------------------------------- batch 1: before (a delivery path is changed)
    branch = "batch/b-1"
    (n1, n2, n3), holder = make_batch("B", ["проверяется сценарием в B.3"] * 3, branch)
    foreign = card("X.1", "—")
    claim(n1)
    tree1 = commit_task(n1, branch, "b1", "server/app.py", "app = 2\n", "B")
    try:
        integrate(foreign, tree1, branch)
        check("a card of no batch is refused", False)
    except batch_delivery.Foreign as error:
        check("a card of no batch is refused", True, str(error)[:70])
    check("...and the batch ref did not move", git(repo, "rev-parse", branch) == git(repo, "rev-parse", "master"))
    stale = git(repo, "rev-parse", branch)
    git(repo, "branch", "other-ref", stale)
    try:
        integrate(n1, tree1, branch, expected="0" * 40)
        check("a ref that is not the expected head is refused", False)
    except batch_delivery.RefMoved as error:
        check("a ref that is not the expected head is refused", True, str(error)[:70])
    check("...and nothing moved, the card is still in progress",
          git(repo, "rev-parse", branch) == stale and status(n1) == ("in-progress",))
    merge1 = integrate(n1, tree1, branch)
    check("B.1 merged into the batch branch, in-batch read back from Forgejo",
          git(repo, "rev-parse", branch) == merge1 and status(n1) == ("in-batch",)
          and port.look(n1).holder is None, f"{merge1[:9]} {status(n1)}")
    check("master did not move", git(repo, "rev-parse", "master") == git(repo, "rev-parse", "origin/master"))
    try:
        checker(n3, branch, "c1")
        check("the checker is not taken while B.2 is not in-batch", False)
    except batch_delivery.NotReady as error:
        check("the checker is not taken while B.2 is not in-batch", "B.2" in str(error), str(error)[:70])
    claim(n2)
    tree2 = commit_task(n2, branch, "b2", "y.py", "y = 2\n", "B")
    integrate(n2, tree2, branch)
    claim(n3)
    ctree = checker(n3, branch, "c1")
    check("the checker worktree is on the batch branch itself", git(ctree, "branch", "--show-current") == branch)
    try:
        integrate(n2, tree2, branch)
        check("(a repeat of a merged task changes nothing)", True)
    except batch_delivery.BatchError:
        check("(a repeat of a merged task changes nothing)", False)
    late = card("B.9", "—")
    check("a card outside the queue cannot enter the batch",
          raises(batch_delivery.Foreign, lambda: integrate(late, tree1, branch)) is not None)
    head = git(repo, "rev-parse", branch)
    try:
        deliver(n3, branch, ctree)
        check("a changed delivery path needs a live check before the merge", False)
    except batch_delivery.EvidenceMissing as error:
        check("a changed delivery path needs a live check before the merge", True, str(error)[:70])
    check("...and master did not move", git(repo, "rev-parse", "master") == git(repo, "rev-parse", "origin/master"))

    # the handoff of the live step: prepared, judged, never run
    steps = [live_handoff.Step("lease", "lease", "lease.py acquire <request.json>", "farm_container:sandbox-ct",
                               "lease ids printed", "lease.py release"),
             live_handoff.Step("game", "game", "<the scenario of the batch>", "farm_container:sandbox-ct",
                               "state matches the scenario", "restore the container"),
             live_handoff.Step("read", "read", "lease.py status", "farm_container:sandbox-ct", "no open lease")]
    store = work / "live"
    handed = live_handoff.prepare(repo, branch=branch, holder="hermes:main-rehearsal", steps=steps, store=store)
    check("the handoff is bound to the batch head", handed.sha == head and live_handoff.load(store, branch) == handed)
    now = 1_000_000.0
    lease = live_handoff.Lease("L-1", "hermes:main-rehearsal", now + 600)

    def denied(channel=None, **kw):
        """The gate with a stand-in channel installed for this call only (`_channel` is `NO_CHANNEL` otherwise)."""
        kw.setdefault("step", "game")
        kw.setdefault("session", handed.holder)
        kw.setdefault("lease", lease)
        live_handoff._channel = channel or Channel()
        try:
            live_handoff.authorize(handed, repo=repo, now=now, **kw)
            return None
        except live_handoff.Denied as error:
            return str(error)
        finally:
            live_handoff._channel = live_handoff.NO_CHANNEL

    check("no channel: nothing is permitted", denied(channel=live_handoff.NO_CHANNEL) is not None)
    check("a background session is denied the game", denied(session="worker") is not None)
    check("an expired lease is denied", "expired" in (denied(lease=live_handoff.Lease("L-1", handed.holder, now - 1)) or ""))
    check("the main session with a channel and a live lease is permitted", denied() is None)
    ev_stale = live_handoff.Evidence(sha=git(repo, "rev-parse", "master"), passed=True, cleanup_complete=True)
    raised = raises(batch_delivery.EvidenceMissing, lambda: deliver(n3, branch, ctree, evidence=ev_stale))
    check("a live check of another head is not used", raised is not None)
    # the head moves (a fix on the batch branch in a delivery path): the handoff and the evidence are void
    ev = live_handoff.record_result(handed, repo, sha=head, passed=True, cleanup_complete=True)
    (ctree / "server" / "app.py").write_text("app = 3\n")
    git(ctree, "add", "server/app.py")
    git(ctree, *ID, "commit", "-q", "-m", f"fix: app\n\nTask: {port.look(n3).reference}")
    check("a moved head voids the handoff", "head" in (denied() or ""))
    check("...and the live check of the old head", raises(batch_delivery.EvidenceMissing,
                                                          lambda: deliver(n3, branch, ctree, evidence=ev)) is not None)
    handed = live_handoff.prepare(repo, branch=branch, holder="hermes:main-rehearsal", steps=steps, store=store)
    head = git(repo, "rev-parse", branch)
    ev = live_handoff.record_result(handed, repo, sha=head, passed=True, cleanup_complete=True)
    result = deliver(n3, branch, ctree, evidence=ev)
    merge = merges("master")[0]
    check("the batch is merged into the local master (one --no-ff merge of the tested head)",
          result.phase == "MERGED" and git(repo, "rev-parse", f"{merge}^2") == head and
          git(repo, "rev-parse", "master") == merge, merge[:9])
    check("every member is verified-live, closed, executor cleared",
          all(status(n) == ("verified-live",) and not flow.task(n).open and port.look(n).holder is None
              for n in (n1, n2, n3)), str([status(n) for n in (n1, n2, n3)]))
    check("the batch line is off the queue card", "Партия: —" in flow.task(holder).body and
          flow.batch_of(flow.task(holder)) is None)

    # ---------------------------------------------------------------- batch 2: plain, a status stops midway
    branch = "batch/p-1"
    (p1, p2, p3), holder2 = make_batch("P", ["—"] * 3, branch)
    claim(p1)
    integrate(p1, commit_task(p1, branch, "p1", "x.py", "x = 2\n", "P"), branch)
    claim(p2)
    integrate(p2, commit_task(p2, branch, "p2", "z.py", "z = 2\n", "P"), branch)
    claim(p3)
    ptree = checker(p3, branch, "c2")
    real = port

    class Flaky:
        failed = False

        def __getattr__(self, name):
            return getattr(real, name)

        def settle(self, number, status_, executor):
            if number == p2 and not Flaky.failed:
                Flaky.failed = True
                raise handoff.SettlePending("the write failed (rehearsed)")
            return real.settle(number, status_, executor)

    port = Flaky()
    before = len(merges("master"))
    try:
        deliver(p3, branch, ptree)
        check("a status that fails after the merge stops the call", False)
    except batch_delivery.StatusPending as error:
        check("a status that fails after the merge stops the call", True, str(error)[:70])
    mid = merges("master")
    check("one merge, p1 merged, p2 not, the batch line stays", len(mid) == before + 1 and status(p1) == ("merged",)
          and status(p2) == ("in-batch",) and flow.batch_of(flow.task(holder2)) == branch)
    runs = []
    result = deliver(p3, branch, ptree, run_tests=lambda path: runs.append(path) or True)
    check("the repeat finishes without a second merge or a second test run",
          result.phase == "MERGED" and merges("master") == mid and not runs)
    check("every member is merged, the batch line is off", all(status(n) == ("merged",) for n in (p1, p2, p3))
          and flow.batch_of(flow.task(holder2)) is None)
    port = real

    # ---------------------------------------------------------------- batch 3: after (the owner's word, then the live check)
    branch = "batch/a-1"
    (a1, a2, a3), holder3 = make_batch("A", ["проверяется сценарием в A.3"] * 3, branch)
    claim(a1)
    integrate(a1, commit_task(a1, branch, "a1", "x.py", "x = 3\n", "A"), branch)
    claim(a2)
    integrate(a2, commit_task(a2, branch, "a2", "y.py", "y = 3\n", "A"), branch)
    claim(a3)
    atree = checker(a3, branch, "c3")
    master = git(repo, "rev-parse", "master")
    result = deliver(a3, branch, atree)
    check("no owner word: the merge waits, the checker is awaiting-merge",
          result.phase == "PAUSED" and git(repo, "rev-parse", "master") == master and status(a3) == ("awaiting-merge",),
          str(status(a3)))
    asked = [c["body"] for c in flow.claims.journal(a3) if c["body"].startswith("Жду слова владельца")]
    check("the owner was asked once on the check card, for this head",
          len(asked) == 1 and asked[0].endswith(git(repo, "rev-parse", branch)), str(asked)[-30:])
    check("...and a second pass without the owner's word stays paused", deliver(a3, branch, atree).phase == "PAUSED")
    flow.issues.comment(a3, "Слово владельца: влей партию A")        # the owner's word, as the owner writes it
    head_a = git(repo, "rev-parse", branch)
    check("a word of a login that is no configured owner does not count",
          ForgejoBatch(flow, owners=("nobody",)).owner_word(a3, head_a) is None
          and ForgejoBatch(flow, owners=("sandbox",)).owner_word(a3, head_a) is not None)
    result = deliver(a3, branch, atree)
    merged = merges("master")[0]
    check("with the word it merges and awaits the live check",
          result.phase == "LIVE_PENDING" and all(status(n) == ("awaiting-live-check",) for n in (a1, a2, a3)),
          str([status(n) for n in (a1, a2, a3)]))
    ev = live_handoff.Evidence(sha=merged, passed=True, cleanup_complete=True)
    check("a failed or unfinished live check does not verify",
          raises(batch_delivery.EvidenceMissing, lambda: batch_delivery.finish_live(
              repo, port, a3, branch=branch, executor="x", evidence=live_handoff.Evidence(merged, True, False)))
          is not None and status(a3) == ("awaiting-live-check",))
    batch_delivery.finish_live(repo, port, a3, branch=branch, executor="harness:reh-a", evidence=ev)
    check("the live check of the merged head verifies every member",
          all(status(n) == ("verified-live",) and not flow.task(n).open for n in (a1, a2, a3)))

    # ---------------------------------------------------------------- the remote
    remote_after = git(origin, "for-each-ref", "--format=%(refname) %(objectname)")
    check("the remote's refs are unchanged", remote_after == remote_before, remote_after.replace("\n", "; "))
    check("the main tree is clean and on master", git(repo, "status", "--porcelain") == ""
          and git(repo, "branch", "--show-current") == "master")
    print("master log:\n" + git(repo, "log", "--oneline", "--graph", "-12", "master"))
    failed = [name for name, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks held" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
