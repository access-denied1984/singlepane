"""GitHub as an event source (Annex E of issue #23): after the watch sees a feed change, the pull requests it
concerns become `pr.*` events instead of one anonymous tick.

One pass per repository reads `gh pr list --state all --search "updated:>=<cursor>" --author @me` plus every pull
request a live run holds (a merged or closed one is no longer in an open list, so the run's own number is the only
way to see its merge), turns each into events with ids taken from the facts (repeating a read repeats the ids), and
appends the events to the inbox first; only then the per-repository cursor moves. A crash between the two re-reads
the same window and appends nothing twice.

- `pr.opened`: first sight of an open PR (the initial run has no cursor and reads every open PR of the owner).
- `pr.head_moved`: the head commit differs from the one recorded last (id carries the head).
- `pr.merged` / `pr.closed`: the PR is no longer open.
- `pr.review_activity`: unresolved review threads whose last comment is not ours; the id carries the newest such
  comment, so a new comment at the same head is a new event.

A GitHub that does not answer, an answer that is no JSON or a page that may be cut at its limit leaves the cursor
where it was and asks for `reconcile.subject` of the project's live runs; what was read is still kept.
"""
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from ...core import events

LIMIT = 1000                    # `gh pr list` pages through the API itself; a list this long may be cut off
FIELDS = "number,state,headRefOid,baseRefName,createdAt,updatedAt,mergedAt,closedAt,mergeCommit"
STATE_FILE = "github-state.json"      # `{slug: {"cursor": ISO time, "heads": {number: oid}}}` under `<state dir>/events/`
THREADS = """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  viewer { login }
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { isResolved comments(last: 1) { nodes { databaseId author { login } } } } } } } }"""
UNREACHABLE = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, timeout=120).stdout


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def live_prs(state_dir):
    """The numbers of the pull requests of runs that are not over."""
    from ...core import kanban_run, run_events
    found = set()
    for path in kanban_run.run_files(state_dir):
        run = events.load_json(path, {})
        number = events._pr_number(run) if isinstance(run, dict) else None
        if number is not None and run.get("phase") not in run_events.ENDED:
            found.add(int(number))
    return found


