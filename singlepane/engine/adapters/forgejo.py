"""The engine's `Tracker` on Forgejo: tasks are issues (a status is one `<status_prefix><name>` label), an epic is an issue
that other issues name as their parent by a body line (`forgejo.parent_line`, shipped `Part of #{number}`), and the edge
"parent depends on child" is kept next to the line. Every read asks Forgejo now; every write first looks whether it is
already done, so a call that was cut off is completed by the next one.

The transport is GitHub's (`adapters/github/issues_transport.py`: conditional GETs, `Link` paging, error classes) with
Forgejo's authorization header and its page-size key; a list read is complete or raises `IncompleteRead`.
"""
import re
from pathlib import Path

from ...adapters.github.issues_transport import GitHubError
from ...adapters.github.issues_transport import Transport as BaseTransport
from ...ports.tracker import TrackerError
from ..ports import Epic, IncompleteRead, Mention, QueueEntry, Task
from .github import names, statuses_of

PAGE_SIZE = 50              # Forgejo's largest page


class Transport(BaseTransport):
    page_key = "limit"

    def __init__(self, token, fetch=None, api="", size=PAGE_SIZE, **options):
        super().__init__(token, fetch, api, size, **options)

    def request_headers(self):
        return {"Authorization": f"token {self.token()}", "Accept": "application/json", "User-Agent": "singlepane"}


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


def connect_tracker(settings, repository):
    """The `Tracker` of `repository` on the Forgejo at its `host_url`, read with the token in its `token_file`."""
    host = settings.value(f"repositories.{repository}.host_url", "").rstrip("/")
    token_file = settings.value(f"repositories.{repository}.token_file")
    if not host or not token_file:
        raise TrackerError(f"engine: repositories.{repository} needs host_url and token_file (machine layer) for a Forgejo tracker")
    http = Transport(lambda: Path(token_file).expanduser().read_text().strip(), fetch_of(), host + "/api/v1",
                     cache_entries=settings.value("daemon.http_cache_entries", 2000))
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
                row.get("updated_at") or "")


def epic_of_task(task):
    return Epic(str(task.number), task.title, task.state, task.status, task.url, task.body, task.updated)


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

    def close(self, number, reason):
        if self._issue(number)["state"] == "closed":
            return False
        self.http.send("PATCH", self._path(f"/issues/{number}"), {"state": "closed"})
        return True

    def closing_reference(self, number):
        return f"Closes #{number}"

    def epic(self, id):
        return epic_of_task(self.task(int(id)))

    def epic_tasks(self, id):
        return [row["number"] for row in self._all() if self._parent(row) == int(id)]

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
        owner, name = self.repo.split("/", 1)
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
                child, _ = self.http.send("POST", self._path("/issues"), {"title": title, "body": f"{line}\n\n{body}" if body else line})
            child_number = child["number"]
            if self._parent(child) != number:
                body = child.get("body") or ""
                self.http.send("PATCH", self._path(f"/issues/{child_number}"), {"body": f"{line}\n\n{body}" if body else line})
                if self._parent(self._issue(child_number)) != number:
                    raise TrackerError(f"Forgejo: #{child_number} was edited but does not name #{number} as its parent")
            if child_number not in {row["number"] for row in deps}:
                self.http.send("POST", self._path(f"/issues/{number}/dependencies"), {"owner": owner, "repo": name, "index": child_number})
                if child_number not in {row["number"] for row in self._list(f"/issues/{number}/dependencies")}:
                    raise TrackerError(f"Forgejo: the dependency of #{number} on #{child_number} was accepted but is not there")
            made.append(child_number)
        return made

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
