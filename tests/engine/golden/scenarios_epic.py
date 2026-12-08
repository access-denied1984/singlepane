"""The scenarios of the workflow `epic local`: each a list of moves against the fakes of `world_epic.py`, played on the old engine to make `journals/epic local/`."""
from tests.engine.golden.scenarios import Scenario
from tests.engine.golden.scenarios_task import ASKED, YES, answer, checks_are, conflict, step, world
from tests.engine.golden.world_epic import MEMBERS

EPIC_LOCAL = "epic local"
LEFT = "left.txt"
START = step(2)             # the epic branch, merge base
CHECK = step(2)             # the command starts, then its result
MERGE = step(1)
DELIVERED = step(4)         # the members' statuses, closing them, the epic's status, closing it
END = step(2)


def members_in(w): [w.deliver(n) for n in MEMBERS]
def one_member_in(w): w.deliver(MEMBERS[0])
def target_moves(w): w.behind = 1
def head_moves_under_the_merge(w): w.late = 1
def left_behind(w): (w.tmp / "epic" / LEFT).write_text("work nobody committed\n")
def cleaned(w): (w.tmp / "epic" / LEFT).unlink()
def resolved(w): w.conflict = w.merge_conflict = False
def status_fails(w): w.fail_status = {MEMBERS[0]}
def close_fails(w): w.fail_close = {MEMBERS[1]}
def writes_work(w): w.fail_status, w.fail_close = set(), set()


TO_YES = (START, world(members_in), CHECK, ASKED)       # the owner's yes on the merge is asked
SCENARIOS = (
    Scenario("usual", EPIC_LOCAL, (*TO_YES, YES, MERGE, DELIVERED, END)),
    Scenario("members-not-ready-then-ready", EPIC_LOCAL, (
        START, step(2), world(one_member_in), step(), world(members_in), CHECK, ASKED, YES, MERGE, DELIVERED)),
    Scenario("merge-behind", EPIC_LOCAL, (*TO_YES, YES, world(target_moves), step(), step(), CHECK, ASKED, YES, MERGE, DELIVERED)),
    Scenario("merge-changed", EPIC_LOCAL, (*TO_YES, YES, world(head_moves_under_the_merge), step(), step(2), CHECK, ASKED)),
    Scenario("checks-changed", EPIC_LOCAL, (
        START, world(members_in), step(), world(left_behind), step(), world(cleaned), step(), CHECK, ASKED, YES, MERGE, DELIVERED)),
    Scenario("base-conflict-retry", EPIC_LOCAL, (
        step(1), world(conflict), step(), step(), world(resolved), answer("retry"), step(), world(members_in), CHECK, ASKED)),
    Scenario("base-conflict-stop", EPIC_LOCAL, (step(1), world(conflict), step(), step(), answer("stop"), step(2))),
    Scenario("tasks-status-partial-then-ok", EPIC_LOCAL, (
        *TO_YES, YES, world(status_fails), MERGE, step(2), world(writes_work), step(), DELIVERED)),
    Scenario("close-tasks-limit-more", EPIC_LOCAL, (
        *TO_YES, YES, world(close_fails), MERGE, step(5), answer("one more round"), world(writes_work), DELIVERED)),
    Scenario("owner-no", EPIC_LOCAL, (*TO_YES, answer("no"), step(2))),
    Scenario("owner-stop", EPIC_LOCAL, (*TO_YES, answer("stop"), step(2))),
)
