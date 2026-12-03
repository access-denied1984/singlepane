"""A card too big for one PR as a role result (settings/roles.py: the worker's `split`, the role triggered by it).

The worker completes its board task with `metadata.verdict = "split"` and the parts it sees; the attempt ends without
a PR and nothing is blocked. `step` (called by `kanban_run.deliver` for a done task) then

1. starts the architect on its own board task, with the card, the parts and the state of the branch;
2. when the architect completes it with `verdict = done`, writes the narrowed card and the new cards to the tracker
   (each new card is blocked by the narrowed card, and by the new cards it names), then starts a new worker task on the
   narrowed card in the same worktree and branch;
3. when the architect refuses (`no_go`: the card fits one PR), starts a new worker task with its reason;
4. when the result is unusable, asks the architect again; past the role's round limit, or when a card keeps coming
   back too big, the owner is told (`WAITING_OWNER`).

The record of the run keeps `split` (the current one: worker task, parts, architect task, what is written to the
tracker so far) so that a pass that died halfway resumes without writing twice, `splits`, `architect_failures` and
`architect_tasks`. No board task is blocked, unblocked or sent to triage on any path.
"""
from . import kanban_run as run
from .language import say
from ..settings import roles as role_data


class SplitError(Exception):
    pass


def worker_parts(project, s, shown):
    """The parts the worker listed when it completed the board task `shown` with `verdict = split` (the run's
    summary when it listed none), else None."""
    worker = run.run_roles(project)[0]
    runs = [r for r in shown.get("runs") or [] if r.get("profile") == s["worker"] and r.get("outcome") == "completed"]
    runs.sort(key=lambda r: int(r.get("started_at") or 0))
    if not runs:
        return None
    meta = runs[-1].get("metadata") or {}
    if "verdict" not in meta or role_data.decide(run.graph_of(project), worker.name, meta).kind != role_data.SPLIT:
        return None
    listed = meta.get("parts")
    parts = [str(part).strip() for part in listed if str(part).strip()] if isinstance(listed, list) else []
    return parts or [(runs[-1].get("summary") or "see the board task").strip()]


def text(value):
    return isinstance(value, str) and bool(value.strip())


def parse_split(meta):
    """`(narrowed body, new title or None, cards)` of an architect's `done` result; SplitError says what is wrong."""
    narrowed = meta.get("narrowed")
    if not (isinstance(narrowed, dict) and text(narrowed.get("body"))):
        raise SplitError("`narrowed` must be {\"body\": <the whole new body of the card>}")
    title = narrowed.get("title")
    if title is not None and not text(title):
        raise SplitError("`narrowed.title` is a non-empty string when given")
    cards = meta.get("cards")
    if not (isinstance(cards, list) and cards):
        raise SplitError("`cards` must list at least one new card: with none the card is not split")
    parsed = []
    for position, card in enumerate(cards, 1):
        if not (isinstance(card, dict) and text(card.get("title")) and text(card.get("body"))):
            raise SplitError(f"card {position} needs a non-empty `title` and `body`")
        blockers = card.get("blocked_by", [])
        if not (isinstance(blockers, list) and all(type(b) is int and 1 <= b < position for b in blockers)
                and len(set(blockers)) == len(blockers)):
            raise SplitError(f"card {position}: `blocked_by` lists positions of earlier new cards (1 to "
                             f"{position - 1}), each once; the narrowed card is always a blocker")
        parsed.append({"title": card["title"].strip(), "body": card["body"].strip(), "blocked_by": list(blockers)})
    return narrowed["body"].strip(), (title.strip() if title else None), parsed


def branch_state(s):
    """The commits on the run's branch above its base, and its uncommitted changes, as lines for a brief."""
    tree = s["worktree"]
    commits = run.git(tree, "log", "--format=%h %s", f"{s['base_sha']}..HEAD").splitlines()
    changes = run.git(tree, "status", "--porcelain").splitlines()
    return [*(f"- {line}" for line in commits or ["no commits yet"]),
            *(["", "Uncommitted changes:", *(f"- {line}" for line in changes)] if changes else [])]


def architect_lines(project, s):
    role = run.graph_of(project).triggered(role_data.SPLIT)
    return [f"- {s['reviewer']}: architect, follow {run.brief_file(role)}, its section \"On the Hermes Kanban board\" "
            "included."]


