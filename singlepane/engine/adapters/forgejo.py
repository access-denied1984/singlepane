"""The engine's `Tracker` on Forgejo: tasks are issues (a status is one `<status_prefix><name>` label), an epic is an issue
that other issues name as their parent by a body line (`forgejo.parent_line`, shipped `Part of #{number}`), and the edge
"parent depends on child" is kept next to the line. Every read asks Forgejo now; every write first looks whether it is
already done, so a call that was cut off is completed by the next one.

The transport is GitHub's (`adapters/github/issues_transport.py`: conditional GETs, `Link` paging, error classes) with
Forgejo's authorization header and its page-size key; a list read is complete or raises `IncompleteRead`.
"""
import re
import time
import urllib.parse
from pathlib import Path

from ...adapters.github.issues_transport import GitHubError
from ...adapters.github.issues_transport import Transport as BaseTransport
from ...ports.tracker import TrackerError, close_reason
from ..ports import Comment, Epic, IncompleteRead, Mention, Pr, QueueEntry, StaleHead, Task, Thread
from .github import Listed, by_age, checked, names, statuses_of

PAGE_SIZE = 50              # Forgejo's largest page
MERGE_TRIES = 5             # a merge Forgejo answers 405 "try again later" (it is still checking the PR) is asked this many times
MERGE_PAUSE = 2             # seconds between those
DO = {"merge": "merge", "squash": "squash", "rebase": "rebase"}        # the engine's merge_method -> Forgejo's `Do`
REVIEW_EVENTS = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "REQUEST_CHANGES", "COMMENT": "COMMENT"}      # a review draft's event -> Forgejo's
CHECK_STATES = {"success": "passed", "pending": "pending", "failure": "failed", "error": "failed", "warning": "failed"}     # a warning is no pass
HOST_METHODS = frozenset({"pr_for_branch", "open_pr", "pr", "open_prs", "edit_pr", "retarget", "merge", "checks", "branch_head", "default_branch",
                          "me", "first_parents", "threads", "reviews_by", "post_review", "reply"})      # `resolve` is not here: Forgejo has no way to resolve a comment


class Transport(BaseTransport):
    page_key = "limit"

    def __init__(self, token, fetch=None, api="", size=PAGE_SIZE, **options):
        super().__init__(token, fetch, api, size, **options)

    def request_headers(self):
        return {"Authorization": f"token {self.token()}", "Accept": "application/json", "Content-Type": "application/json",
                "User-Agent": "singlepane"}


def fetch_of():
    """The network call of the transport (None: the real one); tests replace this."""
    return None


def slug_of(settings, repository):
    """`owner/name`: the repository's `tracker = "forgejo:owner/name"`."""
    tracker = settings.value(f"repositories.{repository}.tracker", "")
    slug = tracker[len("forgejo:"):] if tracker.startswith("forgejo:") else ""
    if not re.fullmatch(r"[^/\s]+/[^/\s]+", slug):
        raise TrackerError(f"engine: repository {repository!r} has no Forgejo repository: set repositories.{repository}.tracker "
                           f"= \"forgejo:owner/name\"")
    return slug


def transport_of(settings, repository, what="tracker"):
    """The transport to the Forgejo at the repository's `host_url`, with the token in its `token_file`."""
    host = settings.value(f"repositories.{repository}.host_url", "").rstrip("/")
    token_file = settings.value(f"repositories.{repository}.token_file")
    if not host or not token_file:
        raise TrackerError(f"engine: repositories.{repository} needs host_url and token_file (machine layer) for a Forgejo {what}")
    return Transport(lambda: Path(token_file).expanduser().read_text().strip(), fetch_of(), host + "/api/v1",
                     cache_entries=settings.value("daemon.http_cache_entries", 2000))


def connect_tracker(settings, repository):
    """The `Tracker` of `repository` on the Forgejo at its `host_url`, read with the token in its `token_file`."""
    http = transport_of(settings, repository, "tracker")
    return ForgejoTracker(slug_of(settings, repository), http, statuses_of(settings, repository),
                          settings.repository_value(repository, "status_prefix"), settings.repository_value(repository, "forgejo.parent_line"))


def line_pattern(template):
    """The regex of a whole body line made by `template` (`{number}` is the parent's number)."""
    return re.compile(re.escape(template).replace(re.escape("{number}"), r"(?P<number>[0-9]+)"))


def parent_of(body, template):
    """The number the first line of `body` that is exactly the parent line names; None when it has none."""
    pattern = line_pattern(template)
    for line in (body or "").splitlines():
        if found := pattern.fullmatch(line.strip()):
            return int(found.group("number"))
    return None


