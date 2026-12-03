"""The GitHub Issues tracker client, and the factory that registers it under `github` (contract: docs/github-issues.md).

The issues of one repository, their `status/*` labels (or native status), assignees, dependencies and sub-issues,
over the REST API and GraphQL. Reads are here, issue writes in `issues_writes.py`; every other method answers
`unsupported` before any request. The planning port (`issues_plan.py`) turns the reads into cards.
"""
import re
import subprocess

from ...ports.errors import PartialWrite, PortError
from ...ports.tracker import Found, NotFound, TrackerError, Unknown, card_record, fallback_order, register
from ...settings.config import ambiguous_issue_status, issue_status_names
from .issues_graph import Graph
from .issues_transport import API, GitHubError, Transport
from .issues_writes import STATUS_PREFIX, Writes
from .watch import repo_slug as _repo_slug

STATUS_QUERY = """query($owner:String!,$name:String!,$after:String,$size:Int!){repository(owner:$owner,name:$name){
issues(states:OPEN,first:$size,after:$after){pageInfo{hasNextPage endCursor} nodes{number status{id name}}}}}"""
UNSUPPORTED = ("look claim release finish batch scenario settle checkpoint_dependencies checkpoint_blockers "
               "checkpoint team_docs notifications").split()


def repo_slug(repo):
    try:
        return _repo_slug(repo)
    except (OSError, subprocess.SubprocessError):
        raise TrackerError("GitHub: cannot read the repository from `gh repo view`; log in with `gh auth login`") from None


