"""The owner's job `comments_to_me`: what people write to him goes to his corkboard, one pin per comment.

GitHub (the projects' repositories): a comment that mentions him, a comment on his PR or issue, a reply to his
review comment; not his own and not a bot's. A review comment on his PR is left to the `pr_fixes` job while that
job is on (it answers them). The tracker: its unread notifications about comments and mentions.

The first pass only sets the starting point, so turning the job on does not pin the history. The state file keeps
the time of the last pass and the tracker notifications already pinned.
"""
import json
import re
import subprocess
from pathlib import Path

TRACKER_TYPES = ("comment", "mention")


def mentions(body, me):
    return re.search(rf"(?<![\w-])@{re.escape(me)}(?![\w-])", body or "", re.IGNORECASE) is not None


def short(text, size=140):
    line = " ".join((text or "").split())
    return line if len(line) <= size else line[:size - 1] + "…"


def to_me(gh, comment, me, pr_fixes, review):
    if comment["user"]["login"].lower() == me.lower() or comment["user"].get("type") == "Bot":
        return False
    if mentions(comment.get("body"), me):
        return True
    if review:
        if comment.get("in_reply_to_id") and gh.review_comment_author(comment["in_reply_to_id"]).lower() == me.lower():
            return True
        return not pr_fixes and gh.author_of(comment["pull_request_url"]).lower() == me.lower()
    return gh.author_of(comment["issue_url"]).lower() == me.lower()


def written_to_me(gh, me, pr_fixes, since):
    """`[(comment, is_review_comment)]` written to the owner since `since`, oldest first."""
    found = [(c, False) for c in gh.issue_comments(since)] + [(c, True) for c in gh.review_comments(since)]
    return [(comment, review) for comment, review in sorted(found, key=lambda pair: (pair[0]["created_at"], pair[0]["id"]))
            if comment["created_at"] >= since and to_me(gh, comment, me, pr_fixes, review)]


def replies(gh, me, pr_fixes, since):
    """The comments written to the owner since `since` as queue detections `[{ref, payload}]`. The ref is
    `<number>@<full head SHA>#<comment id>` (a plain issue has no head: `<number>#<comment id>`); a review comment's
    id has an `r` (GitHub numbers the two kinds apart). The head is the PR's head when the comment is read."""
    found = []
    for comment, review in written_to_me(gh, me, pr_fixes, since):
        url = comment["pull_request_url" if review else "issue_url"]
        number = int(url.rsplit("/", 1)[1])
        head = gh.head_of(url)
        found.append({"ref": f"{number}{'@' + head if head else ''}#{'r' if review else ''}{comment['id']}",
                      "payload": {"number": number, "comment_id": comment["id"], "review": review,
                                  "author": comment["user"]["login"], "url": comment["html_url"],
                                  "title": gh.title_of(url), "text": short(comment.get("body")),
                                  "created_at": comment["created_at"]}})
    return found


def qualified(tracker, key):
    """A stored notification key is `<tracker>:<id>`; a plain id is one an earlier version stored for this project's tracker."""
    return key if ":" in key else f"{tracker}:{key}"


def note_of(comment_id, author, where, body, link):
    """The corkboard note of one comment to the owner; its key is the comment's id, so the job and a `comment_reply`
    entry that see the same comment make one pin."""
    return {"key": f"gh:{comment_id}", "link": link,
            "title": f"💬 {author} в «{short(where, 60)}»: {short(body)}"}


def reply_note(payload):
    """The note of a `comment_reply` entry's payload (what `replies` detected)."""
    return note_of(payload["comment_id"], payload["author"], payload["title"], payload["text"], payload["url"])