def task_of(row, prefix):
    if not isinstance(row, dict) or not isinstance(row.get("number"), int) or "pull_request" in row and row["pull_request"] \
            or row.get("state") not in ("open", "closed") or not isinstance(row.get("labels"), list):
        raise GitHubError(f"Forgejo: {row.get('number') if isinstance(row, dict) else row!r} is not an issue with the fields a task needs", 404, "missing")
    labels = [label["name"] for label in row["labels"] if label["name"].startswith(prefix)]
    status = labels[0][len(prefix):] if len(labels) == 1 and row["state"] == "open" else None
    return Task(row["number"], row.get("title") or "", row["state"], status, row.get("html_url") or "", row.get("body") or "",
                row.get("updated_at") or "", tuple(label["name"] for label in row["labels"]), row.get("created_at") or "")


def epic_of_task(task):
    return Epic(str(task.number), task.title, task.state, task.status, task.url, task.body, task.updated, task.labels)


def mention_of(row):
    number = (row.get("issue_url") or "").rpartition("/")[2]
    if not isinstance(row.get("id"), int) or not number.isdigit():
        return None
    return Mention(f"issue-{row['id']}", "issue", int(number), (row.get("user") or {}).get("login") or "ghost", row.get("body") or "",
                   row.get("html_url") or "", row.get("updated_at") or "")


