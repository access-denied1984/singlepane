"""Reviews of colleagues' PRs wait for the owner (job `review_colleagues`, approval `post_review`).

The review agent (cron `pr-review-colleagues`) posts nothing: it writes the draft and registers it with
`singlepane review-draft`, which keeps it in a pending file. Each tick asks the owner through approvals.gate (a Yes/No
question on the corkboard, or at once when he set `auto`): a Yes posts exactly the drafted review, at the head it
was written for; a No or a dismissed question drops it; a PR whose head moved drops the stale draft unposted (the
agent reviews the new head on its next run).

A draft is JSON: `{"event": "APPROVE" | "REQUEST_CHANGES" | "COMMENT", "body": str,
"comments": [{"path", "line", "body"}]}`, lines on the new side of the diff.
"""
import json
import subprocess
from pathlib import Path

from ...core.items import marked
from ...core.language import say
from ...core import controls

EVENTS = ("APPROVE", "REQUEST_CHANGES", "COMMENT")


class PostError(Exception):
    pass


def load(state):
    state = Path(state)
    return json.loads(state.read_text()) if state.exists() else []


def save(state, items):
    state = Path(state)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(items, indent=1, ensure_ascii=False))


def add(state, *, repo, pr, sha, review_file, author, title, summary):
    items = [i for i in load(state) if i["pr"] != pr]          # a newer draft of the same PR replaces the old one
    items.append({"repo": str(repo), "pr": pr, "sha": sha, "review_file": str(review_file), "author": author,
                  "title": title, "summary": summary})
    save(state, items)


def payload(sha, review):
    if review.get("event") not in EVENTS:
        raise ValueError(f"unknown review event {review.get('event')!r}")
    return {"commit_id": sha, "event": review["event"], "body": marked(review.get("body") or ""),
            "comments": [{"path": c["path"], "line": int(c["line"]), "side": "RIGHT", "body": marked(c["body"])}
                         for c in review.get("comments") or []]}


def run(state, gate, head_of, post, notify, *, projects, controls_path):
    keep = []
    for item in load(state):
        project = next((name for name, p in projects.items() if Path(p.repo).resolve() == Path(item['repo']).resolve()), None)
        if not controls.load(controls_path, project)['jobs']['review_colleagues']:
            continue
        pr, sha = item["pr"], item["sha"]
        if head_of(item["repo"], pr) != sha:
            continue
        try:
            review = json.loads(Path(item["review_file"]).read_text())
            payload(sha, review)
        except (OSError, ValueError, KeyError, TypeError) as error:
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
                post(item["repo"], pr, sha, review)
            except PostError as error:
                notify(say("review_refused", pr=pr, author=item["author"], error=error, file=item["review_file"]))
                continue
            notify(say("review_sent", pr=pr, author=item["author"]))
    save(state, keep)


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