def run(tracker_events, state_path, pin, now, *, tracker):
    """One pass over the project's `tracker` (its name): the unread notifications of the tracker that are comments or
    mentions go to `pin({"key", "title", "link"})`, which puts one note on the corkboard (deduplicated by its key there).
    The comments on GitHub are not read here: the `comment_reply` entries pin them (`replies`, `reply_note`). A pin that
    fails raises `PinError` and leaves the state as it was, so the next pass tries again."""
    state_path = Path(state_path)
    state = json.loads(state_path.read_text()) if state_path.exists() else None
    if state is None:
        state = {"since": now, "seen": [f"{tracker}:{e['id']}" for e in tracker_events]}
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state))
        return []
    pinned = []
    seen = {qualified(tracker, key) for key in state["seen"]}
    for event in tracker_events:
        key = f"{tracker}:{event['id']}"
        if key in seen or event.get("isRead") or not any(t in event["type"] for t in TRACKER_TYPES):
            continue
        seen.add(key)
        data = event.get("eventData") or {}
        text = short(event.get("content") or data.get("comment") or data.get("content") or "")
        pinned.append({"key": key, "link": data.get("url"),
                       "title": f"💬 Трекер, «{short(data.get('taskTitle') or '', 60)}»" + (f": {text}" if text else "")})
    for note in pinned:
        pin(note)
    state.update(since=now, seen=sorted(seen))
    state_path.write_text(json.dumps(state))
    return pinned


class GhApi:
    """Comments of one repository through `gh api`, with the authors it looks up kept for the pass."""

    def __init__(self, repo_dir):
        self.repo_dir = repo_dir
        self._authors, self._titles, self._review, self._pulls, self._heads = {}, {}, {}, {}, {}

    def api(self, path, paginate=False):
        argv = ["gh", "api", *(["--paginate", "--jq", ".[]"] if paginate else []), path]   # one item a line
        out = subprocess.run(argv, cwd=self.repo_dir, check=True, capture_output=True, text=True).stdout
        return [json.loads(line) for line in out.splitlines() if line.strip()] if paginate else json.loads(out)

    def issue_comments(self, since):
        return self.api(f"repos/{{owner}}/{{repo}}/issues/comments?since={since}&per_page=100", paginate=True)

    def review_comments(self, since):
        return self.api(f"repos/{{owner}}/{{repo}}/pulls/comments?since={since}&per_page=100", paginate=True)

    def _issue(self, url):
        number = url.rsplit("/", 1)[1]
        if number not in self._authors:
            issue = self.api(f"repos/{{owner}}/{{repo}}/issues/{number}")
            self._authors[number], self._titles[number] = issue["user"]["login"], f"#{number} {issue['title']}"
            self._pulls[number] = "pull_request" in issue
        return number

    def author_of(self, url):
        return self._authors[self._issue(url)]

    def title_of(self, url):
        return self._titles[self._issue(url)]

    def head_of(self, url):
        """The head SHA of the pull request the comment's `issue_url` / `pull_request_url` names; None for a plain issue."""
        number = self._issue(url)
        if not self._pulls[number]:
            return None
        if number not in self._heads:
            self._heads[number] = self.api(f"repos/{{owner}}/{{repo}}/pulls/{number}")["head"]["sha"]
        return self._heads[number]

    def review_comment_author(self, cid):
        if cid not in self._review:
            self._review[cid] = self.api(f"repos/{{owner}}/{{repo}}/pulls/comments/{cid}")["user"]["login"]
        return self._review[cid]


class PinError(OSError):
    """The corkboard did not take a note: its command failed."""


def corkboard_pin(note):
    """Puts `note` on the corkboard; the corkboard drops a second note with the same key. A command that fails raises
    `PinError` with what it said."""
    argv = ["hermes", "corkboard", "add", note["title"], "--dedupe-key", "harness:comment:" + note["key"]]
    if note.get("link"):
        argv[4:4] = ["--link", note["link"]]
    done = subprocess.run(argv, check=False, capture_output=True, timeout=60)
    if done.returncode:
        said = (done.stderr or b"").decode(errors="replace").strip()
        raise PinError(f"hermes corkboard add exited {done.returncode}: {said or 'no message'}")