class ForgejoTracker:
    def __init__(self, repo, http, statuses, prefix, line):
        self.repo, self.http, self.statuses, self.prefix, self.line = repo, http, statuses, prefix, line

    def _path(self, tail):
        return f"/repos/{self.repo}{tail}"

    def _issue(self, number):
        return self.http.get(self._path(f"/issues/{number}"))

    def _list(self, tail, query=None):
        return self.http.pages(self._path(tail), query, incomplete=IncompleteRead)

    def _parent(self, row):
        return parent_of(row.get("body"), self.line)

    def _all(self):
        """Every issue of the repository, open or closed (PRs left out by the server)."""
        return self._list("/issues", {"state": "all", "type": "issues"})

    def _line_for(self, number):
        return self.line.format(number=number)

    def task(self, number):
        return task_of(self._issue(number), self.prefix)

    def _status(self, event):
        if event not in self.statuses:
            raise GitHubError(f"engine: no status is set for the event {event!r}: set repositories.<name>.statuses.{event}", reason="invalid")
        return self.statuses[event]

    def queue(self):
        rows = self._list("/issues", {"state": "open", "labels": self.prefix + self._status("queue"), "type": "issues"})
        parents = {parent for row in self._all() if (parent := self._parent(row)) is not None}
        found = [task_of(row, self.prefix) for row in rows]
        return [QueueEntry("epic", epic=epic_of_task(task)) if task.number in parents else QueueEntry("task", task=task) for task in found]

    def blockers(self, number):
        blocking = []
        for row in self._list(f"/issues/{number}/dependencies"):
            if row.get("state") != "open" or self._parent(row) == number:
                continue            # a closed one no longer blocks; a child is the edge "parent depends on child"
            if (row.get("repository") or {}).get("full_name", self.repo) != self.repo:
                raise GitHubError(f"Forgejo: a blocker of #{number} (#{row.get('number')}) is in another repository")
            blocking.append(row["number"])
        return blocking

    def add_blocker(self, number, blocker):
        """`number` depends on `blocker`; False when it does already. The write is read back."""
        if blocker in {row["number"] for row in self._list(f"/issues/{number}/dependencies")}:
            return False
        owner, name = self.repo.split("/", 1)
        self.http.send("POST", self._path(f"/issues/{number}/dependencies"), {"owner": owner, "repo": name, "index": blocker})
        if blocker not in {row["number"] for row in self._list(f"/issues/{number}/dependencies")}:
            raise TrackerError(f"Forgejo: the dependency of #{number} on #{blocker} was accepted but is not there")
        return True

    def blocking(self, number):
        parent = self._parent(self._issue(number))      # "the parent depends on its child" is an edge of the child's `blocks`, not a block
        return [row["number"] for row in self._list(f"/issues/{number}/blocks") if row.get("state") == "open" and row["number"] != parent]

    def close(self, number, reason):
        close_reason(reason)
        if self._issue(number)["state"] == "closed":
            return False
        row, _ = self.http.send("PATCH", self._path(f"/issues/{number}"), {"state": "closed"})
        if (row or {}).get("state") != "closed":
            raise TrackerError(f"Forgejo: #{number} was asked to close but is not closed")
        return True

    def open_labelled(self, label):
        """The open issues (no PRs) that carry `label`, all pages."""
        return [task_of(row, self.prefix) for row in self._list("/issues", {"state": "open", "labels": label, "type": "issues"})
                if not row.get("pull_request")]

    def comment(self, number, text):
        """`text` as a comment of the issue; the id of the comment the answer holds (it must hold the text)."""
        row, _ = self.http.send("POST", self._path(f"/issues/{number}/comments"), {"body": text})
        if not isinstance(row, dict) or row.get("body") != text or not isinstance(row.get("id"), int):
            raise TrackerError(f"Forgejo: the comment on #{number} was accepted but is not there")
        return row["id"]

    def closing_reference(self, number):
        return f"Closes #{number}"

    def epic(self, id):
        return epic_of_task(self.task(int(id)))

    def epic_tasks(self, id):
        return [row["number"] for row in self._all() if self._parent(row) == int(id)]

    def epic_members(self, id):
        return [task_of(row, self.prefix) for row in self._all() if self._parent(row) == int(id)]

    def epic_of(self, number):
        parent = self._parent(self._issue(number))
        return None if parent is None else str(parent)

    def set_epic_status(self, id, event):
        return self.set_status(int(id), event)

    def close_epic(self, id, reason):
        return self.close(int(id), reason)

    def set_status(self, number, event):
        wanted = self.prefix + self._status(event)
        held = [label for label in self._issue(number)["labels"] if label["name"].startswith(self.prefix)]
        if [label["name"] for label in held] == [wanted]:
            return False
        for label in held:
            if label["name"] != wanted:
                self.http.send("DELETE", self._path(f"/issues/{number}/labels/{label['id']}"))
        if wanted not in [label["name"] for label in held]:
            known = {label["name"]: label["id"] for label in self._list("/labels")}
            if wanted not in known:
                raise GitHubError(f"Forgejo: the label {wanted!r} does not exist in {self.repo}; it is not created from here", reason="invalid")
            self.http.send("POST", self._path(f"/issues/{number}/labels"), {"labels": [known[wanted]]})
        return True

    def split(self, number, tasks):
        """The tasks as children of `number`: each has the parent line in its body and the edge "`number` depends on it". A
        child with the title of a task (among `number`'s dependencies, or an issue whose line names `number`) is taken as made;
        what it lacks (the line, the edge) is added, and each write is read back, so a cut-off call is completed by the next."""
        line = self._line_for(number)
        made = []
        for task in tasks:
            title = task["title"]
            deps = self._list(f"/issues/{number}/dependencies")
            found = sorted((row for row in [*deps, *(r for r in self._all() if r.get("state") == "open" and self._parent(r) == number)]
                            if row.get("title") == title), key=lambda row: row["number"])
            if found:
                child = found[0]
            else:
                body = task.get("body", "")
                child = self._create(title, f"{line}\n\n{body}" if body else line)
            self._link(number, child, deps)
            made.append(child["number"])
        return made

    def _create(self, title, body, labels=()):
        ids = []
        if labels:
            known = {label["name"]: label["id"] for label in self._list("/labels")}
            if missing := [name for name in labels if name not in known]:
                raise GitHubError(f"Forgejo: the label {missing[0]!r} does not exist in {self.repo}; it is not created from here", reason="invalid")
            ids = [known[name] for name in labels]
        row, _ = self.http.send("POST", self._path("/issues"), {"title": title, "body": body, **({"labels": ids} if ids else {})})
        return row

    def create_task(self, title, body, labels=()):
        return self._create(title, body, labels)["number"]

    def attach(self, parent, child):
        """The parent line and the edge `split` writes, for an issue that exists; False when it has both. An issue is not
        taken from another parent."""
        if parent == child:
            raise TrackerError(f"Forgejo: #{child} cannot be its own sub-task")
        self._issue(parent)         # a parent that cannot be read is written nowhere
        deps = self._list(f"/issues/{parent}/dependencies")
        row = self._issue(child)
        if self._parent(row) not in (None, parent):
            raise TrackerError(f"Forgejo: #{child} is a sub-task of #{self._parent(row)} already")
        return self._link(parent, row, deps)

    def _link(self, number, child, deps):
        """Add what `child` (an issue row) lacks to be a child of `number`, whose dependencies are `deps`: the parent line, the
        edge. Each write is read back. Whether anything was written."""
        owner, name = self.repo.split("/", 1)
        child_number, wrote = child["number"], False
        if self._parent(child) != number:
            line, body = self._line_for(number), child.get("body") or ""
            self.http.send("PATCH", self._path(f"/issues/{child_number}"), {"body": f"{line}\n\n{body}" if body else line})
            if self._parent(self._issue(child_number)) != number:
                raise TrackerError(f"Forgejo: #{child_number} was edited but does not name #{number} as its parent")
            wrote = True
        if child_number not in {row["number"] for row in deps}:
            self.http.send("POST", self._path(f"/issues/{number}/dependencies"), {"owner": owner, "repo": name, "index": child_number})
            if child_number not in {row["number"] for row in self._list(f"/issues/{number}/dependencies")}:
                raise TrackerError(f"Forgejo: the dependency of #{number} on #{child_number} was accepted but is not there")
            wrote = True
        return wrote

    def find_marked(self, marker):
        """The numbers of the issues (open or closed, no PR) created by the engine's account whose body holds `marker` (the server leaves PRs out: `type=issues`)."""
        login = (self.http.get("/user") or {}).get("login")
        if not login:
            raise GitHubError("Forgejo: /user has no login", reason="invalid")
        rows = self.http.pages(self._path("/issues"), {"state": "all", "type": "issues", "created_by": login})
        return [row["number"] for row in rows if marker in (row.get("body") or "")]

    def mentions(self, me, since):
        """The comments named by the notifications (changed since `since`) that name `@me`, not mine."""
        found = []
        prefix = f"{self.http.api}/repos/{self.repo}/issues/comments/"
        for note in self._notifications({"since": since} if since else None):
            link = (note.get("subject") or {}).get("latest_comment_url") or ""
            if not link.startswith(prefix) or not link[len(prefix):].isdigit():
                continue
            row = self.http.get(self._path(f"/issues/comments/{link[len(prefix):]}"))
            mention = mention_of(row)
            if mention and mention.author.lower() != me.lower() and names(mention.body, me):
                found.append(mention)
        return found

    def _notifications(self, query):
        rows = self.http.pages("/notifications", {"all": "true", **(query or {})}, incomplete=IncompleteRead)
        return rows

    def mention(self, id):
        """The mention `id` (`issue-<n>`) now; None when its comment was deleted; a failed read is an error."""
        where, _, number = id.partition("-")
        if where != "issue" or not number.isdigit():
            raise ValueError(f"{id!r} is not a mention id (issue-<n>)")
        try:
            row = self.http.get(self._path(f"/issues/comments/{number}"))
        except GitHubError as error:
            if error.reason == "missing":
                return None
            raise
        mention = mention_of(row)
        if mention is None:
            raise GitHubError(f"Forgejo: comment {id} has not the fields a mention needs", reason="invalid")
        return mention


