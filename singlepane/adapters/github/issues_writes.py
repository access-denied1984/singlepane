"""The write side of the GitHub Issues client (contract: docs/github-issues.md): create, edit, rename, close, comment,
labels and status, each read back from GitHub after the write.

A write that got no usable answer (dropped connection, 5xx, an answer that is not JSON) has an unknown effect: the
exact issue or comment is read back and judged, and a create or a comment is never sent a second time. A failure
carries its class (`reason`) and its effect (`write`: `none`, `partial` when GitHub accepted it but the read-back
differs, `unknown`). In `labels` mode a status is exactly one `status/*` label and nothing native is called; in
`native` mode it is the issue's own status and no label is touched.
"""
from ...ports.tracker import CLOSE_REASONS
from ...settings.config import ISSUE_STATUSES
from .issues_transport import GitHubError

STATUS_PREFIX = "status/"
STATUSES_QUERY = """query($owner:String!,$name:String!,$after:String,$size:Int!){repository(owner:$owner,name:$name){
planningStatuses(first:$size,after:$after){pageInfo{hasNextPage endCursor} nodes{id name}}}}"""
SET_STATUS = """mutation($issue:ID!,$status:ID!){setIssueStatus(input:{issueId:$issue,statusId:$status}){
issue{number status{id name}}}}"""
STATUS_OF = "query($id:ID!){node(id:$id){... on Issue{number status{id name}}}}"



def same(left, right):
    """Equal text as GitHub stores it (it keeps line breaks as `\\n`)."""
    return (left or "").replace("\r\n", "\n") == (right or "").replace("\r\n", "\n")


def refusal(text, reason="invalid"):
    """A write refused before any request."""
    return GitHubError(f"GitHub Issues: {text}", reason=reason)


def mismatch(text, write="partial"):
    return GitHubError(f"GitHub Issues: {text}", reason="conflict", write=write)