def gh_token(repo):
    """The token of the existing GitHub login (`gh auth token`), never stored."""
    try:
        done = subprocess.run(["gh", "auth", "token"], cwd=repo, check=True, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise TrackerError("GitHub: no login for `gh`; run `gh auth login`") from None
    return done.stdout.strip()


def port_error(error):
    """The port error record of a provider failure (ports/errors.py): its class is the code, the effect `write`."""
    record = PartialWrite if error.write == "partial" else PortError
    return record(error.reason, str(error), error.write, {"status": error.status}, kind="GitHubError")


def incomplete(what):
    return GitHubError(f"GitHub Issues: {what} is incomplete; the read is not trusted", reason="transient")


def complete(row, what):
    """`row` when it holds everything a card is built from, else a failed read: a partial payload is never read as
    an empty or a settled one."""
    ok = (isinstance(row, dict) and isinstance(row.get("number"), int) and not isinstance(row["number"], bool)
          and isinstance(row.get("title"), str) and row.get("state") in ("open", "closed")
          and isinstance(row.get("labels"), list) and all(isinstance(x, dict) and isinstance(x.get("name"), str)
                                                          for x in row["labels"])
          and isinstance(row.get("assignees"), list) and all(isinstance(x, dict) and isinstance(x.get("login"), str)
                                                             for x in row["assignees"])
          and ("state_reason" in row or row["state"] == "open"))
    if not ok:
        raise incomplete(what)
    return row


def normalized(record):
    """The provider-shaped issue (`body` always a string)."""
    keys = ("number", "id", "node_id", "title", "state", "state_reason", "labels", "assignees", "html_url",
            "repository_url", "sub_issues_summary", "pull_request", "created_at")
    return {**{k: record[k] for k in keys if k in record}, "body": record.get("body") or ""}


def unsupported(name):
    def refuse(self, *args, **kwargs):
        raise GitHubError(f"GitHub Issues: {name} is not supported by this adapter", reason="unsupported")
    refuse.__name__ = name
    return refuse


class GitHubIssues(Writes, Graph):
    capabilities = {"notifications": False}     # the tracker's own notifications are not an input of this adapter

    def __init__(self, project, repo, token, fetch=None):
        self.project, self.repo = project, repo
        clash = ambiguous_issue_status(project.issue_statuses)
        if clash:
            raise GitHubError(f"GitHub Issues: the status name {clash[0]!r} stands for {' and '.join(clash[1])}",
                              reason="invalid")
        self.names = issue_status_names(project.issue_statuses)
        self.http = Transport(token, fetch, project.api or API, project.issue_graph_page_size)
        if project.issue_status_mode == "native":
            if "ready" not in project.issue_statuses:
                raise GitHubError("GitHub Issues: native status needs issue_statuses.ready", reason="invalid")
        self.names_of = {name.strip().casefold(): semantic for semantic, name in self.names.items()}
        self._repository = self._open = self._me = self._native = None
        self._deps, self._subs = {}, {}

    # ---- repository and identity

    def reachable(self):
        if self._repository is None:
            try:
                data = self.http.get(f"/repos/{self.repo}")
            except GitHubError as error:
                if error.reason == "missing":
                    raise GitHubError(f"GitHub Issues: repository {self.repo} is not readable", error.status,
                                      "scope") from None
                raise
            self._repository = {"id": data["id"], "full_name": data["full_name"]}
        return {"ok": True, "repository": self._repository}

    def access(self):
        try:
            self.reachable()
            self.http.get(f"/repos/{self.repo}/issues", {"per_page": 1})
        except GitHubError as error:
            if error.reason == "scope":
                return {"ok": False, "reason": "scope"}
            raise
        return {"ok": True, "reason": None}

    def me(self):
        if self._me is None:
            self._me = {"login": self.http.get("/user")["login"]}
        return self._me

    def is_mine(self, number):
        """Whether the authenticated login is assigned: read from the issue itself, never from a cached list, so an
        assignment a person made in GitHub is seen."""
        mine = self.me()["login"].lower()
        return mine in {a["login"].lower() for a in self.read(number)["assignees"]}

    def url(self, number):
        return self.record(number)["html_url"]

    # ---- issues

    def own(self, record):
        return (record.get("repository_url") or "").lower().endswith(f"/repos/{self.repo}".lower())

    def local(self, row):
        """A row that is an issue of this repository: a number is unique only inside one repository, and a pull
        request shares the numbers of the issues."""
        return "pull_request" not in row and self.own(row)

    def record(self, number):
        """The issue `number` as a provider record, from the open list when that is read; a pull request of that
        number is no issue (`missing`)."""
        if self._open is not None and number in self._open:
            return self._open[number]
        return self.read(number)

    def read(self, number, raw=False):
        """The issue `number` as GitHub answers now (`raw`: the payload as sent, with its `comments` count)."""
        try:
            data = self.http.get(f"/repos/{self.repo}/issues/{number}")
        except GitHubError as error:
            if error.reason == "missing":
                self.reachable()            # a 404 means "no such issue" only when the repository itself reads
            raise
        if not isinstance(data, dict) or "pull_request" in data or not isinstance(data.get("number"), int):
            raise GitHubError(f"GitHub Issues: #{number} is not an issue of {self.repo}", 404, "missing")
        if data["number"] != number:
            raise incomplete(f"the answer for #{number}")
        return complete(data, f"issue #{number}") if raw else normalized(complete(data, f"issue #{number}"))

    def issue(self, number):
        return self.record(number)

    def read_card(self, number):
        """The card as `Found(record)`; `NotFound` for a missing issue (or a pull request's number) only after the
        repository was read afresh; every other failure is `Unknown`."""
        try:
            try:
                row = self.read(number, raw=True)
            except GitHubError as error:
                if error.reason != "missing":
                    raise
                self._repository = None         # a repository read made earlier proves nothing about it now
                self.reachable()
                return NotFound()
            deps = [dep["number"] if self.local(dep) else f"{(dep.get('repository_url') or '?').rsplit('/repos/', 1)[-1]}#{dep['number']}"
                    for dep in self.deps(number)]
            record = normalized(row)
            return Found(card_record(number, record["state"], record["title"], record["body"],
                                     state_reason=record.get("state_reason"),
                                     status=self.status_of(record) if record["state"] == "open" else None,
                                     labels=[label["name"] for label in record["labels"]], depends_on=deps,
                                     updated=row.get("updated_at"), created=row.get("created_at"),
                                     order_fallback=self.project.workflow.limits.queue.order_fallback))
        except GitHubError as error:
            return Unknown(f"{error.reason}: {error}")

    def open_records(self):
        """Every open issue, by number: pull requests and rows without a number are left out."""
        if self._open is None:
            self.reachable()
            def check(row):
                if "pull_request" not in row and isinstance(row.get("number"), int):
                    complete(row, f"issue #{row['number']}")
            rows = self.http.pages(f"/repos/{self.repo}/issues", {"state": "open"}, check)
            found = {}
            for row in rows:
                if "pull_request" not in row and isinstance(row.get("number"), int):
                    found[row["number"]] = normalized(row)
            self._open = found
        return self._open

    def graph_rows(self, path, what, keep_pulls):
        """The rows of a dependency or sub-issue list; a row that is not even a numbered object fails the read."""
        def check(row):
            if not isinstance(row.get("number"), int):
                raise incomplete(what)
            if "pull_request" not in row:
                complete(row, f"{what} #{row['number']}")
        return [normalized(row) for row in self.http.pages(path, None, check)
                if keep_pulls or "pull_request" not in row]

    def deps(self, number):
        """The issues that block `number` as provider records; a pull request stays in the list, marked by its
        `pull_request` key, so that the caller holds the card."""
        if number not in self._deps:
            self._deps[number] = self.graph_rows(f"/repos/{self.repo}/issues/{number}/dependencies/blocked_by",
                                                 f"a blocker of #{number}", True)
        return self._deps[number]

    def subs(self, number):
        if number not in self._subs:
            self._subs[number] = self.graph_rows(f"/repos/{self.repo}/issues/{number}/sub_issues",
                                                 f"a sub-issue of #{number}", False)
        return self._subs[number]

    def parent_row(self, number):
        """The parent of issue `number` as a provider record, or None when it has none (`/parent` answers 404 for
        an issue the caller has already read); a parent of another repository or a pull request is refused."""
        try:
            row = self.http.get(f"/repos/{self.repo}/issues/{number}/parent")
        except GitHubError as error:
            if error.reason != "missing":
                raise
            self.read(number)           # "no parent" only when the issue itself reads; else it is unreachable
            return None
        if not (isinstance(row, dict) and isinstance(row.get("number"), int)) or not self.local(row):
            raise GitHubError(f"GitHub Issues: the parent of #{number} is a pull request or an issue of another repository, which "
                          "cannot be told from a local number", reason="invalid")
        found = normalized(complete(row, f"the parent of #{number}"))
        if not isinstance(found.get("id"), int):
            raise incomplete(f"the parent of #{number}")
        return found

    def local_deps(self, number):
        """The blockers of `number`, every one an issue of this repository; a list with a foreign or pull request
        row is refused whole, so no decision rests on a part of it."""
        rows = self.deps(number)
        if not all(self.local(row) for row in rows):
            raise GitHubError(f"GitHub Issues: #{number} has a blocker of another repository or a pull request, "
                              "which cannot be told from a local number", reason="invalid")
        return rows

    def blockers(self, number):
        return [row["number"] for row in self.local_deps(number)]

    def relations(self):
        opened = self.open_records()
        return [{"blocker": dep, "blocked": number} for number in sorted(opened)
                for dep in self.blockers(number) if dep in opened]

    # ---- status and labels

    def status_of(self, record):
        """The semantic status of an open issue, or None when it has none, an unknown one or several."""
        if self.project.issue_status_mode == "native":
            return self.native_statuses().get(record["number"])
        found = [label["name"] for label in record["labels"]
                 if label["name"].startswith(STATUS_PREFIX) or label["name"].strip().casefold() in self.names_of]
        return self.names_of.get(found[0].strip().casefold()) if len(found) == 1 else None

    def native_statuses(self):
        """`{number: semantic}` of the open issues from the issue's own `status` (GraphQL `Issue.status`, one read
        by cursor), never from a Project item; an issue without a status or with one that is not configured, or
        configured by its name and its id as two meanings, has no entry."""
        if self._native is None:
            owner, name = self.repo.split("/", 1)
            found, after, cursors = {}, None, set()
            while True:
                data = self.http.graphql(STATUS_QUERY, {"owner": owner, "name": name, "after": after,
                                                        "size": self.http.size})
                issues = (data.get("repository") or {}).get("issues")
                if not (isinstance(issues, dict) and isinstance(issues.get("nodes"), list)
                        and isinstance(issues.get("pageInfo"), dict)):
                    raise GitHubError("GitHub Issues: the status read has no issues", reason="transient")
                for node in issues["nodes"]:
                    if not (isinstance(node, dict) and isinstance(node.get("number"), int) and "status" in node):
                        raise incomplete("a status row")
                    status = node["status"]
                    if status is None:
                        continue
                    if not (isinstance(status, dict) and isinstance(status.get("name"), str)):
                        raise incomplete(f"the status of #{node['number']}")
                    meanings = {self.names_of.get(str(status.get(key) or "").strip().casefold())
                                for key in ("name", "id")} - {None}
                    if len(meanings) == 1:
                        found[node["number"]] = meanings.pop()
                info = issues["pageInfo"]
                if not info["hasNextPage"]:
                    break
                if not info["endCursor"] or info["endCursor"] in cursors:
                    raise GitHubError("GitHub Issues: the status read does not page", reason="transient")
                after = info["endCursor"]
                cursors.add(after)
            self._native = found
        return self._native

    def status(self, number):
        record = self.record(number)
        return self.status_of(record) if record["state"] == "open" else None

    def labels(self):
        return [{"name": row["name"]} for row in self.http.pages(f"/repos/{self.repo}/labels")]

    def columns(self):
        return [{"name": semantic, "slug": name} for semantic, name in self.names.items()]

    def labelled(self, names):
        wanted = set(names)
        return [n for n, r in sorted(self.open_records().items()) if wanted & {x["name"] for x in r["labels"]}]

    def tagged(self, tag):
        return self.labelled([tag])

    # ---- epics

    def epic_record(self, ref):
        if not re.fullmatch(r"[0-9]+", str(ref)):
            raise GitHubError(f"GitHub Issues: an epic is addressed by its issue number, not {ref!r}", reason="invalid")
        return self.record(int(ref))

    def container(self, epic):
        return self.epic_record(epic)

    def members(self, epic):
        record = self.epic_record(epic)
        rows = self.subs(record["number"])
        for row in rows:
            if not self.local(row):
                raise GitHubError(f"GitHub Issues: epic #{record['number']} has #{row['number']} of another "
                                  "repository", reason="invalid")
        watched = set(self.project.skip_labels)
        return [{"number": row["number"], "title": row["title"], "status": self.status_of(row) if row["state"] == "open"
                 else None, "deps": self.blockers(row["number"]),
                 "tags": sorted(watched & {x["name"] for x in row["labels"]}),
                 "order": fallback_order(row["number"], row.get("created_at"),
                                                 self.project.workflow.limits.queue.order_fallback)}
                for row in rows]

    def epic_cards(self, epic):
        return [{"number": m["number"], "title": m["title"]} for m in self.members(epic)]

    def plan_epic(self, epic):
        return [{"number": m["number"], "deps": m["deps"], "title": m["title"]} for m in self.members(epic)]

    def epics(self):
        return self.planning_port(self.project).epics()

    def open_cards(self):
        return self.planning_port(self.project).open_cards()

    def card(self, number):
        card = self.planning_port(self.project).card(number)
        record = self.record(number)
        return {"number": number, "title": record["title"],
                "status": self.status_of(record) if record["state"] == "open" else None, "body": record["body"],
                "state": record["state"], "state_reason": record["state_reason"], "url": record["html_url"],
                "takeable": card.takeable, "why": card.why, "tags": sorted(card.tags),
                "blockers": [{"number": b.number, "settled": b.settled} for b in card.blockers]}

    def planning_port(self, project):
        from .issues_plan import GitHubPort
        if getattr(self, "_port", None) is None:
            self._port = GitHubPort(self, project)
        return self._port


for _name in UNSUPPORTED:
    setattr(GitHubIssues, _name, unsupported(_name))


@register("github")
def _github(project):
    token = []

    def read():
        if not token:
            token.append(gh_token(project.repo))
        return token[0]
    return GitHubIssues(project, repo_slug(project.repo), read)