def connect_host(settings, repository):
    """The code host of `repository` on the Forgejo at its `host_url` (the tracker may be another one)."""
    http = transport_of(settings, repository, "code host")
    return ForgejoCodeHost(slug_of(settings, repository), http, settings.repository_value(repository, "merge_method"))


def pr_of(row):
    merged = bool(row.get("merged"))
    head, base = row["head"], row["base"]
    return Pr(row["number"], "merged" if merged else row["state"], head["sha"], base["ref"], head.get("ref") or "", row.get("html_url") or "",
              row.get("title") or "", (row.get("user") or {}).get("login") or "", bool(row.get("draft")),
              (head.get("repo") or {}).get("full_name") or "", row.get("updated_at") or "",
              tuple(r["login"] for r in row.get("requested_reviewers") or ()), (row.get("merge_commit_sha") or "") if merged else "")


def comment_of(row):
    login = (row.get("user") or {}).get("login") or "ghost"        # an account that was deleted
    return Comment(str(row["id"]), login, row.get("body") or "", row.get("updated_at") or "", login.endswith("[bot]"))


class ForgejoCodeHost:
    def __init__(self, repo, http, merge_method):
        self.repo, self.http, self.merge_method = repo, http, merge_method
        self.listed = Listed()
        self.pause = time.sleep

    def from_lists(self):
        return self.listed.window()

    def supports(self):
        return HOST_METHODS

    def _path(self, tail):
        return f"/repos/{self.repo}{tail}"

    def _pr(self, number):
        return pr_of(self.http.get(self._path(f"/pulls/{number}")))

    def pr(self, number):
        return self._pr(number)

    def me(self):
        login = (self.http.get("/user") or {}).get("login")
        if not login:
            raise GitHubError("Forgejo: /user has no login", reason="invalid")
        return login

    def default_branch(self):
        return self.http.get(self._path(""))["default_branch"]

    def branch_head(self, branch):
        try:
            row = self.http.get(self._path(f"/branches/{urllib.parse.quote(branch, safe='/')}"))
        except GitHubError as error:
            if error.reason == "missing":
                return None
            raise
        return row["commit"]["id"]

    def _pulls(self, state):
        return [pr_of(row) for row in self.http.pages(self._path("/pulls"), {"state": state}, incomplete=IncompleteRead)]

    def open_prs(self):
        found = self._pulls("open")
        self.listed.rows = {pr.branch: pr for pr in sorted(found, key=lambda pr: pr.number, reverse=True) if pr.state == "open" and pr.head_repo == self.repo}
        return found

    def pr_for_branch(self, branch):
        """The PR of `branch`: the open one, else a merged one, else the latest closed one; None when there is none. Forgejo cannot filter the list by
        branch, so the whole list is read (or, in a poll's window, the open PRs the list of open PRs showed)."""
        if (listed := self.listed.get(branch)) is not None:
            return listed
        found = sorted((pr for pr in self._pulls("all") if pr.branch == branch and pr.head_repo in ("", self.repo)), key=lambda pr: pr.number, reverse=True)
        for state in ("open", "merged", "closed"):
            for pr in found:
                if pr.state == state:
                    return pr
        return None

    def open_pr(self, branch, base, title, body):
        existing = self.pr_for_branch(branch)
        if existing and existing.state == "open":
            return existing
        try:
            row, _ = self.http.send("POST", self._path("/pulls"), {"title": title, "body": body, "head": branch, "base": base})
        except GitHubError as error:
            if error.write == "none" and error.reason not in ("invalid", "conflict"):
                raise
            again = self.pr_for_branch(branch)      # a create that may have gone through; Forgejo answers 409 for a PR that exists
            if again and again.state == "open":
                return again
            raise
        return pr_of(row)

    def edit_pr(self, pr, body):
        if (self.http.get(self._path(f"/pulls/{pr}")).get("body") or "") == body:
            return False
        self.http.send("PATCH", self._path(f"/pulls/{pr}"), {"body": body})
        return True

    def retarget(self, pr, base):
        if self._pr(pr).base == base:
            return False
        self.http.send("PATCH", self._path(f"/pulls/{pr}"), {"base": base})
        return True

    def merge(self, pr, head):
        now = self._pr(pr)
        if now.head != head:
            raise StaleHead(f"PR #{pr} is at {now.head[:12]}, not at {head[:12]}: not merged")
        if now.state == "merged":
            return False
        if now.state != "open":
            raise GitHubError(f"Forgejo: PR #{pr} is closed without a merge", reason="conflict")
        body = {"Do": DO[self.merge_method], "head_commit_id": head}
        for attempt in range(MERGE_TRIES):
            try:
                self.http.send("POST", self._path(f"/pulls/{pr}/merge"), body)
                return True
            except GitHubError as error:
                if error.status == 409:
                    raise StaleHead(f"PR #{pr}: Forgejo refused the merge, the head is not {head[:12]} any more") from None
                if error.status == 405 and attempt + 1 < MERGE_TRIES:       # "Please try again later": the server is still checking the PR
                    self.pause(MERGE_PAUSE)
                    continue
                if error.write == "unknown" and self._pr(pr).state == "merged":
                    return True
                raise

    def checks(self, head):
        """`passed` | `failed` | `pending` | `none` for the commit `head`: the combined commit status (a Forgejo with no statuses says an empty state)."""
        row = self.http.get(self._path(f"/commits/{head}/status"))
        if not isinstance(row, dict) or not isinstance(row.get("total_count"), int):
            raise GitHubError("Forgejo: the checks answer is incomplete; the read is not trusted")
        if not row["total_count"]:
            return "none"
        if row.get("state") not in CHECK_STATES:
            raise GitHubError(f"Forgejo: the combined status {row.get('state')!r} of {head[:12]} is not one this adapter knows")
        return CHECK_STATES[row["state"]]

    def first_parents(self, sha, count):
        """The first parents of `sha`, one after the other, `count` of them at most (`sha` itself is not in the list), as the host's history says."""
        found = []
        for _ in range(count):
            row = self.http.get(self._path(f"/git/commits/{sha}"))
            parents = row.get("parents") if isinstance(row, dict) else None
            if not isinstance(parents, list):
                raise GitHubError(f"Forgejo: the commit {sha} has no parents list; the read is not trusted")
            if not parents:
                break
            sha = parents[0]["sha"]
            found.append(sha)
        return found

    def reviews_by(self, pr, me):
        """My reviews of the PR, every page: `[{id, commit, body, state}]`."""
        rows = self.http.pages(self._path(f"/pulls/{pr}/reviews"), incomplete=IncompleteRead)
        return [{"id": row["id"], "commit": row.get("commit_id") or "", "body": row.get("body") or "", "state": row.get("state") or ""}
                for row in rows if (row.get("user") or {}).get("login") == me]

    def threads(self, pr):
        """Every review thread of the PR with all its comments, plus the PR's general comments as the thread `conversation`. Forgejo has no thread
        object: the comments of the reviews on one line of one file are a thread (its id is the first comment's), resolved when one of them is."""
        try:
            grouped = {}
            for review in self.http.pages(self._path(f"/pulls/{pr}/reviews"), incomplete=IncompleteRead):
                for row in self.http.pages(self._path(f"/pulls/{pr}/reviews/{review['id']}/comments"), incomplete=IncompleteRead):
                    grouped.setdefault((row.get("path"), row.get("position") or row.get("original_position") or None), []).append(row)
            general = [comment_of(row) for row in self.http.pages(self._path(f"/issues/{pr}/comments"), incomplete=IncompleteRead)]
            found = []
            for (path, line), rows in grouped.items():
                comments = by_age([comment_of(row) for row in rows])
                found.append(Thread(comments[0].id, path, line, any(row.get("resolver") for row in rows), comments))
        except (GitHubError, KeyError, TypeError, ValueError) as error:
            if isinstance(error, IncompleteRead):
                raise
            raise IncompleteRead(f"threads of PR #{pr} are incomplete: {error}") from error
        if general:
            found.append(Thread("conversation", None, None, False, by_age(general)))
        return found

    def _thread(self, pr, thread_id):
        found = [thread for thread in self.threads(pr) if thread.id == thread_id]
        if not found:
            raise ValueError(f"PR #{pr} has no thread {thread_id!r}")
        return found[0]

    @staticmethod
    def _marked(thread, marker, me):
        """The id of my comment in `thread` that holds `marker`, else None."""
        for comment in thread.comments:
            if comment.author == me and marker in comment.body:
                return comment.id
        return None

    def post_review(self, pr, head, draft, marker):
        """Post `draft` as a review of `head`; my review that holds `marker` is returned instead of posting a second one. An invalid draft is a
        `ValueError` before any call. An inline comment is given by its line in the new file (`new_position`)."""
        comments = checked(draft)
        for review in self.reviews_by(pr, self.me()):
            if marker in review["body"]:
                return str(review["id"])
        body = f"{draft.get('body') or ''}\n\n{marker}".strip()
        row, _ = self.http.send("POST", self._path(f"/pulls/{pr}/reviews"),
                                {"commit_id": head, "event": REVIEW_EVENTS[draft["event"]], "body": body,
                                 "comments": [{"path": c["path"], "new_position": c["line"], "body": c["body"]} for c in comments]})
        return str(row["id"])

    def reply(self, pr, thread_id, body, marker):
        """The id of my reply holding `marker` in the thread: the one already there, else a new post of `body` with the marker as its last line.
        Forgejo has no reply call: a comment of a review of its own on the same line of the same file is shown in the same conversation, and
        `threads` groups it so. A post that may have gone through is looked for by its marker before it is given up."""
        thread = self._thread(pr, thread_id)
        me = self.me()
        found = self._marked(thread, marker, me)
        if found:
            return found
        text = body if marker in body else f"{body}\n\n{marker}"
        try:
            if thread.id == "conversation":
                row, _ = self.http.send("POST", self._path(f"/issues/{pr}/comments"), {"body": text})
            else:
                row, _ = self.http.send("POST", self._path(f"/pulls/{pr}/reviews"),
                                        {"commit_id": self._pr(pr).head, "event": "COMMENT", "body": "",
                                         "comments": [{"path": thread.path, "new_position": thread.line, "body": text}]})
        except GitHubError as error:
            if error.write == "none":
                raise
            found = self._marked(self._thread(pr, thread_id), marker, me)
            if found:
                return found
            raise
        if thread.id == "conversation":
            return str(row["id"])
        return self._marked(self._thread(pr, thread_id), marker, me) or str(row["id"])
