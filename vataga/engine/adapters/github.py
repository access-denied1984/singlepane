"""The engine's `Tracker` and `CodeHost` on GitHub: tasks are issues (status is one `status/<name>` label), PRs and
checks come from the REST API. Every read asks GitHub now; every write first looks whether it is already done.

The transport and its failure classes are those of the issue tracker client (`adapters/github/issues_transport.py`);
a failure is a `GitHubError` carrying its `reason` and whether it may have written (`write`).
"""
import re
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from ...adapters.github.issues_client import gh_token, repo_slug
from ...adapters.github.issues_transport import GitHubError, Stats, Transport
from ...ports.tracker import close_reason
from ..ports import Comment, Epic, IncompleteRead, Mention, Pr, QueueEntry, StaleHead, Task, Thread, host_methods

FAILED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
PASSED = {"success", "neutral", "skipped"}
THREADS_PAGE = 50           # review threads per GraphQL page
COMMENTS_PAGE = 50          # comments of one thread per GraphQL page
REVIEW_EVENTS = ("APPROVE", "REQUEST_CHANGES", "COMMENT")
MENTION_KINDS = {"issue": "issues", "review": "pulls"}      # where -> the REST collection of its comments
PAGE_OF_BLOCKERS = 30       # GitHub's default page; a full page may hide more, so it is not trusted


def fetch_of():
    """The network call of the transport (None: the real one); tests replace this."""
    return None


STATS = Stats()            # what every transport of this process asked: `GET /health` and the daemon's rate reserve read it
clock = time.monotonic     # tests replace this


def token_of(path):
    return gh_token(path)


def statuses_of(settings, repository):
    """`{event: status}` of `[repositories.<name>.statuses]`."""
    prefix = f"repositories.{repository}.statuses."
    return {path[len(prefix):]: value for path, (value, _) in settings.values.items() if path.startswith(prefix)}


def slug_of(settings, repository):
    """`owner/name` of a repository: its `tracker = "github:owner/name"`, else its name when that is one, else the
    GitHub repository of its `path`."""
    tracker = settings.value(f"repositories.{repository}.tracker", "")
    if tracker.startswith("github:"):
        return tracker[len("github:"):]
    if "/" in repository:
        return repository
    path = settings.value(f"repositories.{repository}.path")
    if path:
        return repo_slug(Path(path).expanduser())
    raise GitHubError(f"engine: repository {repository!r} has no GitHub repository: set repositories.{repository}.tracker "
                      f"= \"github:owner/name\" or its path", reason="invalid")


def connect(settings, repository):
    """The tracker and the code host of `repository`, over one transport."""
    http = transport_of(settings, repository)
    slug = slug_of(settings, repository)
    prefix = settings.repository_value(repository, "status_prefix")
    method = settings.repository_value(repository, "merge_method")
    return GitHubTracker(slug, http, statuses_of(settings, repository), prefix), GitHubCodeHost(slug, http, method)


def connect_host(settings, repository):
    """The code host alone of `repository` (its tracker is not GitHub's)."""
    return GitHubCodeHost(slug_of(settings, repository), transport_of(settings, repository),
                          settings.repository_value(repository, "merge_method"))


def transport_of(settings, repository):
    path = settings.value(f"repositories.{repository}.path", ".")
    token_file = settings.value(f"repositories.{repository}.token_file")
    token = (lambda: Path(token_file).expanduser().read_text().strip()) if token_file else kept(
        lambda: token_of(path), settings.value("daemon.token_lifetime", 300))
    return Transport(token, fetch_of(), cache_entries=settings.value("daemon.http_cache_entries", 2000), stats=STATS)


def kept(ask, lifetime):
    """`ask` (a process each time) remembered for `lifetime` seconds."""
    held = []

    def token():
        if not held or clock() - held[0] >= lifetime:
            held[:] = [clock(), ask()]
        return held[1]
    return token


