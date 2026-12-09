"""The scenarios of `pr review`, `pr comments` and `mention`: each a list of moves against the worlds of `world_pr.py`, played on the old engine to make
`journals/<workflow>/`. A step on a question that waits writes nothing, so a run of steps may be longer than the work it has to do."""
from tests.engine.golden.scenarios import Move, Scenario
from tests.engine.test_mentions import ID, mention
from tests.engine.test_pr_review import HEAD, NEW


def step(count=1):
    return Move("step", count)


def world(function):
    return Move("world", function)


def answer(option, text=None):
    return Move("answer", (option, text))


YES, NO = answer("yes"), answer("no")
SETTLE = step(30)               # to the next question, or to the end


# ---- pr review

TO_ASK = step(4)                # checkout, the reviewer, its draft, the owner is asked
POSTED = step(3)                # the post, the end of the round, its cleanup
BY_HAND = [{"id": "1", "commit": HEAD, "body": "", "state": "COMMENTED"}]


def head_moves(w):
    w.move(NEW)


def pr_closed(w):
    w.move(HEAD, state="closed")


def reviewed_by_hand(w):
    w.reviews.extend(BY_HAND)


def moves_at_the_post(w):
    w.arm(NEW, 1)               # the PR is read at the post, and has moved


REVIEW = (
    Scenario("usual-posted", "pr review", (TO_ASK, YES, POSTED)),
    Scenario("skip", "pr review", (world(lambda w: w.verdicts("skip")), step(4))),
    Scenario("owner-no", "pr review", (TO_ASK, NO, step(3), step(2))),
    Scenario("post-stale-then-redone", "pr review", (TO_ASK, world(moves_at_the_post), YES, step(8), YES, POSTED)),
    Scenario("post-closed", "pr review", (TO_ASK, world(pr_closed), YES, step(3))),
    Scenario("new-head-starts-round-2", "pr review", (TO_ASK, YES, step(1), world(head_moves), step(3), TO_ASK, YES, POSTED)),
    Scenario("reviewed-by-hand-starts-none", "pr review", (world(reviewed_by_hand), step(3))),
    Scenario("crash-after-post", "pr review", (TO_ASK, YES, Move("crash", "after_post"), POSTED)),
)


# ---- pr comments

def says(thread="t1"):
    return world(lambda w: w.say(thread))


def says_again(thread="t2"):
    return world(lambda w: w.say(thread))


def verdicts(role, *found):
    return world(lambda w: w.verdicts(role, *found))


def checks_are(result):
    return world(lambda w: setattr(w, "checks_result", result))


def pushed_by_someone(w):
    w.remote = "someone-else"


def edited_by_hand(w):
    w.local = "c9"


def closed(w):
    w.pr_state = "closed"


def conflict(w):
    w.merge_conflict = True


def base_moved_on(w):
    w.ahead, w.merge_conflict = 1, True         # the fixer has run three times: a conflict is one more round


CHECKS_AT_THE_HOST = '[repositories.demo.workflows."pr comments"]\nchecks_from = "codehost"\n'
ASKED_AT_PUSH = "".join(f'[repositories.demo.workflows."pr comments".nodes."{node}"]\nper = ["threads"]\n' for node in ("reviewer", "checks", "owner yes on push"))     # no node is tied to the commit
TO_PUSH = (says(), SETTLE)                      # one comment: the fixer, the reviewer, the checks, the question before the push
TO_REPLY = (*TO_PUSH, YES, SETTLE)              # the push, the question before the replies
FINISHED = (*TO_REPLY, YES, SETTLE)             # the replies, the end

COMMENTS = (
    Scenario("usual", "pr comments", FINISHED),
    Scenario("review-no-go", "pr comments", (verdicts("reviewer", "no_go"), *FINISHED)),
    Scenario("checks-failed", "pr comments", (Move("settings", CHECKS_AT_THE_HOST), checks_are("failed"), says(), step(7), checks_are("passed"), SETTLE, YES, SETTLE, YES, SETTLE)),
    Scenario("push-moved", "pr comments", (*TO_PUSH, YES, world(pushed_by_someone), step(), world(lambda w: setattr(w, "remote", "r0")), SETTLE, YES, SETTLE)),
    Scenario("push-changed", "pr comments", (Move("settings", ASKED_AT_PUSH), *TO_PUSH, YES, world(edited_by_hand), SETTLE)),
    Scenario("owner-no-on-push", "pr comments", (*TO_PUSH, NO, SETTLE, YES, SETTLE)),
    Scenario("owner-no-on-reply", "pr comments", (*TO_REPLY, NO, SETTLE)),
    Scenario("reply-stale", "pr comments", (*TO_REPLY, world(pushed_by_someone), YES, SETTLE)),
    Scenario("reply-closed", "pr comments", (*TO_REPLY, world(closed), YES, SETTLE)),
    Scenario("new-comments-start-round-2", "pr comments", (*FINISHED, says_again(), SETTLE)),
    Scenario("fixer-limit", "pr comments", (verdicts("reviewer", "no_go", "no_go"), *TO_PUSH, world(base_moved_on), SETTLE, answer("one more round"), SETTLE)),
    Scenario("reviewer-limit-accept", "pr comments", (verdicts("reviewer", "no_go", "no_go", "no_go"), says(), SETTLE, answer("accept"), SETTLE)),
    Scenario("base-conflict", "pr comments", (world(conflict), *TO_PUSH)),
    Scenario("no-comments-no-round", "pr comments", (SETTLE,)),
)


# ---- mention

def mentioned(w):
    w.found[ID] = mention()


def deleted(w):
    del w.found[ID]


def edited(w):
    w.found[ID] = mention("@me please look again", "2026-01-03T00:00:00Z")


MENTION = (
    Scenario("seen", "mention", (world(mentioned), step(), answer("seen"), step(2))),
    Scenario("deleted-first", "mention", (world(mentioned), step(), world(deleted), step(2))),
    Scenario("edited-no-second-entry", "mention", (world(mentioned), step(), world(edited), step(), answer("seen"), step(2))),
    Scenario("crash-after-ask", "mention", (world(mentioned), step(), Move("crash", "read"), step(), answer("seen"), step(2))),
)

SCENARIOS = (*REVIEW, *COMMENTS, *MENTION)
