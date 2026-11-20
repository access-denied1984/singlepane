"""Forgejo relations and claim: the edges between issues and who holds one, as a project's workflow uses them.

Mechanism only. What belongs to the project is passed in: how the parent is written in the issue body
(`ParentLine`) and the text of the claim/release comments (`Markers`). No status label, no guard of a status
change, no cascading close, no batch or queue rule lives here; a project applies its own rules before it calls.

Edges. Forgejo keeps one kind of edge, "A depends on B" (`/issues/A/dependencies`, seen from B as
`/issues/B/blocks`). The four directions are read from it:

  dependencies  what blocks the issue            (the edges of `/dependencies`, parent edges set aside)
  blocks        what the issue blocks            (the edges of `/blocks`, the parent edge set aside)
  parent        the issue named by the body line (`ParentLine`)
  children      the issues the issue depends on whose body names it as their parent

A parent is written twice: the body line of the child and the edge "parent depends on child". `set_parent`
changes both, in an order whose every stop is visible: the old edge goes first, the new edge next, the body
line last. A stop midway raises `PartialRelations` (it names the steps that landed); `diagnose` reports a body
line without its edge; the same `set_parent` call again finishes the move. Every write is read back.

Claim. The holder is the earliest claim comment of the issue after the last release, in comment-id order, so
two claims that race leave one holder: whoever's comment the server ordered first. A claim comment is read back
and the call answers with what the journal says, never with what it sent.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .forgejo_issues import Issues, Refused, _Carried, error

MAX_DEPTH = 1000        # a longer chain of parents or edges is not a tree any more: the walk refuses, never guesses


class ClaimLost(_Carried):
    """Marker: the issue is held by someone else (found before the write, or ordered first after it)."""


class MissingIssue(Refused):
    """Marker: the issue the call names is not on the server (HTTP 404)."""


class ClaimUnconfirmed(_Carried):
    """Marker: the claim comment was written and the journal could not be read back: the outcome is unknown.
    A repeat of the same claim by the same executor writes nothing when it did land."""


class PartialRelations(_Carried):
    """Marker: a multi-write change stopped after some writes landed. `attached` is the steps already done,
    `(name, detail)`; the same call again finishes the change."""


class RelationsUnconfirmed(_Carried):
    """Marker: a write was answered and the readback did not show it."""


def is_missing(failure: Exception) -> bool:
    return getattr(failure, "status", None) == 404


@dataclass(frozen=True)
class Markers:
    """The text of the journal comments: `<claim><executor>` and `<release><executor>`."""
    claim: str
    release: str


@dataclass(frozen=True)
class ParentLine:
    """The body line that names the parent: `pattern` has a group `number`, `template` has `{number}`.

    The line is looked for, written and removed only in the header, the lines before the first `## `."""
    pattern: str
    template: str

    def header_end(self, lines: list[str]) -> int:
        return next((i for i, line in enumerate(lines) if line.startswith("## ")), len(lines))

    def parse(self, body: str) -> int | None:
        lines = body.splitlines()
        for line in lines[:self.header_end(lines)]:
            found = re.fullmatch(self.pattern, line)
            if found:
                return int(found.group("number"))
        return None

    def render(self, body: str, parent: int | None) -> str:
        lines = body.splitlines()
        end = self.header_end(lines)
        kept = [line for line in lines[:end] if re.fullmatch(self.pattern, line) is None] + lines[end:]
        if parent is not None:
            kept.insert(0, self.template.format(number=parent))
        text = "\n".join(kept)
        if not text:
            return ""
        return text + "\n" if body.endswith("\n") or (parent is not None and not body) else text


@dataclass(frozen=True)
class View:
    parent: int | None
    children: tuple[int, ...]
    blockers: tuple[int, ...]
    blocks: tuple[int, ...]


class Relations:
    def __init__(self, issues: Issues, parent: ParentLine):
        self.issues = issues
        self.transport = issues.transport
        self.line = parent
        self.repo = issues.repo

    # -- reading: always fresh from the server ------------------------------------------------------------------

    def exists(self, number: int) -> dict[str, Any]:
        try:
            return self.issues.issue(number)
        except Refused:
            raise
        except Exception as exc:
            if is_missing(exc):
                raise error(self.transport, MissingIssue, f"#{number}: такой задачи нет", case="missing_issue",
                            params={"number": number}) from None
            raise

    def dependency_issues(self, number: int) -> list[dict[str, Any]]:
        return self.transport.pages(f"/issues/{number}/dependencies")

    def dependencies_of(self, number: int) -> set[int]:
        return {int(item["number"]) for item in self.dependency_issues(number)}

    def dependencies_if_present(self, number: int) -> set[int]:
        """Like `dependencies_of`, empty for an issue that is gone: a deleted old parent has no edge to remove."""
        try:
            return self.dependencies_of(number)
        except Exception as exc:
            if is_missing(exc):
                return set()
            raise

    def parent_if_present(self, number: int) -> int | None:
        try:
            return self.parent_of(number)
        except MissingIssue:
            return None                     # a deleted ancestor ends the chain

    def parent_of(self, number: int) -> int | None:
        return self.line.parse(self.exists(number).get("body") or "")

    def view(self, number: int) -> View:
        parent = self.parent_of(number)
        issues = self.dependency_issues(number)
        children = sorted(int(i["number"]) for i in issues if self.line.parse(i.get("body") or "") == number)
        blockers = sorted(int(i["number"]) for i in issues if self.line.parse(i.get("body") or "") != number)
        blocks = sorted(int(i["number"]) for i in self.transport.pages(f"/issues/{number}/blocks")
                        if int(i["number"]) != parent)
        return View(parent, tuple(children), tuple(blockers), tuple(blocks))

    def depends_transitively(self, start: int, target: int) -> bool:
        seen: set[int] = set()
        frontier = [start]
        while frontier:
            current = frontier.pop()
            if current == target and current != start:
                return True
            if current in seen:
                continue
            if len(seen) >= MAX_DEPTH:
                raise error(self.transport, Refused,
                            f"#{start}: цепочка зависимостей длиннее {MAX_DEPTH} задач, цикл не проверить",
                            case="dependency_depth", params={"number": start, "limit": MAX_DEPTH})
            seen.add(current)
            frontier.extend(self.dependencies_of(current))
        return False

    def diagnose(self, number: int) -> list[str]:
        """What the issue itself shows as a broken parent link: a body line without its edge (a stopped
        `set_parent`), a parent that also blocks the issue, two parent lines in the header.

        Not visible from here: an edge "P depends on the issue" with no body line, which is what a
        `set_parent` stopped after its link leaves for an issue that had no parent. It is the same edge as an
        ordinary blocker; `PartialRelations` names it at the time and the same `set_parent` call finishes it."""
        problems = []
        body = self.exists(number).get("body") or ""
        lines = body.splitlines()
        header = lines[:self.line.header_end(lines)]
        if sum(1 for line in header if re.fullmatch(self.line.pattern, line)) > 1:
            problems.append(f"#{number}: в шапке несколько строк родителя — действует первая")
        parent = self.line.parse(body)
        if parent is not None:
            try:
                self.exists(parent)
            except MissingIssue:
                problems.append(f"#{number}: родителя #{parent} из тела на сервере нет — назначить другого "
                                f"родителя или снять: set_parent(#{number}, None)")
            else:
                if number not in self.dependencies_of(parent):
                    problems.append(f"#{number}: родитель #{parent} назван в теле, ребра «#{parent} зависит от "
                                    f"#{number}» нет — повторить set_parent(#{number}, #{parent})")
            if parent in self.dependencies_of(number):
                problems.append(f"#{number}: родитель #{parent} одновременно блокирует её ребром — "
                                f"убрать блокер (remove_blocker(#{number}, #{parent}))")
        return problems

    # -- writing: each edge is read back; a lost answer is settled by the readback ----------------------------

    def edge(self, dependent: int, dependency: int, present: bool) -> None:
        meta = {"owner": self.repo.partition("/")[0], "repo": self.repo.partition("/")[2], "index": dependency}
        try:
            self.issues.write("POST" if present else "DELETE", f"/issues/{dependent}/dependencies", meta)
        except Exception:
            if (dependency in self.dependencies_of(dependent)) != present:
                raise
            # the edge is as wanted: the write landed and its answer did not, or another writer made the same
            # edge first. Either way the state asked for holds, and that is what the call promises.
            return
        if (dependency in self.dependencies_of(dependent)) != present:
            raise error(self.transport, RelationsUnconfirmed,
                        f"#{dependent}: ребро на #{dependency} {'не появилось' if present else 'не исчезло'} "
                        "по чтению сервера", case="edge_unconfirmed",
                        params={"dependent": dependent, "dependency": dependency, "present": present})

    def add_blocker(self, task: int, blocker: int) -> View:
        """`blocker` blocks `task`. Repeating the call is a no-op."""
        if blocker == task:
            raise error(self.transport, Refused, f"#{task} не может блокировать сама себя", case="block_self",
                        params={"task": task})
        task_parent, blocker_parent = self.parent_of(task), self.parent_of(blocker)
        if blocker == task_parent or blocker_parent == task:
            raise error(self.transport, Refused,
                        f"#{task} и #{blocker}: родитель и подзадача связаны через parent, не блокером",
                        case="block_parent_child", params={"task": task, "blocker": blocker})
        if blocker not in self.dependencies_of(task):
            if self.depends_transitively(blocker, task):
                raise error(self.transport, Refused, f"цикл: #{blocker} уже зависит от #{task}", case="block_cycle",
                            params={"task": task, "blocker": blocker})
            self.edge(task, blocker, True)
        return self.view(task)

    def remove_blocker(self, task: int, blocker: int) -> View:
        if self.parent_of(blocker) == task:
            raise error(self.transport, Refused, f"#{blocker} — подзадача #{task}: отвязывается через parent",
                        case="unblock_child", params={"task": task, "blocker": blocker})
        if blocker not in self.dependencies_of(task):
            raise error(self.transport, Refused, f"#{blocker} не блокирует #{task}", case="unblock_absent",
                        params={"task": task, "blocker": blocker})
        self.edge(task, blocker, False)
        return self.view(task)

    def set_parent(self, task: int, parent: int | None) -> View:
        """Makes `parent` the parent of `task` (None: no parent): the body line and the edge. Repeating the
        call, or repeating it after `PartialRelations`, finishes the change."""
        issue = self.exists(task)
        body = issue.get("body") or ""
        old = self.line.parse(body)
        if parent is not None:
            self.check_parent(task, parent)
        done: list[tuple[str, str]] = []

        def step(name: str, detail: str, action: Callable[[], None]) -> None:
            try:
                action()
            except Exception as failure:
                if not done:
                    raise
                raise error(self.transport, PartialRelations,
                            f"#{task}: шаг «{name}» не выполнен ({failure}); выполнено: "
                            + ", ".join(f"{n} {d}" for n, d in done)
                            + f" — повторить set_parent(#{task}, {'#' + str(parent) if parent else None})",
                            getattr(failure, "status", None), tuple(done), "partial_relations",
                            {"task": task, "step": name}) from failure
            done.append((name, detail))

        if old is not None and old != parent and task in self.dependencies_if_present(old):
            step("unlink", f"#{old}→#{task}", lambda: self.edge(old, task, False))
        if parent is not None and task not in self.dependencies_of(parent):
            step("link", f"#{parent}→#{task}", lambda: self.edge(parent, task, True))
        wanted = self.line.render(body, parent)
        if wanted != body:
            step("body", f"#{task}", lambda: self.write_body(task, wanted))
        self.verify_parent(task, parent, old)
        return self.view(task)

    def write_body(self, task: int, wanted: str) -> None:
        try:
            self.issues.set_body(task, wanted)
        except Exception:
            if (self.issues.issue(task).get("body") or "") != wanted:
                raise

    def verify_parent(self, task: int, parent: int | None, old: int | None) -> None:
        problems = []
        if self.parent_of(task) != parent:
            problems.append("строка родителя в теле")
        if parent is not None and task not in self.dependencies_of(parent):
            problems.append(f"ребро #{parent}→#{task}")
        if old is not None and old != parent and task in self.dependencies_if_present(old):
            problems.append(f"прежнее ребро #{old}→#{task} осталось")
        if problems:
            raise error(self.transport, RelationsUnconfirmed,
                        f"#{task}: чтение сервера не показало: " + ", ".join(problems),
                        case="parent_unconfirmed", params={"task": task, "problems": problems})

    def check_parent(self, task: int, parent: int) -> None:
        if parent == task:
            raise error(self.transport, Refused, f"#{task} не может быть родителем самой себе", case="parent_self",
                        params={"task": task})
        self.exists(parent)
        ancestor: int | None = parent
        steps = 0
        while ancestor is not None:
            if ancestor == task:
                raise error(self.transport, Refused, f"цикл: #{parent} — потомок #{task}", case="parent_cycle",
                            params={"task": task, "parent": parent})
            steps += 1
            if steps > MAX_DEPTH:
                raise error(self.transport, Refused,
                            f"#{parent}: цепочка родителей длиннее {MAX_DEPTH}, цикл не проверить",
                            case="parent_depth", params={"parent": parent, "limit": MAX_DEPTH})
            ancestor = self.parent_if_present(ancestor)
        if parent in self.dependencies_of(task):
            raise error(self.transport, Refused, f"#{parent} блокирует #{task}: сначала убрать блокер",
                        case="parent_blocks", params={"task": task, "parent": parent})
        if self.depends_transitively(task, parent):
            raise error(self.transport, Refused,
                        f"цикл: #{task} уже зависит от #{parent}, ребро «родитель зависит от подзадачи» его замкнёт",
                        case="parent_dependency_cycle", params={"task": task, "parent": parent})


class Claims:
    """Who holds an issue, by its comment journal. `markers` is the workflow's comment format."""

    def __init__(self, issues: Issues, markers: Markers):
        self.issues = issues
        self.transport = issues.transport
        self.markers = markers

    def journal(self, number: int) -> list[dict[str, Any]]:
        return sorted(self.issues.comments(number), key=lambda item: int(item["id"]))

    def holder(self, number: int) -> str | None:
        winner = None
        for comment in self.journal(number):
            text = (comment.get("body") or "").strip()
            if text.startswith(self.markers.release):
                winner = None
            elif text.startswith(self.markers.claim) and winner is None:
                winner = text.removeprefix(self.markers.claim).strip()
        return winner

    def check(self, executor: str) -> None:
        if not executor.strip() or executor != executor.strip() or "\n" in executor or "\r" in executor:
            raise error(self.transport, Refused, "исполнитель — одна непустая строка без краевых пробелов",
                        case="executor_line", params={"executor": executor})

    def readback(self, number: int, written: str) -> str | None:
        try:
            return self.holder(number)
        except Exception as failure:
            raise error(self.transport, ClaimUnconfirmed,
                        f"#{number}: {written} записано, журнал не прочитан ({failure}); исход неизвестен, "
                        "повторить тот же вызов", case="claim_unconfirmed",
                        params={"number": number, "written": written}) from None

    def claim(self, number: int, executor: str) -> str:
        """The executor holds the issue when this returns; `ClaimLost` when another does."""
        self.check(executor)
        holder = self.holder(number)
        if holder == executor:
            return executor
        if holder is not None:
            raise error(self.transport, ClaimLost, f"#{number} занята: {holder}", case="claimed",
                        params={"number": number, "holder": holder})
        written = self.markers.claim + executor
        try:
            self.issues.comment(number, written)
        except Exception as failure:
            now = self.readback(number, "claim (ответ потерян)")
            if now is None:
                raise failure from None          # nothing landed
        else:
            now = self.readback(number, "claim")
        if now != executor:
            raise error(self.transport, ClaimLost, f"#{number} занята: {now or 'журнал без держателя'}",
                        case="claimed", params={"number": number, "holder": now})
        return executor

    def release(self, number: int, executor: str) -> str | None:
        """Frees the issue; only the holder can. Returns the holder the journal shows after the release."""
        self.check(executor)
        holder = self.holder(number)
        if holder != executor:
            raise error(self.transport, Refused, f"#{number}: исполнитель {holder or 'не назначен'}, не {executor}",
                        case="not_holder", params={"number": number, "holder": holder, "executor": executor})
        try:
            self.issues.comment(number, self.markers.release + executor)
        except Exception as failure:
            now = self.readback(number, "release (ответ потерян)")
            if now == executor:
                raise failure from None          # nothing landed
            return now
        now = self.readback(number, "release")
        if now == executor:
            raise error(self.transport, RelationsUnconfirmed,
                        f"#{number}: release записан, журнал по-прежнему показывает {executor}",
                        case="release_unconfirmed", params={"number": number, "executor": executor})
        return now
