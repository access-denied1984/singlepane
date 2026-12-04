"""The merge condition of a PR, read from `[merge]` of the project's workflow (settings/workflow.py).

A role result is `{attempt, role, verdict, effect, head, from_head?, at}`: what one attempt of a role said about one
head of the PR (`effect` is `positive`, `negative` or `neutral`, from the role's `verdicts` in settings/roles.py). The results of a run are
rebuilt from the board's completions (`results_of`) and the orchestrator's decisions, and stored on the run.

    requires    an OR of AND-groups of `role:verdict`; a pair holds when the role's latest result on the head has
                that verdict (a later negative result cancels an earlier positive one)
    after_push  what a new head does to an approval: `reset`, or `keep_if_clean_base_merge`: the head is a merge of the
                PR's base that singlepane made and recorded (`base_merges`), whose first parent carries the approval;
                then a pair with no result on the head is read on that first parent (not a pair of a role that holds a
                stand: its result belongs to the head it checked, `fresh`)
    after_merge the roles that run on the merged target once the PR is merged (their results are not part of `requires`)
    on_reset    who is asked when an approved PR got a new head the condition does not cover: `owner`, `<role>:delta`
                (that role on the changes since the approved head) or `<role>:full`

`mode` and `approver` fall back to the project's old keys (`approvals.merge` of the controls, `merge_approval`)
while the workflow does not set them.
"""
import re
import subprocess
from types import SimpleNamespace

from ..settings import roles as role_data

KEEP = "keep_if_clean_base_merge"
RESETS = ("owner", "delta", "full")
APPROVER_OF_OLD_KEY = {"github": "github", "run_review": "run"}
PRESET = "preset "


def explicit(workflow, path):
    """Whether the document sets `path` itself (the machine's or the project's layer), not the shipped preset."""
    return not workflow.layer(path).startswith(PRESET)


def requires_of(project):
    """`merge.requires` of the document. The shipped preset's value is written for the shipped roles: a pair that names a
    role the project's roles lack (or have disabled) is dropped from it, so a project with fewer roles keeps merging on the
    roles it has. A value a machine or project layer sets is taken as written."""
    workflow = project.workflow
    if explicit(workflow, "merge.requires"):
        return workflow.merge.requires
    graph = getattr(project, "roles", None) or role_data.shipped()[role_data.DEFAULT_PRESET]
    known = {name for name, role in graph.roles.items() if role.enabled}
    groups = [tuple(pair for pair in group if pair.partition(":")[0] in known) for group in workflow.merge.requires]
    return tuple(dict.fromkeys(group for group in groups if group))


def fresh_roles(project):
    """The roles whose result belongs to the one head it checked (`stand = true`): a merge of the base that keeps the
    approval of the other roles carries nothing of theirs to the new head, it needs its own check."""
    graph = getattr(project, "roles", None) or role_data.shipped()[role_data.DEFAULT_PRESET]
    return frozenset(name for name, role in graph.roles.items() if role.enabled and role.stand)


def effective(project, approvals_merge="ask"):
    """The merge settings in force: the document's, and for `mode` and `approver` the project's old keys
    (`approvals_merge` is the controls' `approvals.merge` of the project) where the document does not set them.
    `mode_set` says the document decided the mode, so the owner's controls do not."""
    merge = project.workflow.merge
    mode_set = explicit(project.workflow, "merge.mode")
    approver_set = explicit(project.workflow, "merge.approver")
    return SimpleNamespace(
        mode=merge.mode if mode_set else approvals_merge,
        approver=merge.approver if approver_set
        else APPROVER_OF_OLD_KEY[getattr(project, "merge_approval", "github")],
        mode_set=mode_set, requires=requires_of(project), after_push=merge.after_push, on_reset=merge.on_reset,
        after_merge=merge.after_merge, fresh=fresh_roles(project))


def approver_of(project):
    """`effective(project).approver`, also for a project object that carries no workflow document."""
    if getattr(project, "workflow", None) is None:
        return APPROVER_OF_OLD_KEY[getattr(project, "merge_approval", "github")]
    return effective(project).approver


def parse_reset(text):
    """`("owner", None)` or `(<role>, "delta" | "full")` of an `on_reset` value."""
    if text == "owner":
        return "owner", None
    found = re.fullmatch(r"([a-z][a-z0-9_-]*):(delta|full)", text or "")
    if not found:
        raise ValueError(f"owner, <role>:delta or <role>:full, not {text!r}")
    return found.group(1), found.group(2)


def effect_of(role, verdict, graph=None):
    """The effect the role's table gives the verdict; `graph` is the project's roles, else the shipped `default`. A role
    or verdict the table lacks is neutral."""
    found = (graph or role_data.shipped()[role_data.DEFAULT_PRESET]).roles.get(role)
    return found.effect(verdict) if found else "neutral"


def bridged(role, effect, graph=None):
    """The verdict of the role's table that a result with no verdict of its own stands for (a `positive` approval, a
    `negative` refusal): the role's first verdict with that effect. A refusal of a role with no negative verdict is
    still one: it is named `refused`, so that it cancels the earlier approvals. None for an approval the role cannot give."""
    found = (graph or role_data.shipped()[role_data.DEFAULT_PRESET]).roles.get(role)
    verdict = found.first(effect) if found else None
    return verdict or ("refused" if effect == "negative" else None)


def result(role, verdict, head, at, attempt=None, from_head=None, graph=None, effect=None):
    out = {"attempt": attempt, "role": role, "verdict": verdict,
           "effect": effect or effect_of(role, verdict, graph), "head": head, "at": at}
    if from_head:
        out["from_head"] = from_head
    return out