def task_of(row, number, prefix):
    if not isinstance(row, dict) or row.get("number") != number or "pull_request" in row \
            or row.get("state") not in ("open", "closed") or not isinstance(row.get("labels"), list):
        raise GitHubError(f"GitHub: #{number} is not an issue with the fields a task needs", 404, "missing")
    names = [label["name"] for label in row["labels"] if label["name"].startswith(prefix)]
    status = names[0][len(prefix):] if len(names) == 1 and row["state"] == "open" else None
    return Task(number, row.get("title") or "", row["state"], status, row.get("html_url") or "", row.get("body") or "",
                row.get("updated_at") or "", tuple(label["name"] for label in row["labels"]), row.get("created_at") or "",
                *counts_of(row))


def counts_of(row):
    """`(open_blockers, blockers_total, subtasks)` of a REST issue row; None for a summary the row lacks."""
    def count(summary, key):
        value = (row.get(summary) or {}).get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    return count("issue_dependencies_summary", "blocked_by"), count("issue_dependencies_summary", "total_blocked_by"), count("sub_issues_summary", "total")


def is_bot(row):
    user = row.get("user") or {}
    return user.get("type") == "Bot" or (user.get("login") or "").endswith("[bot]")


def names(body, login):
    """Whether `body` mentions `@login` as a whole name (not `@login-x`, not `me@login`)."""
    return re.search(rf"(?<![\w-])@{re.escape(login)}(?![\w-])", body or "", re.IGNORECASE) is not None


def mention_of(where, row):
    """The `Mention` of a REST comment row of an issue or PR (`issue`) or of a PR diff (`review`); None for a row without its fields."""
    link = row.get("issue_url") if where == "issue" else row.get("pull_request_url")
    number = (link or "").rpartition("/")[2]
    if not isinstance(row.get("id"), int) or not number.isdigit():
        return None
    return Mention(f"{where}-{row['id']}", where, int(number), (row.get("user") or {}).get("login") or "ghost", row.get("body") or "",
                   row.get("html_url") or "", row.get("updated_at") or "")


def epic_of_task(task):
    """The epic an issue with sub-issues is: its id is the number as text."""
    return Epic(str(task.number), task.title, task.state, task.status, task.url, task.body, task.updated, task.labels)


class Listed:
    """What the last list read of a port showed, `{key: value}`; `from_lists()` is the window in which the port answers a single read from it
    (a poll's reads of the facts: the lists were read a moment before), and clears it at the end of the window."""

    def __init__(self):
        self.rows, self.serving = {}, False

    @contextmanager
    def window(self):
        self.serving = True
        try:
            yield
        finally:
            self.serving = False
            self.rows = {}

    def get(self, key):
        return self.rows.get(key) if self.serving else None