class Poller:
    """One repository of one project. `gh(*args) -> str` is the `gh` CLI; `reconcile()` appends the project's
    `reconcile.subject` events."""

    def __init__(self, project, slug, state_dir, gh=gh, *, limit=LIMIT, now=now_text, reconcile=None, live=None):
        self.project, self.slug, self.state_dir = project, slug, Path(state_dir)
        self.gh, self.limit, self.now = gh, limit, now
        self.reconcile = reconcile or (lambda: None)
        self.live = live or (lambda: live_prs(self.state_dir))

    # ---- state

    def _file(self):
        return events.folder(self.state_dir) / STATE_FILE

    def _state(self):
        everything = events.load_json(self._file(), {})
        mine = everything.get(self.slug) if isinstance(everything, dict) else None
        return everything if isinstance(everything, dict) else {}, mine if isinstance(mine, dict) else {}

    # ---- reads

    def _json(self, *args):
        return json.loads(self.gh(*args))

    def _listed(self, cursor):
        """`(pull requests, complete)`; the initial read is every open PR, a later one the PRs updated since."""
        args = ["pr", "list", "--repo", self.slug, "--author", "@me", "--limit", str(self.limit), "--json", FIELDS]
        args += ["--state", "all", "--search", f"updated:>={cursor}"] if cursor else ["--state", "open"]
        rows = self._json(*args)
        return rows, len(rows) < self.limit

    def _with_live(self, rows):
        have = {row["number"] for row in rows}
        for number in sorted(self.live() - have):
            rows.append(self._json("pr", "view", str(number), "--repo", self.slug, "--json", FIELDS))
        return rows

    def _unanswered(self, number):
        """`(count, newest comment id)` of the unresolved review threads whose last comment is not ours."""
        owner, name = self.slug.split("/", 1)
        count, newest, after = 0, 0, None
        while True:
            args = ["api", "graphql", "-f", f"query={THREADS}", "-f", f"owner={owner}", "-f", f"name={name}",
                    "-F", f"number={number}"] + ([f"after={after}"] if after else [])
            data = self._json(*args)["data"]
            me = data["viewer"]["login"]
            page = data["repository"]["pullRequest"]["reviewThreads"]
            for thread in page["nodes"]:
                last = thread["comments"]["nodes"][-1]
                if not thread["isResolved"] and (last["author"] or {}).get("login") != me:
                    count, newest = count + 1, max(newest, last["databaseId"])
            if not page["pageInfo"]["hasNextPage"]:
                return count, newest
            after = page["pageInfo"]["endCursor"]

    # ---- events

    def _event(self, kind, number, key, **data):
        return events.event("github", kind, self.project, f"pr:{number}", {"number": number, **data},
                            id=events.digest(json.dumps([self.slug, kind, number, *key]))[:32])

    def _events_of(self, row, cursor, heads):
        number, head, state = row["number"], row["headRefOid"], row["state"]
        base = {"repo": self.slug, "head": head, "base": row.get("baseRefName")}
        if state == "MERGED":
            oid = (row.get("mergeCommit") or {}).get("oid")
            return [self._event("pr.merged", number, [oid or row.get("mergedAt")], merge_commit=oid, **base)]
        if state == "CLOSED":
            return [self._event("pr.closed", number, [row.get("closedAt")], **base)]
        found = []
        if not cursor or row["createdAt"] >= cursor:
            found.append(self._event("pr.opened", number, [], **base))
        if heads.get(str(number)) != head and not found:
            found.append(self._event("pr.head_moved", number, [head], previous=heads.get(str(number)), **base))
        count, newest = self._unanswered(number)
        if count:
            found.append(self._event("pr.review_activity", number, ["review", newest], unanswered=count,
                                     newest_comment=newest, **base))
        return found

    # ---- one pass

    def poll(self):
        """True when the cursor moved."""
        everything, mine = self._state()
        cursor, heads = mine.get("cursor"), dict(mine.get("heads") or {})
        started = self.now()
        try:
            rows, complete = self._listed(cursor)
            rows = self._with_live(rows)
            found = [record for row in rows for record in self._events_of(row, cursor, heads)]
        except UNREACHABLE as error:
            detail = (getattr(error, "stderr", None) or str(error)).strip()
            print(f"singlepane watch: {self.slug}: GitHub is not read: {detail}", flush=True)
            self.reconcile()
            return False
        for record in found:
            events.append(self.state_dir, record)
        if not complete:
            print(f"singlepane watch: {self.slug}: {len(rows)} pull requests may be cut off at the limit {self.limit}; "
                  "the cursor stays", flush=True)
            self.reconcile()
            return False
        heads.update({str(row["number"]): row["headRefOid"] for row in rows if row["state"] == "OPEN"})
        everything[self.slug] = {"cursor": started, "heads": heads}
        events.write_atomic(self._file(), json.dumps(everything, indent=1, sort_keys=True))
        return True


def poll_all(machine, *, make=None):
    """One pass over every project with a GitHub repository; a repository that fails is told, the others go on."""
    from ...core import kanban_run, run_events
    from .watch import repo_slug
    for project in machine.projects.values():
        if project.delivery == "local":
            continue
        try:
            slug, state_dir = repo_slug(project.repo), kanban_run.state_dir_of(project.repo)
        except (subprocess.SubprocessError, OSError) as error:
            print(f"singlepane watch: {project.name}: no repository: {error}", flush=True)
            continue
        reconcile = (lambda project=project: run_events.enqueue_reconcile([project], kanban_run.state_dir_of))
        (make or Poller)(project.name, slug, state_dir, reconcile=reconcile).poll()