def results_of(role, runs, attempts=(), resets=None, graph=None):
    """`[result]` of the board runs, in the order the board gives them: `runs` is `[(board_task, run)]`. A run's role
    is `run["role"]`, else the role of the reset that made its task, else `role` (the reviewer's). A completion names its
    verdict and head (`metadata.verdict`, `metadata.head`); one with only `approved_commit` is the role's first
    positive verdict on that head; a refusal without a verdict is its first negative verdict (`refused` when it has none) of no
    head in particular, which cancels the earlier approvals of the role.
    `resets` is `{board task: {role, from, to}}` of the tasks a reset made: their results count for the head they name
    (the head the reset was made for when the PR moved on meanwhile), and a result naming no head is for `to`."""
    found = []
    for task, run in runs:
        meta = run.get("metadata") or {}
        at = run.get("at")
        reset = (resets or {}).get(task)
        who = run.get("role") or (reset or {}).get("role") or role
        attempt = next((a["attempt"] for a in attempts if a.get("board_run") == run.get("id") and run.get("id")), None)
        from_head = (reset or {}).get("from")

        def add(verdict, head, effect=None):
            if verdict is None:
                return
            for_head = head or (reset or {}).get("to")
            came_from = from_head if reset and for_head == reset.get("to") else None
            found.append({**result(who, verdict, for_head if reset else head, at, attempt, came_from, graph, effect),
                          **({"reset": True} if reset else {}), **({"sync": True} if run.get("sync") else {})})
        if run.get("outcome") == "completed" and isinstance(meta.get("verdict"), str):
            add(meta["verdict"], meta.get("head"))
        elif run.get("outcome") == "completed" and meta.get("approved_commit"):
            add(bridged(who, "positive", graph), meta["approved_commit"])
        elif run.get("outcome") in ("completed", "changes_requested"):
            add(bridged(who, "negative", graph), None, "negative")
    return found


def latest(results, role, head):
    """The role's latest result on `head`; a negative result of no head counts for every head."""
    out = None
    for found in results:
        if found["role"] == role and (found["head"] == head or (found["head"] is None and found["effect"] == "negative")):
            out = found
    return out


def keepable(record, base):
    """A recorded merge that leaves the approval alone: singlepane merged the PR's own base as it fetched it, and
    nothing in it was a conflict or regenerated."""
    parents = record.get("parents") or []
    return (len(parents) == 2 and record.get("conflicts") is False and record.get("regenerated") is False
            and record.get("base") == base and record.get("base_head") == parents[1])


def holds(flow, results, merges, head, base):
    """Whether the condition holds for `head`: one group of `requires` with every pair true."""
    def pair(text, at, seen):
        role, _, verdict = text.partition(":")
        found = latest(results, role, at)
        if found is not None:
            return found["verdict"] == verdict
        record = next((m for m in merges if m.get("commit") == at), None)
        if role not in getattr(flow, "fresh", ()) and flow.after_push == KEEP and record and keepable(record, base) and at not in seen:
            return pair(text, record["parents"][0], (*seen, at))
        return False
    return any(all(pair(text, head, ()) for text in group) for group in flow.requires)


def unmet(flow, results, merges, head, base):
    """For each group of `requires`, the pairs (`role:verdict`) that do not hold for `head`; an empty list is a group
    that holds."""
    out = []
    for group in flow.requires:
        out.append([text for text in group if not holds(SimpleNamespace(requires=((text,),), after_push=flow.after_push,
                                                                        fresh=getattr(flow, "fresh", ())),
                                                       results, merges, head, base)])
    return out


def approved_before(flow, results, merges, head, base):
    """The newest head other than `head` the condition held for, or None: what a new head took the approval from."""
    seen = []
    for found in [*results, *merges]:
        candidate = found.get("head") or found.get("commit")
        if candidate and candidate != head and candidate not in seen:
            seen.append(candidate)
    for candidate in reversed(seen):
        if holds(flow, results, merges, candidate, base):
            return candidate
    return None


def merge_record(tree, base, base_head, conflicts, regenerated, at):
    """`{commit, parents, conflicts, regenerated, ...}` of the merge at HEAD of `tree`, or None when HEAD is no merge of
    two parents. `base` is the branch merged in and `base_head` the commit singlepane fetched for it."""
    line = subprocess.run(["git", "-C", str(tree), "rev-list", "--parents", "-n", "1", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.split()
    if len(line) != 3:
        return None
    return {"commit": line[0], "parents": line[1:], "conflicts": conflicts, "regenerated": regenerated,
            "base": base, "base_head": base_head, "at": at}


def hand_made(tree):
    """Whether the merge at HEAD of `tree` is not what git makes of its parents by itself (a conflict, or anything
    edited by hand; a head that is no merge counts as one). Whether a command regenerated the conflict is not read
    from the tree: only the code that ran `regenerate.resolve` knows it, and it says so in the record."""
    parents = subprocess.run(["git", "-C", str(tree), "rev-list", "--parents", "-n", "1", "HEAD"], capture_output=True,
                             text=True, check=True).stdout.split()[1:]
    if len(parents) != 2:
        return True
    made = subprocess.run(["git", "-C", str(tree), "merge-tree", "--write-tree", "--name-only", *parents],
                          capture_output=True, text=True)
    own = subprocess.run(["git", "-C", str(tree), "rev-parse", "HEAD^{tree}"], capture_output=True, text=True,
                         check=True).stdout.strip()
    return not (made.returncode == 0 and made.stdout.split("\n")[0] == own)