def architect_task(project, s, tracker, parts, key, problem=None):
    """The board task of the architect, a child of the run's last task, in the run's worktree (read-only for it)."""
    issue = tracker.issue(run.card_number(s))
    body = "\n".join([
        f"Repository worktree: {s['worktree']} (branch {s['branch']}, {run.start_line(s)}). Read-only: you change "
        "neither the worktree, nor the tracker, nor the board.",
        "",
        f"The card is {s['ref']} {s['title']}; its text now:",
        "",
        (issue.get("body") or "").strip(),
        "",
        "## What the worker found",
        "The worker ended its attempt without a PR: the card is too big for one PR. The parts it sees:",
        *(f"- {part}" for part in parts),
        "",
        "## State of the branch",
        *branch_state(s),
        "",
        *(["## Your last result was refused", problem, "Complete the task again with a usable result.", ""]
          if problem else []),
        "## Who does what",
        *architect_lines(project, s),
        "Your name is the Assignee of your task context: do the role listed for it.",
        "",
        *run.language_lines(project),
        "## How to work",
        "- Decide whether the card holds several independent mechanisms; if so split it, if not refuse.",
        "- A split: complete the task with kanban_complete, `metadata={\"verdict\": \"done\", \"narrowed\": "
        "{\"body\": \"<the whole new body of this card>\"}, \"cards\": [{\"title\": \"...\", \"body\": \"...\", "
        "\"blocked_by\": []}]}`: the narrowed card keeps the committed work, each new card is blocked by it; "
        "`blocked_by` names earlier new cards by their 1-based position. Cards are in the tracker language.",
        "- A refusal (the card fits one PR): `metadata={\"verdict\": \"no_go\", \"reason\": \"<why it is one change>\"}`.",
        "- Never kanban_block this task: the harness reads your result."])
    return run.json.loads(run.kanban(
        "create", f"{s['ref']} split: {s['title']}", "--body", body, "--assignee", s["reviewer"],
        "--workspace", f"dir:{s['worktree']}", "--parent", s["tasks"][-1], "--completion-contract", "local-only",
        "--max-runtime", "1h", "--max-retries", str(run.MAX_BOARD_RETRIES), "--idempotency-key", key, "--json"))


def remember(state_dir, s, **changes):
    """Stores the current split with `changes`; returns it."""
    run.write(state_dir, s, split={**s["split"], **changes})
    return s["split"]


def owner_stuck(state_dir, s, notify, why):
    run.write(state_dir, s, phase="WAITING_OWNER", error=f"split: {why}",
              settle={"role": "worker", "state": "changes", "outcome": f"split: {why}"[:160]})
    notify(say("split_stuck", ref=s["ref"], title=s["title"], why=why))
    return s["phase"]


def begin(project, state_dir, s, tracker, parts, notify):
    asked = s.get("splits", 0)
    if asked >= run.run_roles(project)[0].round_limit:
        return owner_stuck(state_dir, s, notify, f"the worker found the card too big {asked + 1} times, "
                                                  "the architect's split did not make it fit")
    key = f"harness:{s['id']}:split{asked + 1}"
    made = architect_task(project, s, tracker, parts, key)
    run.write(state_dir, s, splits=asked + 1, architect_tasks=[*s.get("architect_tasks", []), made["id"]],
              split={"task": s["tasks"][-1], "n": asked + 1, "parts": parts, "architect_task": made["id"]},
              settle={"role": "worker", "state": "done", "outcome": "split"},
              attempt={"role": "architect", "board_task": made["id"]})
    return s["phase"]


def architect_result(project, s, shown):
    """`(metadata, summary)` of the architect's last completion of its board task `shown` (empty when there is none)."""
    runs = [r for r in shown.get("runs") or [] if r.get("profile") == s["reviewer"] and r.get("outcome") == "completed"]
    runs.sort(key=lambda r: int(r.get("started_at") or 0))
    if not runs:
        return {}, ""
    meta = runs[-1].get("metadata")
    return (meta if isinstance(meta, dict) else {}), (runs[-1].get("summary") or "").strip()


def go_on(project, state_dir, s, cur, lead, key, title=None):
    """A new worker task on the run's worktree, after the architect: `lead` says what changed in the card."""
    made = run.follow_up_task(project, s, f"{s['ref']} split: back to the worker", lead, key)
    s["tasks"].append(made["id"])
    run.write(state_dir, s, phase="RUNNING", **({"title": title} if title else {}),
              split={**cur, "applied": True},
              settle={"board_task": cur["architect_task"], "role": "architect", "state": "done"},
              attempt={"role": "worker", "board_task": made["id"]})
    return s["phase"]


