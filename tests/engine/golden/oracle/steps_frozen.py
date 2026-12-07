"""`STEPS` of `singlepane/engine/run.py` (lines 1077-1105 at the frozen commit) as data: step name -> `StepSpec`, no functions."""
from tests.engine.golden.oracle.vocabulary_frozen import CHECKOUT_BUSY, ENGINE_OWN, StepSpec

REVIEW_CHECKOUT = "review checkout"
CLOSE = "close task"

STEPS = {
    "take task": StepSpec("tracker"),
    "branch": StepSpec("git"),
    REVIEW_CHECKOUT: StepSpec("git"),
    "owner yes on review": StepSpec("ask", consumes="draft"),
    "post review": StepSpec("codehost", approved_by="owner yes on review", consumes="draft", needs_host=("post_review",)),
    "merge base": StepSpec("git", redo_while="base_ahead", until_delivered=True),
    "push": StepSpec("git", approved_by="owner yes on push"),
    "owner yes on push": StepSpec("ask"),
    "inbox entry": StepSpec("ask"),
    "pr branch": StepSpec("git"),
    "reply in threads": StepSpec("codehost", approved_by="owner yes on reply", consumes="replies", needs_host=("reply",)),
    "resolve threads": StepSpec("codehost", approved_by="owner yes on resolve", consumes="replies", needs_host=("resolve",)),
    "owner yes on reply": StepSpec("ask"),
    "owner yes on resolve": StepSpec("ask"),
    "checks": StepSpec("codehost", wait_while="checks_pending", needs_host=("checks",)),
    "open PR": StepSpec("codehost", skip_if="pr", needs_host=("open_pr",)),
    "merge": StepSpec("codehost", delivers=True, final=True, needs_host=("merge",)),
    "merge locally": StepSpec("git", delivers=True, final=True, wait_while=CHECKOUT_BUSY),
    "push target": StepSpec("git", approved_by="owner yes on push target"),
    "owner yes on push target": StepSpec("ask", approves="target"),
    "owner yes on merge": StepSpec("ask", auto_yes="merge_without_owner"),
    "task status: done": StepSpec("tracker", skip_if="in_epic_branch"),
    CLOSE: StepSpec("tracker", skip_if="in_epic_branch"),
    "epic branch": StepSpec("git", skip_if="epic_branch_ready"),
    "tasks status: done": StepSpec("tracker"),
    "close tasks": StepSpec("tracker"),
    **ENGINE_OWN,
}
