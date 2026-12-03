"""The GitHub Issues adapter of the planning port (core/planning.py): cards, epics and their blocker edges read from
the issues of one repository (docs/github-issues.md). Read-only.

A card is takeable only when every read behind it is certain: open, one known `ready` status, a valid form, assigned
as the project's `issue_readiness` asks (and carrying the dispatch label in native status mode). A record that cannot
be read is not takeable (`inaccessible`) or raises. A blocker is settled only by a verified closure in this
repository; a blocker of another repository or a pull request cannot be given a number here (it would be taken for the
local issue or pull request of that number), so it holds the card (`external-blocker`) and refuses an epic's graph.
"""
import re

from .issues_transport import GitHubError
from ...core.planning import Access, Blocker, Card, Member, PortError

SETTLING_REASONS = {"completed", None}      # `None`: closed before GitHub recorded a reason, i.e. completed
NOT_PLANNED_REASONS = {"not_planned", "duplicate"}


class GitHubPort:
    def __init__(self, client, project):
        self.client, self.project = client, project
        self.watch = frozenset(project.skip_labels)

    def access(self):
        try:
            return Access(True) if self.client.access()["ok"] else Access(False, "scope")
        except GitHubError as error:
            if error.reason == "scope":
                return Access(False, "scope")
            raise

    def tags(self, record):
        return frozenset(label["name"] for label in record["labels"]) & self.watch

    def settled(self, blocker):
        """A blocker is settled by a closed issue of this repository whose closure counts (`not_planned_settles`)."""
        if not self.client.local(blocker) or blocker["state"] != "closed":
            return False
        reason = blocker["state_reason"]
        return reason in SETTLING_REASONS or (reason in NOT_PLANNED_REASONS and self.project.not_planned_settles)

    def record(self, number):
        try:
            return self.client.record(number)
        except GitHubError as error:
            if error.reason == "missing":
                raise PortError(f"no card #{number}") from None
            raise

    def card(self, number):
        try:
            record = self.record(number)
        except GitHubError as error:
            if error.reason == "scope":
                return Card(number, False, "inaccessible")
            raise
        title = record["title"]
        why = self.refusal(record)
        if why:
            return Card(number, False, why, (), frozenset(), title)
        deps = self.client.deps(number)
        if not all(self.client.local(dep) for dep in deps):
            return Card(number, False, "external-blocker", (), frozenset(), title)     # its number means nothing here
        blockers = tuple(Blocker(dep["number"], self.settled(dep)) for dep in deps)
        return Card(number, True, None, blockers, self.tags(record), title)

    def refusal(self, record):
        """Why a record is not takeable (blockers aside), or None."""
        if record["state"] != "open":
            return "closed"
        if self.client.status_of(record) != "ready":
            return "not-ready"
        if (self.project.issue_status_mode == "native"
                and self.project.issue_ready_label not in {x["name"] for x in record["labels"]}):
            return "not-ready"
        if not record["title"].strip() or not record["body"].strip():
            return "invalid-form"
        mine = self.client.me()["login"].lower()
        assigned = {a["login"].lower() for a in record["assignees"]}
        if assigned - {mine}:
            return "owned"
        if self.project.issue_readiness == "assigned_ready" and mine not in assigned:
            return "not-ready"
        return None

    def epic(self, ref):
        if not re.fullmatch(r"[0-9]+", str(ref)):
            raise PortError(f"no epic {ref!r}")
        try:
            members = self.client.members(ref)
        except GitHubError as error:
            if error.reason == "missing":
                raise PortError(f"no epic {ref!r}") from None
            if error.reason == "invalid":
                raise PortError(str(error)) from None
            raise
        return [Member(m["number"], tuple(m["deps"]), frozenset(m["tags"]), m["order"]) for m in members]

    def epics(self):
        """The open issues that have sub-issues: `[{name, title, total, completed}]`; `name` is the issue number."""
        rows = []
        for number, record in sorted(self.client.open_records().items()):
            summary = record.get("sub_issues_summary")
            if isinstance(summary, dict) and "total" in summary:
                total, completed = summary["total"], summary.get("completed", 0)
            else:
                subs = self.client.subs(number)
                total, completed = len(subs), sum(1 for sub in subs if sub["state"] == "closed")
            if total:
                rows.append({"name": str(number), "title": f"#{number} {record['title']}", "total": total,
                             "completed": completed})
        return rows

    def open_cards(self):
        """Every open issue: `[{number, title, status}]`, `status` the semantic status or None."""
        return [{"number": number, "title": record["title"], "status": self.client.status_of(record)}
                for number, record in sorted(self.client.open_records().items())]
