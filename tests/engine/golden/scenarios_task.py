"""The scenarios of the workflow `task`: each a list of moves against the fakes of `world.py`, played on the old engine to make `journals/task/`."""
from singlepane.engine.ports import Comment, Thread
from tests.engine.golden.scenarios import Move, Scenario
from tests.engine.golden.world import BLOCKER, NUMBER


def step(count=1):
    return Move("step", count)


def world(function):
    return Move("world", function)


def answer(option, text=None):
    return Move("answer", (option, text))


TAKE = step(3)             # take task, branch, merge base
WORKER = step(2)           # the worker starts, then its result
PUSH = step(1)
REVIEWER = step(2)         # the reviewer starts, then its verdict
CHECKS = step(2)           # checks, open PR
ASKED = step(1)            # the owner's yes on the merge is asked
YES = answer("yes")
DELIVER = step(3)          # merge, task status, close task
END = step(2)              # the end of the task, its cleanup
ROUND = (WORKER, PUSH, REVIEWER)
TO_MERGE = (TAKE, *ROUND, CHECKS, ASKED)
SETTLED = (YES, DELIVER, END)
SPLIT = ("split", {"tasks": ["a", "b"]})
SAID_NO = (step(2), step(), answer("no"))      # the worker proposes a split, the owner is asked and says no
PUSH_MOVED = (WORKER, world(lambda w: moved_on(w)), PUSH)


def script(role, *verdicts):
    return world(lambda w: w.verdicts(role, *verdicts))


def limit(option):
    """The reviewer says no three times: the owner is asked, and answers `option`."""
    return (script("reviewer", "no_go", "no_go", "no_go"), TAKE, *ROUND, *ROUND, *ROUND, step(), answer(option))


def checks_are(result):
    return world(lambda w: setattr(w, "checks_result", result))


def fail_to_resolve(count):
    return script("worker", *[("failed", {"reason": "no"})] * count)


def conflict(w):
    w.ahead, w.merge_conflict = 1, True


def not_merged_yet(w):
    w.contained = False


def merged_in(w):
    w.contained = True


def moved_on(w):
    w.remote[w.branch] = "someone-else"


def forgotten(w):
    w.remote.pop(w.branch, None)


def edited_by_hand(w):
    w.local = "c9"


def blocker_has_an_open_pr(w):
    w.blockers, w.blocker_pr = [BLOCKER], "open"


def blocker_merged(w):
    w.blockers, w.blocker_pr, w.ahead = [], "merged", 1


def thread_needing_work(w):
    w.threads = [Thread("t1", "a.py", 3, False, (Comment("c1", "someone", "please change this", "2026-01-01T00:00:00Z", False),))]


def threads_answered(w):
    w.threads = []


IN_AN_EPIC = '''[repositories.demo]
path = "/x"
epic_branch = true
'''


def in_an_epic(w):
    w.epic_members, w.parents = (NUMBER,), ["e0"]       # the epic's branch is at e0: a merge into it sits on that commit


def taken_out_of_the_epic(w):
    w.epic_reads = 1            # the facts of the next step still see the epic, the check right before the merge does not


APPROVED_PUSH = '''[workflows.task]
steps = ["take task", "branch", "merge base", "worker", "owner yes on push", "push", "reviewer", "checks", "open PR", "owner yes on merge", "merge", "task status: done", "close task"]
[workflows.task.passes]
"owner yes on push" = ["yes"]
'''

