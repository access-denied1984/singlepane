"""Reviews of colleagues' PRs wait for the owner (job `review_colleagues`, approval `post_review`).

The review agent (cron `pr-review-colleagues`) posts nothing: it writes the draft and registers it with
`singlepane review-draft`, which keeps it in a pending file. Each tick asks the owner through approvals.gate (a Yes/No
question on the corkboard, or at once when he set `auto`): a Yes posts exactly the drafted review, at the head it
was written for; a No or a dismissed question drops it; a PR whose head moved drops the stale draft unposted and tells the owner (the
agent reviews the new head on its next run). `review-draft` takes only the full 40-character SHA of the current head.

A draft is JSON: `{"event": "APPROVE" | "REQUEST_CHANGES" | "COMMENT", "body": str,
"comments": [{"path", "line", "body"}]}`, lines on the new side of the diff.

Next to the pending file a history file keeps one record per registered draft (an attempt), whatever happens to it:
superseded by a newer draft of the same PR, stale head, declined, unreadable, refused, or accepted by GitHub. A record
names the canonical repository, PR, reviewed head, attempt id and the session that registered it (read from the launcher's
environment, never guessed: absent stays absent). `accepted` means GitHub answered the post; `confirmed` only becomes
true when the review is read back from GitHub at the reviewed head. The history is never a source of posts.
"""
import fcntl
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

from ...core.items import marked
from ...core.language import say
from ...core import controls
from ...core.queue_sources import HEAD_CHANGES, SELECTS     # noqa: F401  (the settings the detection is read with)

EVENTS = ("APPROVE", "REQUEST_CHANGES", "COMMENT")
DRAFTS = Path.home() / ".hermes" / "state" / "pr-review" / "pending.json"     # where `review-draft` registers the drafts


class PostError(Exception):
    pass


class RoleError(Exception):
    pass


ROLE_JOB = "pr-review-colleagues"     # the cron job whose prompt is the review role until `[colleague_review] role` names a file


def role_text(setting, jobs_file, config_repo):
    """The role text of a review run: the file `setting` names (relative to the config repository), else, when it is
    empty, the prompt of the cron job `pr-review-colleagues` in `jobs_file` (Hermes' `cron/jobs.json`), unchanged."""
    try:
        if setting:
            return (Path(config_repo) / setting).read_text()
        jobs = json.loads(Path(jobs_file).read_text())
        jobs = jobs["jobs"] if isinstance(jobs, dict) else jobs
        return next(job["prompt"] for job in jobs if job.get("name") == ROLE_JOB)
    except StopIteration:
        raise RoleError(f"no cron job {ROLE_JOB} in {jobs_file}: the review role text is not found") from None
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RoleError(f"the review role text is not readable: {error}") from error


def load(state):
    state = Path(state)
    return json.loads(state.read_text()) if state.exists() else []


def save(state, items):
    state = Path(state)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(items, indent=1, ensure_ascii=False))


def history_path(state):
    return Path(state).with_name("history.json")


def canonical(repo):
    return str(Path(repo).resolve())


def attempt_id(repo, pr, sha, review_file):
    """One draft file of one head of one PR is one attempt; a second draft of the same head is another."""
    raw = "\0".join((canonical(repo), str(pr), sha, str(Path(review_file).resolve())))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def origin_from_env(environ):
    """The session that runs the registration, as the launcher set it; None when it did not."""
    session = (environ.get("HERMES_SESSION_ID") or "").strip()
    return {"session_id": session} if session else None


def attempt_of(item):
    return item.get("attempt") or attempt_id(item["repo"], item["pr"], item["sha"], item.get("review_file", ""))


def same_attempt(record, item):
    return (record["repo"], record["pr"], record["sha"], record["attempt"]) == (
        canonical(item["repo"]), item["pr"], item["sha"], attempt_of(item))


def record(history, item, **changes):
    """Update the history record of this attempt; a legacy pending item without one gets it now, origin unknown."""
    records = load(history)
    found = next((r for r in records if same_attempt(r, item)), None)
    if found is None:
        found = {"repo": canonical(item["repo"]), "pr": item["pr"], "sha": item["sha"], "attempt": attempt_of(item),
                 "review_file": item.get("review_file"), "author": item.get("author"), "title": item.get("title"),
                 "summary": item.get("summary"), "origin": None, "state": "pending", "registered_at": time.time()}
        records.append(found)
    found.update(changes, updated_at=time.time())
    save(history, records)


def add(state, *, repo, pr, sha, review_file, author, title, summary, origin=None, history=None, run=None):
    """Registers a draft. `run`: the board run (its id) that wrote it; the cron job names none."""
    history = history or history_path(state)
    attempt = attempt_id(repo, pr, sha, review_file)
    item = {"repo": str(repo), "pr": pr, "sha": sha, "review_file": str(review_file), "author": author,
            "title": title, "summary": summary, "attempt": attempt, **({"run": run} if run else {})}
    records = load(history)
    if any(same_attempt(r, item) for r in records):
        return attempt                                          # registered before: no second queue entry, no new origin
    sent = next((r for r in records if canonical(r["repo"]) == canonical(repo) and r["pr"] == pr and r["sha"] == sha
                 and r["state"] == "accepted"), None)
    if sent:                                                    # the head was already sent to GitHub: one review of it, never a second
        return sent["attempt"]
    items = []
    for old in load(state):
        if canonical(old["repo"]) == canonical(repo) and old["pr"] == pr:
            record(history, old, state="superseded", superseded_by=attempt)   # a newer draft of the same PR replaces it
        else:
            items.append(old)
    items.append(item)
    save(state, items)
    record(history, item, origin=origin, **({"run": run} if run else {}))
    return attempt


