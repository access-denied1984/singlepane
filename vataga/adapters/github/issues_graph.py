"""The two edge writes of the GitHub Issues client: `block` (issue dependencies) and `set_parent` (sub-issues).

The graphs are kept apart: the blocker graph is walked and read back through `/dependencies/blocked_by` only, the
parent graph through `/parent` and `/sub_issues` only, so a pair that sits in both is judged once per graph. Before
the first request the numbers, the repository and both issues are read, a self link, a cycle, a second parent, a
blocker or parent of another repository or a pull request, and a graph that cannot be read to its end are refused.
After the request the exact edge is read back; a write that got no usable answer is read and judged, never sent a
second time (`write` is `partial` when GitHub accepted it but the read-back differs, `unknown` when it cannot be
told). The one write path is `Writes.send` for both.
"""
from .issues_transport import GitHubError
from .issues_writes import mismatch, refusal


def cycle(text):
    return refusal(f"{text} would make a cycle", "invalid")


class Graph:
    # ---- the walk

    def reaches(self, start, goal, next_of):
        """Whether `goal` is on a path from `start` over `next_of(number) -> [number]`; a node whose neighbours
        cannot be read to the end raises, so a half-read graph is never taken for a clean one."""
        seen, queue = {start}, [start]
        while queue:
            for number in next_of(queue.pop()):
                if number == goal:
                    return True
                if number not in seen:
                    seen.add(number)
                    queue.append(number)
        return False

    def parents_of(self, number):
        row = self.parent_row(number)
        return [] if row is None else [row["number"]]

    # ---- the one confirmed write

    def repository_id(self):
        self._repository = None             # a repository read made earlier proves nothing about it now
        return self.reachable()["repository"]["id"]

    def identified(self, number):
        """The issue `number` with its id: the identity every later check of the write compares against."""
        record = self.read(number)
        if not isinstance(record.get("id"), int) or isinstance(record["id"], bool):
            raise refusal(f"#{number} has no stable id, so an edge to it cannot be confirmed", "transient")
        return record

    def stable(self, sides, repository, text, write):
        """Raise unless the repository and every issue of `sides` (read before the write) are still the ones read."""
        if self.repository_id() != repository:
            raise GitHubError(f"GitHub Issues: {text}: the repository is not the one the write was validated in",
                              reason="conflict", write=write)
        for side in sides:
            if self.identified(side["number"])["id"] != side["id"]:
                raise GitHubError(f"GitHub Issues: {text}: #{side['number']} is no longer the issue it was read as",
                                  reason="conflict", write=write)

    def edge(self, what, method, path, payload, present, repository, sides):
        """One edge write through `send` between the issues `sides`, whose repository and ids are re-read before the
        request and after it. After a failed write the edge is read back and never sent again: it shows ->
        `partial`; it does not, or cannot be read -> `unknown`. Only a refusal before the request is `none`."""
        def holds():
            self.stable(sides, repository, what, "unknown")
            return present()
        self.stable(sides, repository, what, "none")
        try:
            self.send(method, path, payload)
        except GitHubError as error:
            try:
                found = holds()
            except GitHubError:
                raise GitHubError(f"GitHub Issues: {what} failed ({error}) and cannot be read back", error.status,
                                  error.reason, "unknown") from None
            if found:
                raise GitHubError(f"GitHub Issues: {what} failed ({error}) but the read-back shows it", error.status,
                                  error.reason, "partial") from None
            raise GitHubError(f"GitHub Issues: {what} has an unknown effect (the read-back does not show it, "
                              "and a late or repeated change is not ruled out)", error.status, error.reason,
                              "unknown") from None
        try:
            found = holds()
        except GitHubError as error:
            raise GitHubError(f"GitHub Issues: {what} cannot be read back ({error})", error.status, error.reason,
                              "unknown") from None
        if not found:
            raise mismatch(f"{what} was accepted but the read-back differs")

    # ---- dependencies

    def blocks(self, blocking, blocked):
        """Whether the dependency list of `blocked` holds the exact issue `blocking` (number and id); a list with a
        foreign or pull request row is refused whole."""
        return any(row["number"] == blocking["number"] and row.get("id") == blocking["id"]
                   for row in self.local_deps(blocked))

    def block(self, blocker, blocked):
        """`blocker` blocks `blocked` (GitHub issue dependencies); repeating the call writes nothing. Refused before
        any write: a self link, a missing issue or pull request, an issue without an id, a dependency list that holds a
        foreign or pull request row, and a blocker that `blocked` already leads to through the blockers of the
        blocker (a cycle, found by walking the dependency lists only)."""
        blocker, blocked = self.number_of(blocker), self.number_of(blocked)
        if blocker == blocked:
            raise refusal(f"#{blocked} cannot block itself")
        repository = self.repository_id()
        blocking, target = self.identified(blocker), self.identified(blocked)
        self.forget()
        if self.blocks(blocking, blocked):
            return
        if self.reaches(blocker, blocked, self.blockers):
            raise cycle(f"the dependency of #{blocked} on #{blocker}")
        self.edge(f"the dependency of #{blocked} on #{blocker}", "POST", f"/issues/{blocked}/dependencies/blocked_by",
                  {"issue_id": blocking["id"]}, lambda: self.blocks(blocking, blocked), repository,
                  [blocking, target])

    # ---- sub-issues

    def set_parent(self, child, parent, replace=False):
        """`parent` (an issue number) becomes the parent of `child`; `None` removes its parent. A child that has
        another parent is refused unless `replace` is true (then the sub-issue write replaces it). Refused before
        any write: a self link, a missing issue or pull request, and a parent that has `child` among its own
        ancestors (a cycle, found by walking the parent links only)."""
        child = self.number_of(child)
        if parent is not None:
            parent = self.number_of(parent)
        if not isinstance(replace, bool):
            raise refusal("replace is true or false")
        if child == parent:
            raise refusal(f"#{child} cannot be its own parent")
        repository = self.repository_id()
        sub = self.identified(child)
        above = None if parent is None else self.identified(parent)
        current = self.parent_row(child)
        if above is None:
            if current is None:
                return
            self.edge(f"the removal of the parent #{current['number']} of #{child}", "DELETE",
                      f"/issues/{current['number']}/sub_issue", {"sub_issue_id": sub["id"]},
                      lambda: self.parent_row(child) is None, repository, [sub, current])
            return
        if current is not None and (current["number"], current["id"]) == (above["number"], above["id"]):
            return
        if current is not None and not replace:
            raise refusal(f"#{child} already has the parent #{current['number']}; a replace is asked for by "
                          "`replace=True`", "conflict")
        if self.reaches(parent, child, self.parents_of):
            raise cycle(f"the parent #{parent} of #{child}")
        payload = {"sub_issue_id": sub["id"], **({"replace_parent": True} if current is not None else {})}

        def holds():
            row = self.parent_row(child)
            return row is not None and (row["number"], row["id"]) == (above["number"], above["id"])
        self.edge(f"the parent #{parent} of #{child}", "POST", f"/issues/{parent}/sub_issues", payload, holds,
                  repository, [sub, above])