SCENARIOS = (
    Scenario("usual", "task", (TAKE, WORKER, PUSH, REVIEWER, CHECKS, ASKED, YES, DELIVER, END)),
    Scenario("review-no-go-twice", "task", (script("reviewer", "no_go", "no_go"), TAKE, *ROUND, *ROUND, *ROUND, CHECKS, ASKED, *SETTLED)),
    Scenario("reviewer-limit-more", "task", (*limit("one more round"), *ROUND, CHECKS, ASKED, YES, DELIVER)),
    Scenario("reviewer-limit-accept", "task", (*limit("accept"), CHECKS, ASKED, *SETTLED)),
    Scenario("reviewer-limit-stop", "task", (*limit("stop"), step(2))),
    Scenario("worker-limit-stop", "task", (script("worker", SPLIT, SPLIT), TAKE, *SAID_NO, *SAID_NO, step(), answer("stop"), step(2))),
    Scenario("checks-failed", "task", (TAKE, *ROUND, checks_are("failed"), step(), checks_are("passed"), *ROUND, CHECKS, ASKED, *SETTLED)),
    Scenario("push-moved", "task", (TAKE, *PUSH_MOVED, world(forgotten), WORKER, PUSH, REVIEWER, CHECKS, ASKED, *SETTLED)),
    Scenario("push-changed", "task", (
        Move("settings", APPROVED_PUSH), TAKE, WORKER, step(), answer("yes"), world(edited_by_hand), PUSH, WORKER, step(), answer("yes"), PUSH, REVIEWER)),
    Scenario("merge-behind", "task", (*TO_MERGE, YES, world(not_merged_yet), step(), world(merged_in), step(), *ROUND, step(), ASKED, *SETTLED)),
    Scenario("merge-changed-in-epic", "task", (
        Move("settings", IN_AN_EPIC), world(in_an_epic), TAKE, *ROUND, CHECKS, ASKED, YES, world(taken_out_of_the_epic), step(), step(3))),
    Scenario("base-conflict-resolved", "task", (TAKE, WORKER, PUSH, REVIEWER, world(conflict), step(), WORKER, step(2), PUSH, REVIEWER)),
    Scenario("conflict-limit-more", "task", (
        fail_to_resolve(5), world(conflict), TAKE, *[WORKER] * 5, step(), answer("one more round"), WORKER, step())),
    Scenario("conflict-limit-stop", "task", (
        fail_to_resolve(5), world(conflict), TAKE, *[WORKER] * 5, step(), answer("stop"), step(2))),
    Scenario("conflict-worker-limit", "task", (
        script("worker", SPLIT, SPLIT), TAKE, *SAID_NO, *SAID_NO, step(), answer("one more round"), world(conflict), step(), WORKER, step(2), PUSH, step())),
    Scenario("retarget-after-blocker-merged", "task", (
        world(blocker_has_an_open_pr), TAKE, *ROUND, CHECKS, ASKED, world(blocker_merged), step(3), PUSH, REVIEWER)),
    Scenario("redo-base-moved", "task", (TAKE, *ROUND, world(lambda w: setattr(w, "ahead", 1)), step(), PUSH, REVIEWER, CHECKS, ASKED)),
    Scenario("split-yes", "task", (script("worker", SPLIT), TAKE, step(), step(), step(), answer("yes"), step(), step(), step())),
    Scenario("split-no", "task", (script("worker", SPLIT), TAKE, step(2), step(), answer("no"), *ROUND, CHECKS)),
    Scenario("blocked-then-free", "task", (
        world(lambda w: setattr(w, "blockers", [BLOCKER])), step(2), world(lambda w: setattr(w, "blockers", [])), TAKE, *ROUND, CHECKS)),
    Scenario("closed-by-hand", "task", (
        step(), step(), step(), step(), step(), PUSH, world(lambda w: setattr(w, "closed", True)), step(), step())),
    Scenario("owner-no", "task", (*TO_MERGE, answer("no"), *ROUND, CHECKS, ASKED, *SETTLED)),
    Scenario("owner-stop", "task", (*TO_MERGE, answer("stop"), step(2))),
    Scenario("owner-retry", "task", (fail_to_resolve(1), TAKE, step(2), step(), answer("retry"), *ROUND, CHECKS)),
    Scenario("crash-after-role-start", "task", (TAKE, Move("crash", "after_agent_start"), step(), PUSH, REVIEWER, CHECKS, ASKED, YES)),
    Scenario("crash-merge-started", "task", (*TO_MERGE, YES, Move("crash", "merge"), step(3), END)),
    Scenario("epic-member-skips-statuses", "task", (
        Move("settings", IN_AN_EPIC), world(in_an_epic), TAKE, *ROUND, CHECKS, ASKED, YES, step(2), END)),
    Scenario("threads-hold-merge", "task", (
        world(thread_needing_work), TAKE, *ROUND, CHECKS, step(), YES, step(), world(threads_answered), step(), DELIVER)),
)