class GitHubTracker:
    def __init__(self, repo, http, statuses, prefix):
        self.repo, self.http, self.statuses, self.prefix = repo, http, statuses, prefix
        self.listed = Listed()

    def from_lists(self):
        return self.listed.window()

    def _issue(self, number):
        return self.http.get(f"/repos/{self.repo}/issues/{number}")

    def task(self, number):
        return self.listed.get(number) or task_of(self._issue(number), number, self.prefix)

    def queue(self):
        status = self._status("queue")
        rows = self.http.pages(f"/repos/{self.repo}/issues", {"state": "open", "labels": self.prefix + status})
        found = [task_of(row, row["number"], self.prefix) for row in rows if "pull_request" not in row]
        self.listed.rows = {task.number: task for task in found}
        return [QueueEntry("epic", epic=epic_of_task(task)) if self._is_epic(task) else QueueEntry("task", task=task) for task in found]

    def _is_epic(self, task):
        """From the row's sub-issue count; a row without one asks for the members."""
        return task.subtasks > 0 if task.subtasks is not None else bool(self.epic_tasks(str(task.number)))

    def blockers(self, number):
        rows = self.http.get(f"/repos/{self.repo}/issues/{number}/dependencies/blocked_by")
        if not isinstance(rows, list) or len(rows) >= PAGE_OF_BLOCKERS:
            raise GitHubError(f"GitHub: the blockers of #{number} are incomplete; the read is not trusted")
        for row in rows:
            if row.get("state") == "open" and row.get("repository_url") and not row["repository_url"].endswith(f"/repos/{self.repo}"):
                raise GitHubError(f"GitHub: a blocker of #{number} (#{row.get('number')}) is in another repository")
        return [row["number"] for row in rows if row.get("state") == "open"]

    def add_blocker(self, number, blocker):
        """`blocker` blocks `number`. An edge on the list (an open or a closed blocker) is there already; a new one is
        posted by the blocker's id and read back."""
        path = f"/repos/{self.repo}/issues/{number}/dependencies/blocked_by"
        if blocker in self._edges(path, number):
            return False
        self.http.send("POST", path, {"issue_id": self._issue(blocker)["id"]})
        if blocker not in self._edges(path, number):
            raise GitHubError(f"GitHub: #{blocker} as a blocker of #{number} was accepted but is not there", reason="invalid")
        return True

    def blocking(self, number):
        return [row["number"] for row in self.http.pages(f"/repos/{self.repo}/issues/{number}/dependencies/blocking") if row.get("state") == "open"]

    def _edges(self, path, number):
        rows = self.http.get(path)
        if not isinstance(rows, list) or len(rows) >= PAGE_OF_BLOCKERS:
            raise GitHubError(f"GitHub: the blockers of #{number} are incomplete; the read is not trusted")
        return {row["number"] for row in rows}

    def close(self, number, reason):
        close_reason(reason)
        if self._issue(number)["state"] == "closed":
            return False
        row, _ = self.http.send("PATCH", f"/repos/{self.repo}/issues/{number}", {"state": "closed", "state_reason": reason})
        if (row or {}).get("state") != "closed":
            raise GitHubError(f"GitHub: #{number} was asked to close but is not closed", reason="invalid")
        return True

    def open_labelled(self, label):
        """The open issues (no PRs) that carry `label`, all pages."""
        rows = self.http.pages(f"/repos/{self.repo}/issues", {"state": "open", "labels": label})
        return [task_of(row, row["number"], self.prefix) for row in rows if "pull_request" not in row]

    def comment(self, number, text):
        """`text` as a comment of the issue; the id of the comment the answer holds (it must hold the text)."""
        row, _ = self.http.send("POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": text})
        if not isinstance(row, dict) or row.get("body") != text or not isinstance(row.get("id"), int):
            raise GitHubError(f"GitHub: the comment on #{number} was accepted but is not there", reason="invalid")
        return row["id"]

    def closing_reference(self, number):
        return f"Closes #{number}"

    def _members(self, number):
        return self.http.pages(f"/repos/{self.repo}/issues/{number}/sub_issues")

    def epic(self, id):
        number = int(id)
        return epic_of_task(self.task(number))

    def set_epic_status(self, id, event):
        return self.set_status(int(id), event)

    def close_epic(self, id, reason):
        return self.close(int(id), reason)

    def epic_tasks(self, id):
        return [row["number"] for row in self._members(int(id))]

    def epic_members(self, id):
        return [task_of(row, row.get("number"), self.prefix) for row in self._members(int(id)) if "pull_request" not in row]

    def epic_of(self, number):
        owner, name = self.repo.split("/", 1)
        data = self.http.graphql(PARENT, {"owner": owner, "name": name, "number": number})
        issue = (data.get("repository") or {}).get("issue")
        if not isinstance(issue, dict):
            raise GitHubError(f"GitHub: #{number} is not readable; its epic is unknown", reason="invalid")
        parent = issue.get("parent")
        return str(parent["number"]) if parent else None

    def split(self, number, tasks):
        """The tasks as sub-issues of `number`; a sub-issue with the title of one is taken as made already."""
        have = {row.get("title"): row["number"] for row in self._members(number)}
        made = []
        for task in tasks:
            if task["title"] not in have:
                row, _ = self.http.send("POST", f"/repos/{self.repo}/issues", {"title": task["title"], "body": task.get("body", "")})
                self.http.send("POST", f"/repos/{self.repo}/issues/{number}/sub_issues", {"sub_issue_id": row["id"]})
                have[task["title"]] = row["number"]
            made.append(have[task["title"]])
        return made

    def create_task(self, title, body, labels=()):
        row, _ = self.http.send("POST", f"/repos/{self.repo}/issues", {"title": title, "body": body, **({"labels": list(labels)} if labels else {})})
        return row["number"]

    def attach(self, parent, child):
        """`child` as a sub-issue of `parent`; False when it is one. Matched by id: a sub-issue of another repository may have its number."""
        wanted = self._issue(child)["id"]
        if wanted in {row["id"] for row in self._members(parent)}:
            return False
        self.http.send("POST", f"/repos/{self.repo}/issues/{parent}/sub_issues", {"sub_issue_id": wanted})
        return True

    def _me(self):
        login = (self.http.get("/user") or {}).get("login")
        if not login:
            raise GitHubError("GitHub: /user has no login", reason="invalid")
        return login

    def find_marked(self, marker):
        """The numbers of the issues (open or closed, no PR) created by the engine's account whose body holds `marker`."""
        rows = self.http.pages(f"/repos/{self.repo}/issues", {"creator": self._me(), "state": "all"})
        return [row["number"] for row in rows if "pull_request" not in row and marker in (row.get("body") or "")]

    def mentions(self, me, since):
        """The comments (of issues and PRs, then of PR diffs) changed since `since` that name `@me`, not mine and not a bot's."""
        found = []
        for where, collection in MENTION_KINDS.items():
            query = {"since": since} if since else None
            for row in self.http.pages(f"/repos/{self.repo}/{collection}/comments", query):
                if (mention := mention_of(where, row)) and mention.author.lower() != me.lower() and names(row["body"], me) and not is_bot(row):
                    found.append(mention)
        return found

    def mention(self, id):
        """The mention `id` (`issue-<n>` | `review-<n>`) now; None when its comment was deleted; a failed read is an error."""
        where, _, number = id.partition("-")
        if where not in MENTION_KINDS or not number.isdigit():
            raise ValueError(f"{id!r} is not a mention id (issue-<n> or review-<n>)")
        try:
            row = self.http.get(f"/repos/{self.repo}/{MENTION_KINDS[where]}/comments/{number}")
        except GitHubError as error:
            if error.reason == "missing":
                return None
            raise
        mention = mention_of(where, row)
        if mention is None:
            raise GitHubError(f"GitHub: comment {id} has not the fields a mention needs", reason="invalid")
        return mention

    def _status(self, event):
        if event not in self.statuses:
            raise GitHubError(f"engine: no status for the event {event!r}: set repositories.<name>.statuses.{event}",
                              reason="invalid")
        return self.statuses[event]

    def set_status(self, number, event):
        status = self._status(event)
        wanted = self.prefix + status
        have = [label["name"] for label in self._issue(number)["labels"] if label["name"].startswith(self.prefix)]
        if have == [wanted]:
            return False
        base = f"/repos/{self.repo}/issues/{number}/labels"
        for name in have:
            if name != wanted:
                self.http.send("DELETE", f"{base}/{urllib.parse.quote(name, safe='')}")
        if wanted not in have:
            self.http.send("POST", base, {"labels": [wanted]})
        return True


