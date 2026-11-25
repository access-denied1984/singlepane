"""`harness retro collect|status`: collects human review comments and reports what the ledger has not assessed yet.

    harness retro collect [--repo OWNER/NAME] [--project P]   fetch what is new for every source
    harness retro status [--project P] [--json]               what waits for the retro; one GitHub search per repository

The sources are the `sources` ledger of the `retro_store`: one entry per GitHub repository
(`{repo, project, stack}`, pull request comments) and one per project without pull requests
(`{sessions, stack, claude_projects, claude_prefix, codex_sessions, codex_cwd}`, where the owner reviews in agent
sessions: their messages and the reports of reviewer roles, read from session journals on this machine by
`sessions.py`).

Every new row goes out through `events.record` (a `pr_comment`, `owner_correction` or `role_report` event), so it
reaches the store through the outbox like every event; nothing here writes to the store. What is already collected
is read from the store: a row's `url` says it is known, and a `collect_run` event marks when a source was last
collected, so a run takes the pull requests updated since that day (comments keep arriving on old pull requests)
and the journals changed since that time. Rows are recorded oldest first and the marker last, so an interrupted
run is repeated safely: a row is stored once, keyed by its URL.

"Assessed" is derived, not stored: a human comment is assessed once a ledger finding carries its URL; an agent
review run once a finding names it in `run`.
"""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import events, sessions
from .registry import resolve_store

NO_DATA = 3
MARKER = "collect_run"
PR_COMMENT = "pr_comment"
OWNER = "owner_correction"
ROLE = "role_report"
AGENT_RUN = "review_round"


def gh_json(*args):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else []


def gh_lines(*args):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def is_bot(user):
    return user.get("type") == "Bot" or user.get("login", "").endswith("[bot]")


def read_rows(store, kind):
    """The rows of `kind` the store holds; an unreadable store knows none (the outbox and the store dedupe by url)."""
    try:
        return list(store.read(kind))
    except Exception:
        return []


def known_urls(store, *kinds):
    return {row.get("url") for kind in kinds for row in read_rows(store, kind)}


def last_collected(store, key):
    """When the source `key` was last collected, from its `collect_run` events; None when it never was."""
    times = [row["payload"]["collected_at"] for row in read_rows(store, MARKER) if row["payload"].get("source") == key]
    return max(times, default=None)


def mark_collected(key, project, started):
    events.record(MARKER, key, {"source": key, "project": project, "collected_at": started},
                  url=f"collect:{key}:{started[:10]}")


def fetch_pr(repo, pr):
    number, author = pr["number"], pr["author"]["login"]
    base = {"repo": repo, "pr": number, "pr_author": author}
    comments = gh_lines("api", f"repos/{repo}/pulls/{number}/comments", "--paginate", "--jq", ".[]")
    reviews = gh_lines("api", f"repos/{repo}/pulls/{number}/reviews", "--paginate", "--jq", ".[]")
    rows = [
        {**base, "user": c["user"]["login"], "path": c["path"], "commit": c["original_commit_id"],
         "url": c["html_url"], "reply": c.get("in_reply_to_id") is not None, "created_at": c["created_at"],
         "body": c["body"]}
        for c in comments if not is_bot(c["user"])
    ]
    rows += [
        {**base, "user": r["user"]["login"], "path": None, "commit": r["commit_id"], "url": r["html_url"],
         "reply": False, "created_at": r.get("submitted_at"), "body": r["body"]}
        for r in reviews if r.get("body") and r.get("user") and not is_bot(r["user"])
    ]
    return rows


def collect_repo(store, source, out=print):
    repo, project = source["repo"], source["project"]
    started = now()
    since = last_collected(store, repo)
    search = f"updated:>={since[:10]}" if since else ""
    prs = gh_json("pr", "list", "--repo", repo, "--state", "all", "--limit", "2000", "--search", search,
                  "--json", "number,author")
    prs = [pr for pr in prs if not pr["author"].get("is_bot")]

    known = known_urls(store, PR_COMMENT)
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = [row for batch in pool.map(lambda pr: fetch_pr(repo, pr), prs) for row in batch]
    new = sorted((row for row in rows if row["url"] not in known), key=lambda row: (row["created_at"] or "", row["pr"]))
    for row in new:
        events.record(PR_COMMENT, f"github:{repo}", {**row, "project": project, "stack": source.get("stack")},
                      url=row["url"])
    mark_collected(repo, project, started)
    out(f"{repo}: {len(prs)} pull requests updated, {len(new)} new comments")