DECIDED = ("accepted", "declined", "refused")      # the owner was asked: the draft reached the approval


def _live(rec, records, depth=0):
    """True when the record's draft is, or got to, the owner's question: waiting for it, or answered (`DECIDED`), or
    replaced by a draft of the same head that is. A draft dropped without his answer (unreadable, a head that
    moved, replaced by another head's draft) is not."""
    if rec["state"] == "pending" or rec["state"] in DECIDED:
        return True
    if rec["state"] == "superseded" and depth < 8:
        by = next((r for r in records if r["attempt"] == rec.get("superseded_by")), None)
        return by is not None and (by["repo"], by["pr"], by["sha"]) == (rec["repo"], rec["pr"], rec["sha"]) \
            and _live(by, records, depth + 1)
    return False


def _of_head(records, repo, pr, sha):
    where = canonical(repo)
    return [r for r in records if canonical(r["repo"]) == where and r["pr"] == pr and r["sha"] == sha]


def live_draft(state, repo, pr, sha, run=None):
    """True when a draft of PR `pr` at the head `sha` of `repo` is registered and live (`_live`); with `run`, one that the
    board run of that id wrote. The history holds every attempt, so a draft the tick already took from the pending file
    still counts when it was answered."""
    records = load(history_path(state))
    return any(_live(r, records) for r in _of_head(records, repo, pr, sha) if run is None or r.get("run") == run)


def claims_path(state):
    return Path(state).with_name("claims.json")


def _locked(state):
    path = Path(state).with_name("claims.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def claim(state, repo, pr, sha, holder):
    """Takes the head of PR `pr` for one review: True for `holder` when nobody else has it. It has someone when a live
    draft of the head is registered, when the cron job already writes its draft files (`<PR>-<sha>.md|json` beside the
    pending file: it writes them before it registers), or when another holder claimed it. The check and the claim are
    one step under a lock, so two starters at the same moment get one True. The same holder may claim again."""
    key = f"{canonical(repo)}#{pr}@{sha}"
    with _locked(state):
        if live_draft(state, repo, pr, sha) or any((Path(state).parent / f"{pr}-{sha}{ext}").exists() for ext in (".md", ".json")):
            return False
        path = claims_path(state)
        claims = json.loads(path.read_text()) if path.exists() else {}
        if claims.get(key, holder) != holder:
            return False
        claims[key] = holder
        path.write_text(json.dumps(claims, indent=1))
        return True


def release(state, repo, pr, sha, holder):
    """Gives the head back after a start that failed, so the next start may take it."""
    key = f"{canonical(repo)}#{pr}@{sha}"
    with _locked(state):
        path = claims_path(state)
        claims = json.loads(path.read_text()) if path.exists() else {}
        if claims.get(key) == holder:
            del claims[key]
            path.write_text(json.dumps(claims, indent=1))


FULL_SHA = re.compile(r"[0-9a-f]{40}")

def selected(prs, me, select, teams):
    """The PRs of colleagues the owner is to review, as `[{number, sha, title, author, url}]` in the order of `prs` (the
    open pull requests as `gh api repos/{owner}/{repo}/pulls` lists them). `requested_reviewer`: the owner is a requested
    reviewer; `any_open_pr`: every open PR; `team`: a requested team the owner belongs to, `teams` being the
    `(organisation, slug)` pairs of his memberships. His own PRs and a bot's are never taken; a draft follows `select` like any open PR."""
    if select not in SELECTS:
        raise ValueError(f"unknown select {select!r}; known: {', '.join(SELECTS)}")
    me = me.lower()

    def asked(pr):
        if select == "any_open_pr":
            return True
        if select == "requested_reviewer":
            return any(r["login"].lower() == me for r in pr.get("requested_reviewers") or ())
        organisation = pr["base"]["repo"]["owner"]["login"]
        return any((organisation, team["slug"]) in teams for team in pr.get("requested_teams") or ())

    return [{"number": pr["number"], "sha": pr["head"]["sha"], "title": pr["title"], "author": pr["user"]["login"],
             "url": pr["html_url"]}
            for pr in prs
            if pr["user"]["login"].lower() != me and pr["user"].get("type") != "Bot" and asked(pr)]


def _api(repo, path, paginate=False):
    argv = ["gh", "api", *(["--paginate", "--jq", ".[]"] if paginate else []), path]      # one item a line
    out = subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()] if paginate else json.loads(out)