THREADS = """query($owner:String!,$name:String!,$pr:Int!,$first:Int!,$after:String,$comments:Int!){
repository(owner:$owner,name:$name){pullRequest(number:$pr){
reviewThreads(first:$first,after:$after){pageInfo{hasNextPage endCursor}
nodes{id isResolved path line comments(first:$comments){pageInfo{hasNextPage endCursor}
nodes{databaseId author{login __typename} body updatedAt}}}}}}}"""
MORE_COMMENTS = """query($thread:ID!,$after:String,$comments:Int!){
node(id:$thread){... on PullRequestReviewThread{comments(first:$comments,after:$after){pageInfo{hasNextPage endCursor}
nodes{databaseId author{login __typename} body updatedAt}}}}}"""


PARENT = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){issue(number:$number){parent{number}}}}"""
RESOLVE = """mutation($threadId:ID!){resolveReviewThread(input:{threadId:$threadId}){thread{id isResolved}}}"""


def pr_of(row):
    merged = bool(row.get("merged") or row.get("merged_at"))
    head = row["head"]
    return Pr(row["number"], "merged" if merged else row["state"], head["sha"], row["base"]["ref"],
              head.get("ref") or "", row.get("html_url") or "", row.get("title") or "",
              (row.get("user") or {}).get("login") or "", bool(row.get("draft")),
              (head.get("repo") or {}).get("full_name") or "", row.get("updated_at") or "",
              tuple(r["login"] for r in row.get("requested_reviewers") or ()),
              (row.get("merge_commit_sha") or "") if merged else "", row.get("commits") or 0)


def comment_of(id, login, kind, body, updated):
    login = login or "ghost"        # an account that was deleted
    return Comment(str(id), login, body or "", updated or "", kind == "Bot" or login.endswith("[bot]"))


def graphql_comment(node):
    author = node.get("author") or {}
    return comment_of(node["databaseId"], author.get("login"), author.get("__typename"), node.get("body"), node.get("updatedAt"))


def by_age(comments):
    return tuple(sorted(comments, key=lambda comment: int(comment.id)))


def checked(draft):
    """The inline comments of a review draft; `ValueError` naming what is wrong when the draft is not postable."""
    if not isinstance(draft, dict) or draft.get("event") not in REVIEW_EVENTS:
        raise ValueError(f"a review draft needs an event of {', '.join(REVIEW_EVENTS)}")
    if not isinstance(draft.get("body", ""), str):
        raise ValueError("a review draft's body is text")
    comments = draft.get("comments") or []
    for comment in comments:
        if not isinstance(comment, dict) or not isinstance(comment.get("path"), str) or not comment["path"] \
                or not isinstance(comment.get("body"), str) or type(comment.get("line")) is not int or comment["line"] < 1:
            raise ValueError("an inline comment of a review needs a path, a body and a line of 1 or more")
    return comments


class GitHubCodeHost:
    def __init__(self, repo, http, merge_method):
        self.repo, self.http, self.merge_method = repo, http, merge_method
        self.listed = Listed()

    def from_lists(self):
        return self.listed.window()

    def supports(self):
        return frozenset(host_methods())

    def pr_for_branch(self, branch):
        """The PR of `branch`: the open one, else a merged one, else the latest closed one; None when there is none.
        In a poll's window (`from_lists`) the open one the list of open PRs showed is taken from it; a branch it does not show is asked."""
        if (listed := self.listed.get(branch)) is not None:
            return listed
        owner = self.repo.split("/", 1)[0]
        rows = self.http.pages(f"/repos/{self.repo}/pulls", {"head": f"{owner}:{branch}", "state": "all"})
        found = sorted((pr_of(row) for row in rows), key=lambda pr: pr.number, reverse=True)
        for state in ("open", "merged", "closed"):
            for pr in found:
                if pr.state == state:
                    return pr
        return None

    def _pr(self, number):
        return pr_of(self.http.get(f"/repos/{self.repo}/pulls/{number}"))

    def me(self):
        login = (self.http.get("/user") or {}).get("login")
        if not login:
            raise GitHubError("GitHub: /user has no login", reason="invalid")
        return login

    def pr(self, number):
        return self._pr(number)

    def open_prs(self):
        found = [pr_of(row) for row in self.http.pages(f"/repos/{self.repo}/pulls", {"state": "open"})]
        self.listed.rows = {pr.branch: pr for pr in sorted(found, key=lambda pr: pr.number, reverse=True) if pr.state == "open" and pr.head_repo == self.repo}
        return found

    def threads(self, pr):
        """Every review thread of the PR with all its comments, plus the PR's general comments as the thread
        `conversation`; comments oldest first. Any page that cannot be read makes the whole read `IncompleteRead`."""
        try:
            found = self._review_threads(pr)
            rows = self.http.pages(f"/repos/{self.repo}/issues/{pr}/comments")
            general = [comment_of(row["id"], (row.get("user") or {}).get("login"), (row.get("user") or {}).get("type"),
                                  row.get("body"), row.get("updated_at")) for row in rows]
        except (GitHubError, KeyError, TypeError, ValueError) as error:
            raise IncompleteRead(f"threads of PR #{pr} are incomplete: {error}") from error
        if general:
            found.append(Thread("conversation", None, None, False, by_age(general)))
        return found

    def _review_threads(self, pr):
        owner, name = self.repo.split("/", 1)
        found, after, seen = [], None, set()
        while True:
            data = self.http.graphql(THREADS, {"owner": owner, "name": name, "pr": pr, "first": THREADS_PAGE,
                                               "after": after, "comments": COMMENTS_PAGE})
            page = ((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads")
            if page is None:
                raise IncompleteRead(f"PR #{pr} has no review threads to read")
            for node in page["nodes"]:
                comments = [graphql_comment(c) for c in node["comments"]["nodes"]]
                more = node["comments"]["pageInfo"]
                while more["hasNextPage"]:
                    more_data = self.http.graphql(MORE_COMMENTS, {"thread": node["id"], "after": more["endCursor"],
                                                                  "comments": COMMENTS_PAGE})
                    chunk = (more_data.get("node") or {}).get("comments")
                    if chunk is None:
                        raise IncompleteRead(f"thread {node['id']} cannot be read further")
                    comments += [graphql_comment(c) for c in chunk["nodes"]]
                    self._advanced(chunk["pageInfo"], more["endCursor"])
                    more = chunk["pageInfo"]
                if node["id"] not in seen:
                    seen.add(node["id"])
                    found.append(Thread(node["id"], node.get("path"), node.get("line"), bool(node["isResolved"]), by_age(comments)))
            info = page["pageInfo"]
            if not info["hasNextPage"]:
                return found
            after = self._advanced(info, after)

    def _thread(self, pr, thread_id):
        found = [thread for thread in self.threads(pr) if thread.id == thread_id]
        if not found:
            raise ValueError(f"PR #{pr} has no thread {thread_id!r}")
        return found[0]

    def _marked(self, thread, marker, me):
        """The id of my comment in `thread` that holds `marker`, else None."""
        for comment in thread.comments:
            if comment.author == me and marker in comment.body:
                return comment.id
        return None

    def reply(self, pr, thread_id, body, marker):
        """The id of my reply holding `marker` in the thread: the one already there, else a new post of `body` with the marker
        as its last line. A post that may have gone through is looked for by its marker before it is given up."""
        thread = self._thread(pr, thread_id)
        me = self.me()
        found = self._marked(thread, marker, me)
        if found:
            return found
        text = body if marker in body else f"{body}\n\n{marker}"
        if thread.id == "conversation":
            path, payload = f"/repos/{self.repo}/issues/{pr}/comments", {"body": text}
        else:
            path, payload = f"/repos/{self.repo}/pulls/{pr}/comments/{thread.comments[0].id}/replies", {"body": text}
        try:
            row, _ = self.http.send("POST", path, payload)
        except GitHubError as error:
            if error.write == "none":
                raise
            found = self._marked(self._thread(pr, thread_id), marker, me)
            if found:
                return found
            raise
        return str(row["id"])

    def resolve(self, pr, thread_id):
        if thread_id == "conversation":
            raise ValueError("the conversation of a PR is not a thread that can be resolved")
        if self._thread(pr, thread_id).resolved:
            return False
        self.http.graphql(RESOLVE, {"threadId": thread_id}, write=True)
        return True

    @staticmethod
    def _advanced(info, before):
        """The cursor of the next page; a page that says there is more but gives no new cursor is an incomplete read."""
        cursor = info.get("endCursor")
        if info["hasNextPage"] and (not cursor or cursor == before):
            raise IncompleteRead("a page says there is more but gives no new cursor")
        return cursor

    def reviews_by(self, pr, me):
        """My reviews of the PR, every page: `[{id, commit, body, state}]`."""
        rows = self.http.pages(f"/repos/{self.repo}/pulls/{pr}/reviews")
        return [{"id": row["id"], "commit": row.get("commit_id") or "", "body": row.get("body") or "", "state": row.get("state") or ""}
                for row in rows if (row.get("user") or {}).get("login") == me]

    def post_review(self, pr, head, draft, marker):
        """Post `draft` as a review of `head`; my review that holds `marker` is returned instead of posting a second one.
        An invalid draft is a `ValueError` before any call."""
        comments = checked(draft)
        for review in self.reviews_by(pr, self.me()):
            if marker in review["body"]:
                return str(review["id"])
        body = f"{draft.get('body') or ''}\n\n{marker}".strip()
        row, _ = self.http.send("POST", f"/repos/{self.repo}/pulls/{pr}/reviews",
                                {"commit_id": head, "event": draft["event"], "body": body,
                                 "comments": [{"path": c["path"], "line": c["line"], "side": "RIGHT", "body": c["body"]} for c in comments]})
        return str(row["id"])

    def retarget(self, pr, base):
        if self._pr(pr).base == base:
            return False
        self.http.send("PATCH", f"/repos/{self.repo}/pulls/{pr}", {"base": base})
        return True

    def edit_pr(self, pr, body):
        row = self.http.get(f"/repos/{self.repo}/pulls/{pr}")
        if (row.get("body") or "") == body:
            return False
        self.http.send("PATCH", f"/repos/{self.repo}/pulls/{pr}", {"body": body})
        return True

    def open_pr(self, branch, base, title, body):
        existing = self.pr_for_branch(branch)
        if existing and existing.state == "open":
            return existing
        try:
            row, _ = self.http.send("POST", f"/repos/{self.repo}/pulls",
                                    {"title": title, "body": body, "head": branch, "base": base})
        except GitHubError as error:
            if error.write == "none" and error.reason != "invalid":
                raise
            again = self.pr_for_branch(branch)      # a create that may have gone through (or "already exists")
            if again and again.state == "open":
                return again
            raise
        return pr_of(row)

    def merge(self, pr, head):
        now = self._pr(pr)
        if now.head != head:
            raise StaleHead(f"PR #{pr} is at {now.head[:12]}, not at {head[:12]}: not merged")
        if now.state == "merged":
            return False
        if now.state != "open":
            raise GitHubError(f"GitHub: PR #{pr} is closed without a merge", reason="conflict")
        try:
            self.http.send("PUT", f"/repos/{self.repo}/pulls/{pr}/merge", {"sha": head, "merge_method": self.merge_method})
        except GitHubError as error:
            if error.status == 409:
                raise StaleHead(f"PR #{pr}: GitHub refused the merge, the head is not {head[:12]} any more") from None
            if error.write == "unknown" and self._pr(pr).state == "merged":
                return True
            raise
        return True

    def first_parents(self, sha, count):
        """The first parents of `sha`, one after the other, `count` of them at most (one read of the host's history each; `sha` itself is not in the list):
        what the engine checks a merge commit against, with nothing fetched. Fewer when a commit has no parent."""
        found = []
        for _ in range(count):
            row = self.http.get(f"/repos/{self.repo}/commits/{sha}")
            parents = row.get("parents") if isinstance(row, dict) else None
            if not isinstance(parents, list):
                raise GitHubError(f"GitHub: the commit {sha} has no parents list; the read is not trusted")
            if not parents:
                break
            sha = parents[0]["sha"]
            found.append(sha)
        return found

    def checks(self, head):
        """`passed` | `failed` | `pending` | `none` for the commit `head`: check runs and the combined commit status."""
        base = f"/repos/{self.repo}/commits/{head}"
        runs = self.http.get(f"{base}/check-runs", {"per_page": 100})
        status = self.http.get(f"{base}/status")
        if not isinstance(runs, dict) or not isinstance(runs.get("check_runs"), list) or not isinstance(status, dict):
            raise GitHubError("GitHub: the checks answer is incomplete; the read is not trusted")
        rows = runs["check_runs"]
        states = [(row.get("status"), row.get("conclusion")) for row in rows]
        counted = status.get("total_count") or 0
        if not states and not counted:
            return "none"
        if any(c in FAILED for s, c in states) or (counted and status.get("state") in ("failure", "error")):
            return "failed"
        if len(rows) < (runs.get("total_count") or 0) or any(s != "completed" for s, _ in states) \
                or any(c not in PASSED for _, c in states) or (counted and status.get("state") == "pending"):
            return "pending"
        return "passed"

    def branch_head(self, branch):
        try:
            row = self.http.get(f"/repos/{self.repo}/branches/{urllib.parse.quote(branch, safe='/')}")
        except GitHubError as error:
            if error.reason == "missing":
                return None
            raise
        return row["commit"]["sha"]

    def default_branch(self):
        return self.http.get(f"/repos/{self.repo}")["default_branch"]
