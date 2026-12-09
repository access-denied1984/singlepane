"""The scenarios of the workflows `epic local` and `epic`: each a list of moves against the fakes of `world_epic.py`, played on the old engine to make
`journals/epic local/` and `journals/epic/`. The list is written once; the code host adds the push of the branch (before the checks) and its moving."""
from tests.engine.golden.scenarios import Scenario
from tests.engine.golden.scenarios_task import ASKED, YES, answer, checks_are, conflict, step, world
from tests.engine.golden.world_epic import MEMBERS

LEFT = "left.txt"
START = step(2)             # the epic branch, merge base
MERGE = step(1)
DELIVERED = step(4)         # the members' statuses, closing them, the epic's status, closing it
END = step(2)


def members_in(w): [w.deliver(n) for n in MEMBERS]
def one_member_in(w): w.deliver(MEMBERS[0])
def target_moves(w): w.behind, w.contained = 1, False       # a local merge sees the plan behind, a merge by the host the target's head not in the branch
def head_moves_under_the_merge(w): w.late = 2
def left_behind(w): (w.tmp / "epic" / LEFT).write_text("work nobody committed\n")
def cleaned(w): (w.tmp / "epic" / LEFT).unlink()
def resolved(w): w.conflict = w.merge_conflict = False
def status_fails(w): w.fail_status = {MEMBERS[0]}
def close_fails(w): w.fail_close = {MEMBERS[1]}
def writes_work(w): w.fail_status, w.fail_close = set(), set()
def pushed_by_someone(w): w.moved = True
def push_is_free(w): w.moved = False


def scenarios(workflow):
    host = workflow == "epic"
    check = step(4 if host else 2)      # (the push,) the command starts, then its result, (the PR is opened)
    again = step(3 if host else 2)      # the checks of a new head: (the push,) the command starts, then its result; the PR is open already
    to_yes = (START, world(members_in), check, ASKED)       # the owner's yes on the merge is asked
    found = [
        Scenario("usual", workflow, (*to_yes, YES, MERGE, DELIVERED, END)),
        Scenario("members-not-ready-then-ready", workflow, (
            START, *((world(one_member_in), step(3)) if host else (step(2), world(one_member_in), step())),
            world(members_in), check, ASKED, YES, MERGE, DELIVERED)),
        Scenario("merge-behind", workflow, (*to_yes, YES, world(target_moves), step(), step(), again, ASKED, YES, MERGE, DELIVERED)),
        Scenario("merge-changed", workflow, (
            *to_yes, YES, world(head_moves_under_the_merge), step(), *((step(), again) if host else (step(2), check)), ASKED)),
        Scenario("checks-changed", workflow, (
            START, world(members_in), step(), world(left_behind), step(), world(cleaned), step(), check, ASKED, YES, MERGE, DELIVERED)),
        Scenario("base-conflict-retry", workflow, (
            step(1), world(conflict), step(), step(), world(resolved), answer("retry"), step(), world(members_in), check, ASKED)),
        Scenario("base-conflict-stop", workflow, (step(1), world(conflict), step(), step(), answer("stop"), step(2))),
        Scenario("tasks-status-partial-then-ok", workflow, (
            *to_yes, YES, world(status_fails), MERGE, step(2), world(writes_work), step(), DELIVERED)),
        Scenario("close-tasks-limit-more", workflow, (
            *to_yes, YES, world(close_fails), MERGE, step(5), answer("one more round"), world(writes_work), DELIVERED)),
        Scenario("owner-no", workflow, (*to_yes, answer("no"), step(2))),
        Scenario("owner-stop", workflow, (*to_yes, answer("stop"), step(2))),
    ]
    if host:
        found.append(Scenario("push-moved", workflow, (
            START, world(members_in), world(pushed_by_someone), step(), step(), world(push_is_free), check, ASKED, YES, MERGE, DELIVERED)))
    return tuple(found)


SCENARIOS = (*scenarios("epic local"), *scenarios("epic"))


# The scheme engine's road in `merge-behind` of `epic local`: the target that moved makes the `redo` interrupt merge the base, and the edge `merge locally: behind`
# merges it once more; the old engine's record has the one merge. One more step is played.
ON_THE_SCHEME = {("epic local", "merge-behind"): Scenario("merge-behind", "epic local", (
    START, world(members_in), step(2), ASKED, YES, world(target_moves), step(), step(), step(), step(2), ASKED, YES, MERGE, DELIVERED))}


def on_the_scheme(scenario):
    """The moves the scheme engine plays for the scenario: the record's, but where the road differs (`ON_THE_SCHEME`)."""
    return ON_THE_SCHEME.get((scenario.workflow, scenario.name), scenario)