def collect_sessions(store, source, out=print):
    project = source["sessions"]
    key = f"sessions:{project}"
    started = now()
    since = last_collected(store, key)
    since = datetime.fromisoformat(since).timestamp() if since else None
    known = known_urls(store, OWNER, ROLE)
    kinds = {"owner": OWNER, "role": ROLE}
    counts = {"owner": 0, "role": 0}
    for row in sessions.session_rows(source, since):
        if row["url"] in known:
            continue
        known.add(row["url"])
        kind = row.pop("kind")
        events.record(kinds[kind], row.get("client") or "session",
                      {**row, "project": project, "stack": source.get("stack")}, url=row["url"])
        counts[kind] += 1
    mark_collected(key, project, started)
    out(f"{project}: {counts['owner']} new owner messages, {counts['role']} new role reports")


def sources_of(store):
    return store.ledger_get("sources")


def collect_all(store, repo=None, project=None, out=print):
    """Collects every source the filters leave. A source that fails stops the run; the rows recorded so far stay."""
    for source in sources_of(store):
        if "repo" in source:
            if repo and source["repo"] != repo or project and source["project"] != project:
                continue
            collect_repo(store, source, out)
        elif "sessions" in source:
            if repo or project and source["sessions"] != project:
                continue
            collect_sessions(store, source, out)


def assessed(store):
    findings = store.ledger_get("findings")
    return {f["url"] for f in findings if f.get("url")}, {f["run"] for f in findings if f.get("run")}


def prs_updated_since(repo, since):
    try:
        return gh_json("api", "-X", "GET", "search/issues", "-f", f"q=repo:{repo} is:pr updated:>={since[:10]}",
                       "--jq", "{n: .total_count}")["n"]
    except (subprocess.CalledProcessError, KeyError, TypeError):
        return None


def status(store, project=None):
    urls, runs = assessed(store)
    result = []
    for source in sources_of(store):
        if "repo" in source:
            repo, name = source["repo"], source["project"]
            if project and name != project:
                continue
            since = last_collected(store, repo)
            pending = sum(1 for row in read_rows(store, PR_COMMENT)
                          if row["payload"]["repo"] == repo and not row["payload"]["reply"] and row["url"] not in urls)
            agent = sorted(row["url"] for row in read_rows(store, AGENT_RUN)
                           if row["payload"].get("project") == name and row["url"] not in urls | runs)
            result.append({"repo": repo, "project": name, "collected_at": since, "pending_comments": pending,
                           "pending_agent_runs": agent,
                           "prs_updated_since": prs_updated_since(repo, since) if since else None})
        elif "sessions" in source:
            name = source["sessions"]
            if project and name != project:
                continue
            owner = [r for r in read_rows(store, OWNER) if r["payload"].get("project") == name and r["url"] not in urls]
            roles = [r for r in read_rows(store, ROLE) if r["payload"].get("project") == name and r["url"] not in urls]
            result.append({"sessions": name, "project": name, "collected_at": last_collected(store, f"sessions:{name}"),
                           "pending_owner_messages": len(owner), "pending_role_reports": len(roles)})
    return result


def print_status(items, as_json=False, out=print):
    if as_json:
        out(json.dumps(items))
        return
    for item in items:
        if "sessions" in item:
            out(f"{item['project']}: {item['pending_owner_messages']} owner messages and "
                f"{item['pending_role_reports']} role reports not assessed; sessions collected "
                f"{item['collected_at'] or 'never'}")
            continue
        updated = "unknown" if item["prs_updated_since"] is None else item["prs_updated_since"]
        out(f"{item['project']}: {item['pending_comments']} comments and {len(item['pending_agent_runs'])} "
            f"agent review runs not assessed; {updated} pull requests updated since "
            f"{item['collected_at'] or 'never'}")


def run(args):
    """`harness retro <action>` with the machine's retro store bound; returns the exit code."""
    try:
        store = resolve_store()
    except RuntimeError:
        print("harness: no retro store: set `retro` (type and path) in the machine file", file=sys.stderr)
        return NO_DATA
    try:
        if not sources_of(store):
            print("harness: no sources in the retro store (the `sources` ledger): nothing to collect", file=sys.stderr)
            return NO_DATA
        if args.action == "status":
            print_status(status(store, args.project), args.json)
        else:
            collect_all(store, args.repo, args.project)
    except subprocess.CalledProcessError as error:
        print(f"harness: gh failed: {' '.join(error.cmd)}\n{error.stderr}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"harness: retro {args.action}: {error}", file=sys.stderr)
        return 1
    return 0
