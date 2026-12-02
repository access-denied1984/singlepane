"""The GitHub Issues tracker client, and the factory that registers it under `github` (contract: docs/github-issues.md).

Read-only: the issues of one repository, their `status/*` labels (or Project status), assignees, dependencies and
sub-issues, over the REST API and one GraphQL query. Every method that would write answers `unsupported` before any
request. The planning port (`issues_plan.py`) turns these reads into cards.
"""
import re
import subprocess

from ...ports.errors import PortError
from ...ports.tracker import TrackerError, register
from ...settings.config import ISSUE_STATUSES
from .issues_transport import API, GitHubError, Transport
from .watch import repo_slug as _repo_slug

STATUS_QUERY = """query($owner:String!,$name:String!,$after:String,$size:Int!){repository(owner:$owner,name:$name){
issues(states:OPEN,first:$size,after:$after){pageInfo{hasNextPage endCursor} nodes{number
projectItems(first:20){pageInfo{hasNextPage} nodes{project{id} fieldValueByName(name:"Status"){
... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}}"""
STATUS_PREFIX = "status/"
UNSUPPORTED = ("create create_group edit rename close comment set_status block label look claim release finish batch "
               "scenario settle checkpoint_dependencies checkpoint_blockers checkpoint team_docs notifications").split()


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
    return PortError(error.reason, str(error), error.write, {"status": error.status}, kind="GitHubError")


def normalized(record):
    """The provider-shaped issue (`body` always a string)."""
    keys = ("number", "id", "node_id", "title", "state", "state_reason", "labels", "assignees", "html_url",
            "repository_url", "sub_issues_summary", "pull_request")
    return {**{k: record[k] for k in keys if k in record}, "body": record.get("body") or ""}


def unsupported(name):
    def refuse(self, *args, **kwargs):
        raise GitHubError(f"GitHub Issues: {name} is not supported by this adapter", reason="unsupported")
    refuse.__name__ = name
    return refuse


class GitHubIssues:
    def __init__(self, project, repo, token, fetch=None):
        self.project, self.repo = project, repo
        self.names = {name: project.issue_statuses.get(name, STATUS_PREFIX + name) for name in ISSUE_STATUSES}
        self.http = Transport(token, fetch, project.api or API, project.issue_graph_page_size)
        if project.issue_status_mode == "native":
            if not project.project_id:
                raise GitHubError("GitHub Issues: native status needs project_id (the Project's node ID)",
                                  reason="invalid")
            if "ready" not in project.issue_statuses:
                raise GitHubError("GitHub Issues: native status needs issue_statuses.ready", reason="invalid")
        self.names_of = {name: semantic for semantic, name in self.names.items()}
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
        mine = self.me()["login"].lower()
        return mine in {a["login"].lower() for a in self.record(number)["assignees"]}

    def url(self, number):
        return self.record(number)["html_url"]

    # ---- issues

    def own(self, record):
        return (record.get("repository_url") or "").lower().endswith(f"/repos/{self.repo}".lower())

    def record(self, number):
        """The issue `number` as a provider record; a pull request of that number is no issue (`missing`)."""
        if self._open is not None and number in self._open:
            return self._open[number]
        try:
            data = self.http.get(f"/repos/{self.repo}/issues/{number}")
        except GitHubError as error:
            if error.reason == "missing":
                self.reachable()            # a 404 means "no such issue" only when the repository itself reads
            raise
        if not isinstance(data, dict) or data.get("pull_request") or not isinstance(data.get("number"), int):
            raise GitHubError(f"GitHub Issues: #{number} is not an issue of {self.repo}", 404, "missing")
        return normalized(data)

    def issue(self, number):
        return self.record(number)

    def open_records(self):
        """Every open issue, by number: pull requests and rows without a number are left out."""
        if self._open is None:
            self.reachable()
            rows = self.http.pages(f"/repos/{self.repo}/issues", {"state": "open"})
            self._open = {row["number"]: normalized(row) for row in rows
                          if isinstance(row.get("number"), int) and not row.get("pull_request")}
        return self._open

    def deps(self, number):
        """The issues that block `number`, as provider records."""
        if number not in self._deps:
            rows = self.http.pages(f"/repos/{self.repo}/issues/{number}/dependencies/blocked_by")
            self._deps[number] = [normalized(row) for row in rows if isinstance(row.get("number"), int)]
        return self._deps[number]

    def subs(self, number):
        if number not in self._subs:
            rows = self.http.pages(f"/repos/{self.repo}/issues/{number}/sub_issues")
            self._subs[number] = [normalized(row) for row in rows if isinstance(row.get("number"), int)]
        return self._subs[number]

    def blockers(self, number):
        return [row["number"] for row in self.deps(number)]

    def relations(self):
        opened = self.open_records()
        return [{"blocker": dep, "blocked": number} for number in sorted(opened)
                for dep in self.blockers(number) if dep in opened]

    # ---- status and labels

    def status_of(self, record):
        """The semantic status of an open issue, or None when it has none, an unknown one or several."""
        if self.project.issue_status_mode == "native":
            return self.native_statuses().get(record["number"])
        found = [label["name"] for label in record["labels"] if label["name"].startswith(STATUS_PREFIX)]
        return self.names_of.get(found[0]) if len(found) == 1 else None

    def native_statuses(self):
        """`{number: semantic}` of the open issues from the Project's Status field (one GraphQL read, by cursor);
        an issue with no item, an item of another Project, several items or an unmapped value has no entry."""
        if self._native is None:
            owner, name = self.repo.split("/", 1)
            found, after, cursors = {}, None, set()
            while True:
                data = self.http.graphql(STATUS_QUERY, {"owner": owner, "name": name, "after": after,
                                                        "size": self.http.size})
                issues = (data.get("repository") or {}).get("issues")
                if not isinstance(issues, dict):
                    raise GitHubError("GitHub Issues: the status read has no issues", reason="transient")
                for node in issues["nodes"]:
                    items = node["projectItems"]
                    mine = [i for i in items["nodes"] if (i.get("project") or {}).get("id") == self.project.project_id]
                    value = ((mine[0].get("fieldValueByName") or {}).get("name")) if len(mine) == 1 else None
                    if value in self.names_of and not items["pageInfo"]["hasNextPage"]:
                        found[node["number"]] = self.names_of[value]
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
            if not self.own(row):
                raise GitHubError(f"GitHub Issues: epic #{record['number']} has #{row['number']} of another "
                                  "repository", reason="invalid")
        watched = set(self.project.skip_labels)
        return [{"number": row["number"], "title": row["title"], "status": self.status_of(row) if row["state"] == "open"
                 else None, "deps": self.blockers(row["number"]),
                 "tags": sorted(watched & {x["name"] for x in row["labels"]})} for row in rows]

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