def gh_me(repo):
    return subprocess.run(["gh", "api", "user", "--jq", ".login"], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def gh_teams(repo):
    """The `(organisation, slug)` of every team the owner belongs to."""
    return {(team["organization"]["login"], team["slug"]) for team in _api(repo, "user/teams?per_page=100", paginate=True)}


def gh_open_prs(repo):
    return _api(repo, "repos/{owner}/{repo}/pulls?state=open&per_page=100", paginate=True)


def head_problem(repo, pr, sha):
    """Why a draft cannot be keyed by `sha`: it must be the PR's current head as the full 40-character SHA; None if fine."""
    if not FULL_SHA.fullmatch(sha):
        return f"--sha must be the full 40-character head SHA, got {sha!r}"
    try:
        head = gh_head(repo, pr)
    except (subprocess.CalledProcessError, OSError) as error:
        return f"cannot read the head of PR #{pr}: {error}"
    if head != sha:
        return f"--sha {sha} is not the current head of PR #{pr}: {head}"
    return None


def payload(sha, review):
    if review.get("event") not in EVENTS:
        raise ValueError(f"unknown review event {review.get('event')!r}")
    return {"commit_id": sha, "event": review["event"], "body": marked(review.get("body") or ""),
            "comments": [{"path": c["path"], "line": int(c["line"]), "side": "RIGHT", "body": marked(c["body"])}
                         for c in review.get("comments") or []]}


def run(state, gate, head_of, post, notify, *, projects, controls_path, confirm=None, history=None):
    history = history or history_path(state)
    keep = []
    for item in load(state):
        project = next((name for name, p in projects.items() if Path(p.repo).resolve() == Path(item['repo']).resolve()), None)
        if not controls.load(controls_path, project)['jobs']['review_colleagues']:
            keep.append(item)     # switched off after the draft was written: it waits, unasked, for the switch to go on again
            continue
        pr, sha = item["pr"], item["sha"]
        found_head = head_of(item["repo"], pr)
        if found_head != sha:
            record(history, item, state="stale_head", found_head=found_head)
            notify(say("review_stale", pr=pr, author=item["author"], stored=sha, found=found_head))
            continue
        try:
            review = json.loads(Path(item["review_file"]).read_text())
            payload(sha, review)
        except (OSError, ValueError, KeyError, TypeError) as error:
            record(history, item, state="unreadable", error=str(error))
            notify(say("review_unreadable", pr=pr, author=item["author"], error=error))
            continue
        verdict = gate(project, "post_review", f"{pr}@{sha}", title=f"Post the review of PR #{pr} ({item['author']})?",
                       question=f"«{item['title']}»: {item['summary']}. Draft: {item['review_file']}. "
                                "Yes posts it as written.",
                       link=f"https://github.com/{repo_slug(item['repo'])}/pull/{pr}" if item["repo"] else None)
        if verdict == "wait":
            keep.append(item)
        elif verdict == "go":
            try:
                response = post(item["repo"], pr, sha, review)
            except PostError as error:
                record(history, item, state="refused", error=str(error))
                notify(say("review_refused", pr=pr, author=item["author"], error=error, file=item["review_file"]))
                continue
            record(history, item, state="accepted", confirmed=False,
                   review_id=response.get("id") if isinstance(response, dict) else None)
            notify(say("review_sent", pr=pr, author=item["author"]))
        else:
            record(history, item, state="declined")
    save(state, keep)
    if confirm:
        confirm_accepted(history, confirm)


def confirm_accepted(history, confirm):
    """Read accepted reviews back from GitHub; only this marks one confirmed. Never posts."""
    for entry in load(history):
        if entry["state"] != "accepted" or entry.get("confirmed") or entry.get("review_id") is None:
            continue
        try:
            confirmed = bool(confirm(entry["repo"], entry["pr"], entry["sha"], entry["review_id"]))
        except (subprocess.CalledProcessError, OSError, ValueError):
            confirmed = False
        if confirmed:
            record(history, entry, confirmed=True)


def repo_slug(repo):
    try:
        return subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=repo,
                              check=True, capture_output=True, text=True).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return ""


def gh_head(repo, pr):
    return subprocess.run(["gh", "pr", "view", str(pr), "--json", "headRefOid", "--jq", ".headRefOid"], cwd=repo,
                          check=True, capture_output=True, text=True).stdout.strip()


def gh_post(repo, pr, sha, review):
    done = subprocess.run(["gh", "api", "-X", "POST", f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews", "--input", "-"],
                          cwd=repo, input=json.dumps(payload(sha, review)), capture_output=True, text=True)
    if done.returncode:
        raise PostError((done.stderr or done.stdout).strip()[-300:])
    try:
        return json.loads(done.stdout)
    except ValueError:
        return {}


def gh_confirm(repo, pr, sha, review_id):
    """True when GitHub lists this review as submitted at the reviewed head."""
    done = subprocess.run(["gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews/{review_id}"], cwd=repo,
                          capture_output=True, text=True)
    if done.returncode:
        return False
    try:
        remote = json.loads(done.stdout)
    except ValueError:
        return False
    return remote.get("commit_id") == sha and remote.get("state") not in (None, "PENDING")