def write_cards(state_dir, s, tracker, cur, narrowed, title, cards):
    """The tracker writes of a split, each recorded as done: a pass that died halfway repeats none of them. The
    narrowed card is edited, then the new cards are created, then every new card is blocked by the narrowed card
    and by the earlier new cards it names. Returns the numbers of the new cards."""
    for method in ("edit", "create", "block"):
        if not callable(getattr(tracker, method, None)):
            raise run.KanbanError(f"{s['id']}: the tracker cannot {method} a card, so a split cannot be written")
    number = run.card_number(s)
    written = cur.get("written") or {"edited": False, "created": [], "blocked": 0}
    if not written["edited"]:
        tracker.edit(number, narrowed)
        if title and callable(getattr(tracker, "rename", None)):
            tracker.rename(number, title)
        written = {**written, "edited": True}
        cur = remember(state_dir, s, written=written)
    for index in range(len(written["created"]), len(cards)):
        made = tracker.create(cards[index]["title"], cards[index]["body"])
        written = {**written, "created": [*written["created"], made]}
        cur = remember(state_dir, s, written=written)
    created = written["created"]
    pairs = [(blocker, created[index]) for index, card in enumerate(cards)
             for blocker in (number, *(created[position - 1] for position in card["blocked_by"]))]
    for done in range(written["blocked"], len(pairs)):
        tracker.block(*pairs[done])
        written = {**written, "blocked": done + 1}
        cur = remember(state_dir, s, written=written)
    return created


def follow(project, state_dir, s, tracker, notify):
    """The architect's task of the current split: wait for it, then apply its result."""
    cur = s["split"]
    architect = run.graph_of(project).triggered(role_data.SPLIT)
    shown = run.board_task(cur["architect_task"])
    status = shown["task"]["status"]
    if status == "archived":
        return owner_stuck(state_dir, s, notify, f"the architect's board task {cur['architect_task']} was archived")
    if status != "done":
        return s["phase"]
    meta, summary = architect_result(project, s, shown)
    parsed = problem = None
    if meta.get("verdict") == "done":
        try:
            parsed = parse_split(meta)
        except SplitError as error:
            problem = str(error)
    failures = s.get("architect_failures", 0)
    outcome = role_data.decide(run.graph_of(project), architect.name, {} if problem else meta, failures)
    if outcome.kind == "owner_item":
        return owner_stuck(state_dir, s, notify, problem or (
            f"the architect gave no usable result {failures + 1} times" if not meta.get("verdict") else
            f"the architect refused the split {failures + 1} times"))
    if outcome.kind == "retry":
        why = problem or "the result had no verdict `done` or `no_go`"
        key = f"harness:{s['id']}:split{cur['n']}-try{failures + 1}"
        made = architect_task(project, s, tracker, cur["parts"], key, problem=why)
        run.write(state_dir, s, architect_failures=failures + 1,
                  architect_tasks=[*s["architect_tasks"], made["id"]],
                  split={**cur, "architect_task": made["id"]},
                  settle={"board_task": cur["architect_task"], "role": "architect", "state": "failed",
                          "outcome": why[:160]},
                  attempt={"role": "architect", "board_task": made["id"]})
        return s["phase"]
    if outcome.kind == "route":      # refused: the card fits one PR
        reason = (meta.get("reason") if text(meta.get("reason")) else summary) or "the card fits one PR"
        run.write(state_dir, s, architect_failures=failures + 1)
        return go_on(project, state_dir, s, s["split"], (
            "You ended your attempt asking for a split, and the architect refused it: the card fits one PR. Its reason:\n"
            f"{reason.strip()}\n\nImplement the whole card in this branch; the commits already there stay."),
            f"split{cur['n']}-worker")
    narrowed, title, cards = parsed
    created = write_cards(state_dir, s, tracker, cur, narrowed, title, cards)
    return go_on(project, state_dir, s, s["split"], (
        f"You ended your attempt asking for a split. The architect narrowed the card and moved the rest to new cards "
        f"({', '.join(f'#{number}' for number in created)}), each blocked by this one. Do only the narrowed card below; "
        "its text replaces the card's text in the first task. Continue in this branch: the commits already there "
        f"stay.\n\n## Narrowed card\n\n{narrowed}"), f"split{cur['n']}-worker", title)


def step(project, state_dir, s, shown, tracker, notify):
    """The phase when the run's done board task is a split's to handle (a worker's request, or the architect still
    on it), None when it is an ordinary delivery."""
    if s.get("kind", "card") != "card":
        return None
    cur = s.get("split")
    if cur and cur["task"] == s["tasks"][-1] and not cur.get("applied"):
        return follow(project, state_dir, s, tracker, notify)
    parts = worker_parts(project, s, shown)
    return None if parts is None else begin(project, state_dir, s, tracker, parts, notify)