class Writes:
    vets_rendered_text = True       # the status names it sends go through `vet` before the first request
    vet = None                      # set by the guard of a public tracker: `vet(fields)` raises to stop the write

    def vetted(self, **fields):
        if self.vet:
            self.vet(fields)

    def forget(self):
        """Drop what the reads cached: after a write the lists and statuses are read again."""
        self._open = self._native = None
        self._deps, self._subs = {}, {}

    # ---- the one write path and the read-back

    def number_of(self, number):
        if not (isinstance(number, int) and not isinstance(number, bool) and number > 0):
            raise refusal(f"{number!r} is not an issue number")
        return number

    def text(self, **fields):
        for name, value in fields.items():
            if not isinstance(value, str) or (name in ("title", "text", "assignee") and not value.strip()):
                raise refusal(f"{name} is a non-empty text" if name in ("title", "text", "assignee")
                              else f"{name} is a text")

    def send(self, method, path, body=None):
        try:
            return self.http.send(method, f"/repos/{self.repo}{path}", body)[0]
        except GitHubError as error:
            if error.reason == "missing":
                self.reachable()            # a 404 means "no such issue" only when the repository itself reads
            raise
        finally:
            self.forget()

    def readback(self, number):
        """The issue as it is now, after a write: a failed read leaves the effect unknown."""
        try:
            return self.read(number)
        except GitHubError as error:
            raise GitHubError(f"GitHub Issues: #{number} cannot be read back after the write ({error})",
                              error.status, error.reason, "unknown") from None

    def change(self, number, method, path, payload, applied, what):
        """One idempotent write to issue `number`, then the exact state read back: `applied(record)` must hold.
        The target is read first: a pull request answers the Issues API too, and a write must never reach it."""
        self.read(number)
        try:
            self.send(method, path, payload)
        except GitHubError as error:
            if error.write != "unknown":
                raise
            try:
                record = self.read(number)
            except GitHubError:
                raise error from None
            if applied(record):
                return record
            raise GitHubError(f"GitHub Issues: {what} of #{number} has an unknown effect (the read-back does not show "
                              "it, and a late or repeated change is not ruled out)", error.status, error.reason,
                              "unknown") from None
        record = self.readback(number)
        if not applied(record):
            raise mismatch(f"{what} of #{number} was accepted but the read-back differs")
        return record

    # ---- issues

    def newest(self):
        rows = self.http.get(f"/repos/{self.repo}/issues", {"state": "all", "sort": "created", "direction": "desc",
                                                            "per_page": 1})
        if not isinstance(rows, list) or (rows and not (isinstance(rows[0], dict)
                                                       and isinstance(rows[0].get("number"), int))):
            raise GitHubError("GitHub Issues: the newest issue cannot be read", reason="transient")
        return rows[0]["number"] if rows else 0

    def found_created(self, error, title, body, newest):
        """The issue a create of unknown effect made: exactly one new issue of ours with this title and body."""
        try:
            rows = self.http.get(f"/repos/{self.repo}/issues", {"state": "all", "sort": "created",
                                                                "direction": "desc", "per_page": 100})
            mine = self.me()["login"].lower()
        except GitHubError:
            raise error from None
        found = [row["number"] for row in rows if isinstance(row, dict) and "pull_request" not in row
                 and isinstance(row.get("number"), int) and row["number"] > newest and same(row.get("title"), title)
                 and same(row.get("body"), body) and (row.get("user") or {}).get("login", "").lower() == mine]
        if len(found) == 1:
            return found[0]
        raise GitHubError(f"GitHub Issues: the create has an unknown effect ({len(found)} matching new issues); "
                          "it is not sent again, check the issue list", error.status, error.reason, "unknown")

    def create(self, title, body, epic=None, labels=(), assignee=None, status=None, blocked_by=()):
        """A new card the next planning pass takes: its status is `status` or, when none is named, ready; a ready
        card gets what the planning port asks of one, the assignee when `issue_readiness` is `assigned_ready` (this
        login unless one is named) and the dispatch label in native status mode. `labels` are existing repository
        labels (never a status label), `assignee` a login, `blocked_by` the numbers of the issues that block it.
        Everything that can be refused, the generated values included, is refused or vetted before the first
        request; the card is handed back only after its title, body, state, labels and assignee are read back,
        and a failure after the issue exists is `partial` and names its number."""
        if epic is not None:
            raise refusal("create into an epic needs the parent edit, which this adapter does not do yet", "unsupported")
        return self.make(title, body, labels, assignee, status or "ready", blocked_by)

    def make(self, title, body, labels=(), assignee=None, status=None, blocked_by=()):
        """The issue of a create; with no `status` it is a bare issue, unassigned and with no labels."""
        self.text(title=title, body=body)
        labels, assignee, status, blockers = self.creation_fields(labels, assignee, status, blocked_by)
        in_labels = labels + ([self.repository_label(self.names[status])] if status and not self.native else [])
        payload = {"title": title, "body": body}
        if in_labels:
            payload["labels"] = in_labels
        if assignee:
            payload["assignees"] = [assignee]
        self.vetted(labels=in_labels, assignee=assignee or "", status=self.names[status] if status else "")
        newest = self.newest()
        try:
            made = self.send("POST", "/issues", payload)
        except GitHubError as error:
            if error.write != "unknown":
                raise
            number = self.found_created(error, title, body, newest)
        else:
            number = made.get("number") if isinstance(made, dict) else None
            if not isinstance(number, int) or isinstance(number, bool):
                raise GitHubError("GitHub Issues: the answer to the create names no issue", reason="transient",
                                  write="unknown")
        record = self.readback(number)
        if not (same(record["title"], title) and same(record["body"], body) and record["state"] == "open"
                and sorted(a["login"].lower() for a in record["assignees"]) == ([assignee.lower()] if assignee else [])
                and sorted(x["name"] for x in record["labels"]) == sorted(in_labels) and "pull_request" not in record):
            raise mismatch(f"#{number} was created but its read-back differs from what was sent; it is not a card")
        try:
            if status and self.native:
                self.set_status(number, status)
            for blocker in blockers:
                self.block(blocker, number)
        except GitHubError as error:
            raise GitHubError(f"GitHub Issues: #{number} was created but not finished ({error})", error.status,
                              error.reason, "partial") from None
        return number

    @property
    def native(self):
        return self.project.issue_status_mode == "native"

    def creation_fields(self, labels, assignee, status, blocked_by):
        """The labels, assignee, status and blockers of a create, checked before any request."""
        if isinstance(labels, str) or not all(isinstance(name, str) for name in labels):
            raise refusal("labels is a list of label names")
        if assignee is not None:
            self.text(assignee=assignee)
        if status is not None and status not in ISSUE_STATUSES:
            raise refusal(f"{status!r} is not one of {', '.join(ISSUE_STATUSES)}; nothing is written")
        labels = list(labels)
        if status == "ready":
            if self.project.issue_readiness == "assigned_ready" and assignee is None:
                assignee = self.me()["login"]
            if self.native:
                labels.append(self.project.issue_ready_label)
        for name in labels:
            if name.strip().casefold().startswith(STATUS_PREFIX) or self.is_status_label(name):
                raise refusal(f"{name!r} is a status label: pass `status`, which keeps exactly one")
        labels = list(dict.fromkeys(self.repository_label(name) for name in labels))
        if status and not self.native:
            self.repository_label(self.names[status])       # a status label the repository lacks refuses the create
        elif status:
            self.native_status_id(self.names[status])
        blockers = [self.number_of(number) for number in dict.fromkeys(blocked_by)]
        for number in blockers:
            self.read(number)
        return labels, assignee, status, blockers

    def create_group(self, title, body):
        return str(self.make(title, body))

    def edit(self, number, body=None, title=None):
        """The body, the title or both of one issue, in one write, read back."""
        number = self.number_of(number)
        fields = {name: value for name, value in (("body", body), ("title", title)) if value is not None}
        if not fields:
            raise refusal("an edit names a body or a title")
        self.text(**fields)
        self.change(number, "PATCH", f"/issues/{number}", fields,
                    lambda r: all(same(r[name], value) for name, value in fields.items()), "edit")

    def assign(self, number, assignee):
        """Adds `assignee` (a login) to the issue's assignees, read back."""
        number = self.number_of(number)
        self.text(assignee=assignee)
        mine = assignee.strip().lower()
        self.change(number, "POST", f"/issues/{number}/assignees", {"assignees": [assignee]},
                    lambda r: mine in {a["login"].lower() for a in r["assignees"]}, "assign")

    def block(self, blocker, blocked):
        """`blocker` blocks `blocked` (GitHub issue dependencies); repeating the call writes nothing."""
        blocker, blocked = self.number_of(blocker), self.number_of(blocked)
        if blocker == blocked:
            raise refusal(f"#{blocked} cannot block itself")
        blocking = self.read(blocker)
        self.read(blocked)
        self.forget()
        if blocker in [row["number"] for row in self.deps(blocked) if self.local(row)]:
            return
        what = f"the dependency of #{blocked} on #{blocker}"
        try:
            self.send("POST", f"/issues/{blocked}/dependencies/blocked_by", {"issue_id": blocking["id"]})
        except GitHubError as error:
            if error.write != "unknown":
                raise
            if blocker not in [row["number"] for row in self.deps(blocked) if self.local(row)]:
                raise GitHubError(f"GitHub Issues: {what} has an unknown effect (the read-back does not show it)",
                                  error.status, error.reason, "unknown") from None
            return
        if blocker not in [row["number"] for row in self.deps(blocked) if self.local(row)]:
            raise mismatch(f"{what} was accepted but the read-back differs")

    def rename(self, number, title):
        number = self.number_of(number)
        self.text(title=title)
        self.change(number, "PATCH", f"/issues/{number}", {"title": title}, lambda r: same(r["title"], title), "rename")

    def close(self, number, reason="completed"):
        number = self.number_of(number)
        if reason not in CLOSE_REASONS:
            raise refusal(f"an issue is closed as one of {', '.join(CLOSE_REASONS)}, not {reason!r}")
        self.change(number, "PATCH", f"/issues/{number}", {"state": "closed", "state_reason": reason},
                    lambda r: r["state"] == "closed" and r["state_reason"] == reason, "close")

    # ---- comments

    def found_comment(self, error, number, text, count):
        """The comment a post of unknown effect made: exactly one new comment of ours with this text."""
        try:
            rows = self.http.pages(f"/repos/{self.repo}/issues/{number}/comments")
            mine = self.me()["login"].lower()
        except GitHubError:
            raise error from None
        found = [row for row in rows[count:] if same(row.get("body"), text)
                 and (row.get("user") or {}).get("login", "").lower() == mine]
        if len(found) == 1:
            return found[0]
        raise GitHubError(f"GitHub Issues: the comment on #{number} has an unknown effect ({len(found)} matching "
                          "new comments); it is not sent again, check the thread", error.status, error.reason, "unknown")

    def comment(self, number, text):
        number = self.number_of(number)
        self.text(text=text)
        count = self.read(number, raw=True).get("comments")
        if not isinstance(count, int) or isinstance(count, bool):
            raise GitHubError(f"GitHub Issues: the comment count of #{number} is not readable", reason="transient")
        try:
            row = self.send("POST", f"/issues/{number}/comments", {"body": text})
        except GitHubError as error:
            if error.write != "unknown":
                raise
            row = self.found_comment(error, number, text, count)
        if not (isinstance(row, dict) and isinstance(row.get("id"), int)):
            raise GitHubError("GitHub Issues: the answer to the comment names no comment", reason="transient",
                              write="unknown")
        try:
            got = self.http.get(f"/repos/{self.repo}/issues/comments/{row['id']}")
        except GitHubError as error:
            raise GitHubError(f"GitHub Issues: the comment cannot be read back ({error})", error.status, error.reason,
                              "unknown") from None
        if not (isinstance(got, dict) and got.get("id") == row["id"] and same(got.get("body"), text)
                and isinstance(got.get("html_url"), str)):
            raise mismatch(f"the comment on #{number} was accepted but the read-back differs")
        return {"id": str(got["id"]), "body": got["body"], "url": got["html_url"]}

    # ---- labels and status

    def repository_label(self, name):
        """The repository's own spelling of an existing label; a label is never created from here."""
        wanted = name.strip().casefold()
        found = [row["name"] for row in self.labels() if row["name"].strip().casefold() == wanted]
        if not found:
            raise refusal(f"the label {name!r} does not exist in {self.repo}; it is not created from here")
        return found[0]

    def label(self, card_id, name):
        """Add an existing label, keeping the others. Status labels are set by `set_status` only."""
        try:
            number = self.number_of(int(str(card_id)))
        except ValueError:
            raise refusal(f"{card_id!r} is not an issue number") from None
        self.text(name=name)
        if name.strip().casefold().startswith(STATUS_PREFIX):
            raise refusal(f"{name!r} is a status label: set it with set_status, which keeps exactly one")
        name = self.repository_label(name)
        record = self.read(number)
        if name in [label["name"] for label in record["labels"]]:
            return
        self.change(number, "POST", f"/issues/{number}/labels", {"labels": [name]},
                    lambda r: name in [label["name"] for label in r["labels"]], "label")

    def is_status_label(self, name):
        return name.startswith(STATUS_PREFIX) or name.strip().casefold() in {n.strip().casefold()
                                                                              for n in self.names.values()}

    def set_status(self, number, status):
        """The issue's status: one mapped `status/*` label (`labels` mode) or its native status (`native`), never both."""
        number = self.number_of(number)
        if status not in ISSUE_STATUSES:
            raise refusal(f"{status!r} is not one of {', '.join(ISSUE_STATUSES)}; nothing is written")
        wanted = self.names[status]
        if self.project.issue_status_mode == "native":
            return self.set_native(number, wanted)
        self.vetted(status=wanted)
        target = self.repository_label(wanted)
        current = [label["name"] for label in self.read(number)["labels"]]
        after = [name for name in current if not self.is_status_label(name)] + [target]
        if sorted(current) == sorted(after):
            return
        self.change(number, "PUT", f"/issues/{number}/labels", {"labels": after},
                    lambda r: sorted(label["name"] for label in r["labels"]) == sorted(after), "status")

    def planning_statuses(self):
        """`[{id, name}]` the repository offers as issue statuses (`Repository.planningStatuses`), read once."""
        if getattr(self, "_planning", None) is None:
            owner, name = self.repo.split("/", 1)
            found, after, cursors = [], None, set()
            while True:
                data = self.http.graphql(STATUSES_QUERY, {"owner": owner, "name": name, "after": after,
                                                          "size": self.http.size})
                listed = (data.get("repository") or {}).get("planningStatuses")
                if not (isinstance(listed, dict) and isinstance(listed.get("nodes"), list)
                        and isinstance(listed.get("pageInfo"), dict)):
                    raise GitHubError("GitHub Issues: the repository statuses are not readable", reason="transient")
                for node in listed["nodes"]:
                    if not (isinstance(node, dict) and isinstance(node.get("id"), str)
                            and isinstance(node.get("name"), str)):
                        raise GitHubError("GitHub Issues: a repository status is incomplete", reason="transient")
                    found.append({"id": node["id"], "name": node["name"]})
                info = listed["pageInfo"]
                if not info.get("hasNextPage"):
                    break
                if not info.get("endCursor") or info["endCursor"] in cursors:
                    raise GitHubError("GitHub Issues: the repository statuses do not page", reason="transient")
                after = info["endCursor"]
                cursors.add(after)
            self._planning = found
        return self._planning

    def native_status_id(self, wanted):
        """The repository status (`{id, name}`) a configured name stands for, or a refusal before any write."""
        key = wanted.strip().casefold()
        found = [s for s in self.planning_statuses() if key in (s["name"].strip().casefold(), s["id"].strip().casefold())]
        if len(found) != 1:
            raise refusal(f"the status {wanted!r} is {'not offered by' if not found else 'ambiguous in'} {self.repo}; "
                          "nothing is written")
        return found[0]

    def native_status_of(self, node_id):
        data = self.http.graphql(STATUS_OF, {"id": node_id})
        node = data.get("node")
        if not (isinstance(node, dict) and "status" in node):
            raise GitHubError("GitHub Issues: the native status cannot be read back", reason="transient")
        return node["status"]

    def set_native(self, number, wanted):
        status = self.native_status_id(wanted)
        node_id = self.read(number).get("node_id")
        if not isinstance(node_id, str):
            raise GitHubError(f"GitHub Issues: #{number} has no node id", reason="transient")
        self.vetted(status=wanted)
        try:
            self.http.graphql(SET_STATUS, {"issue": node_id, "status": status["id"]}, write=True)
        except GitHubError as error:
            if error.write != "unknown":
                raise
            try:
                now = self.native_status_of(node_id)
            except GitHubError:
                raise error from None
            if not (isinstance(now, dict) and now.get("id") == status["id"]):
                raise GitHubError(f"GitHub Issues: the status of #{number} has an unknown effect (the read-back does "
                                  "not show it)", error.status, error.reason, "unknown") from None
        else:
            try:
                now = self.native_status_of(node_id)
            except GitHubError as error:
                raise GitHubError(f"GitHub Issues: the status of #{number} cannot be read back ({error})",
                                  error.status, error.reason, "unknown") from None
            if not (isinstance(now, dict) and now.get("id") == status["id"]):
                raise mismatch(f"the status of #{number} was accepted but the read-back differs")
        self.forget()
