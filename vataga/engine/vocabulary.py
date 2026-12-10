"""The engine's own words: what the engine, the inbox and the settings share and no workflow lists.

- `OWNER_ACTIONS`: what the owner may do to any asked node (the settings' `inbox.actions` choose among them);
- `REPIN`, `HELD`, `MERGE_METHODS`, `MERGE_VIA`: the owner's repin, the sources of a question that stops a task, the ways a code host merges.
Nobody spells these names itself.
"""

TOUCHED = "touched"      # the live fact (a call with a glob) that reads the paths the head changes: `Facts.changed_paths` is filled only for a flow that reads it

OWNER_ACTIONS = ("retry", "stop")
RETRY, STOP = OWNER_ACTIONS
RESTART = "restart"      # the owner starts a task that ended by their stop again, from the first node: an entry `{"restart": true}`, no answer
REPIN = "repin"      # the owner moves a task to the settings' scheme: an action of its own, no answer and no retry (it is not in OWNER_ACTIONS)
OWNER = "owner"      # `questions.answered_by`: no role answers before the owner
HELD = ("daemon", "guard")      # the sources of a question that stops a task's steps until the owner answers

MERGE_METHODS = ("merge", "squash", "rebase")      # how the code host may merge a PR (the setting `merge_method`)
MERGE_VIA = ("host", "push")      # how a code host merge is made (the setting `merge_via`)
