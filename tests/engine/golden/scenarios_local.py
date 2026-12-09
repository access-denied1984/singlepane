"""The scenarios of the workflow `task local`: each a list of moves against the fakes of `world.py`, played on the old engine to make `journals/task local/`."""
from tests.engine.golden.scenarios import Move, Scenario
from tests.engine.golden.scenarios_task import (
    ASKED, DELIVER, END, REVIEWER, SAID_NO, SPLIT, TAKE, WORKER, YES, answer, checks_are, conflict, in_an_epic, script, step,
    taken_out_of_the_epic, world)

LOCAL = "task local"
LEFT = "left.txt"
IN_AN_EPIC = 'path = "/x"\nepic_branch = true\n'
CHECK = step(2)             # the command starts, then its result

ROUND_L = (WORKER, REVIEWER)
TO_YES = (TAKE, *ROUND_L, CHECK, ASKED)         # the owner's yes on the merge is asked
MERGE = step(1)


def busy(w): w.busy = True
def free(w): w.busy = False
def target_moves(w): w.behind = 1


def uncommitted(w):
    (w.tmp / "sp-7" / LEFT).write_text("work the worker did not commit\n")


SCENARIOS = (
    Scenario("usual", LOCAL, (*TO_YES, YES, DELIVER, END)),
    Scenario("checks-changed", LOCAL, (
        TAKE, *ROUND_L, world(uncommitted), step(), *ROUND_L, checks_are("failed"), CHECK, checks_are("passed"), *ROUND_L, CHECK, ASKED, YES, DELIVER)),
    Scenario("merge-behind", LOCAL, (*TO_YES, YES, world(target_moves), step(), step(), *ROUND_L, CHECK, ASKED, YES, DELIVER)),
    Scenario("merge-changed", LOCAL, (
        Move("settings", IN_AN_EPIC), world(in_an_epic), *TO_YES, YES, world(taken_out_of_the_epic), step(), step(3))),
    Scenario("checkout-busy-then-free", LOCAL, (*TO_YES, YES, world(busy), step(2), world(free), DELIVER, END)),
    Scenario("owner-no", LOCAL, (      # the owner says no to a split, then to the merge, then stops it
        script("worker", SPLIT, SPLIT), TAKE, *SAID_NO, *SAID_NO, step(), answer("one more round"), *ROUND_L, CHECK, ASKED, answer("no"),
        *ROUND_L, CHECK, ASKED, answer("stop"), step(2))),
    Scenario("reviewer-limit-more", LOCAL, (
        script("reviewer", "no_go", "no_go", "no_go"), TAKE, *ROUND_L, *ROUND_L, *ROUND_L, step(), answer("one more round"), *ROUND_L, CHECK, ASKED, YES, DELIVER)),
    Scenario("base-conflict", LOCAL, (TAKE, *ROUND_L, world(conflict), step(), WORKER, step(2), REVIEWER, CHECK, ASKED)),
)


# The scheme engine's road in `merge-behind`: the target that moved makes the `redo` interrupt merge the base (an excursion), and the edge `merge locally: behind`
# merges it once more before the worker; the old engine's record has the one merge. One more step is played.
ON_THE_SCHEME = {"merge-behind": Scenario("merge-behind", LOCAL, (*TO_YES, YES, world(target_moves), step(3), *ROUND_L, CHECK, ASKED, YES, DELIVER))}


def on_the_scheme(scenario):
    """The moves the scheme engine plays for the scenario: the record's, but where the road differs (`ON_THE_SCHEME`)."""
    return ON_THE_SCHEME.get(scenario.name, scenario)
