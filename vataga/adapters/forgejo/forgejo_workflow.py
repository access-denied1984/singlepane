"""The card process of a Forgejo project, run from its data (`workflow_data.Statuses`).

One executor for every project that has a structured `[statuses]` table: it reads the statuses, the form and the
markers from the table and knows no project, status or header field by name. It sits on the three mechanisms below it
and adds only the rules: `Issues` (records and writes), `Relations` (parent and blocker edges) and `Claims` (who
holds a card). Nothing is written before the rule that allows it has been checked; a write is read back by the
mechanism that made it.

A status change is a short sequence of writes: the execution marker of the body, the status label, the state of the
card, the state of every epic above it (the cascade), the body again. A stop after the first write raises
`PartialTransition` with the steps that landed; calling the same method again finishes the change, and it adds
nothing to the journal: a claim or a release marker is written once, a state that already holds is not sent again,
and the cascade is walked again from the card up, so an epic chain that stopped midway is closed or opened as a
whole by the repeat.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import workflow_data as data
from .forgejo_issues import Issues, Refused, _Carried, error
from .forgejo_relations import ClaimLost, Claims, Markers, ParentLine, Relations

NUMBER_RE = re.compile(r"#?(?P<number>[1-9][0-9]*)")
BULLET_RE = re.compile(r"(?:[-*]|[0-9]+\.)\s+")


class Repeats(ValueError):
    """A body names a section or a header field twice: `kind` is "section" or "field", `key` its name."""

    def __init__(self, kind: str, key: str):
        super().__init__(f"{kind} {key} repeats")
        self.kind, self.key = kind, key


class PartialTransition(_Carried):
    """Marker: a multi-write change stopped after some writes landed. `attached` is the steps already done,
    `(name, detail)`; the same call again finishes the change."""


@dataclass(frozen=True)
class Neighbours:
    """What a card is tied to: its parent, its subtasks, what blocks it and what it blocks."""
    parent: Task | None
    children: tuple[Task, ...]
    blockers: tuple[Task, ...]
    blocks: tuple[Task, ...]


@dataclass(frozen=True)
class Task:
    number: int
    task_id: str | None
    name: str
    state: str
    statuses: tuple[str, ...]
    modules: tuple[str, ...]
    label_ids: tuple[int, ...]
    parent: int | None
    body: str

    @property
    def open(self) -> bool:
        return self.state == "open"

    @property
    def status_text(self) -> str:
        if not self.statuses:
            return "—"
        return self.statuses[0] if len(self.statuses) == 1 else "several: " + ", ".join(self.statuses)

    @property
    def reference(self) -> str:
        return f"{self.task_id or '—'} #{self.number} ({self.status_text})"

    @property
    def label(self) -> str:
        return self.task_id or f"#{self.number}"


def references(tasks: Sequence[Task]) -> str:
    return ", ".join(task.reference for task in tasks) if tasks else "—"


def header_end(lines: list[str]) -> int:
    return next((index for index, line in enumerate(lines) if line.startswith("## ")), len(lines))


def header_line(body: str, prefix: str) -> str | None:
    lines = body.splitlines()
    return next((line for line in lines[:header_end(lines)] if line.startswith(prefix)), None)


def header_field(body: str, prefix: str) -> str:
    line = header_line(body, prefix)
    return (line.removeprefix(prefix).strip() or "—") if line is not None else "—"


def section_lines(body: str, heading: str) -> list[str]:
    lines = body.splitlines()
    start = next((index for index, line in enumerate(lines) if line.strip() == heading), None)
    if start is None:
        return []
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")), len(lines))
    return [line.strip() for line in lines[start + 1:end] if line.strip()]


def heading_title(line: str) -> str | None:
    found = re.fullmatch(r"\s*#{2,}\s+(.*?)\s*:?\s*", line)
    return found.group(1).casefold() if found else None


def has_section(body: str, heading: str) -> bool:
    title = heading_title(heading)
    return any(heading_title(line) == title for line in body.splitlines())


def sections(body: str) -> dict[str, str]:
    """The body by `## ` heading, the header under the empty one; a repeated heading is a ValueError."""
    found: dict[str, list[str]] = {"": []}
    current, fenced = "", False
    for line in body.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if line.startswith("## ") and not fenced:
            current = line.strip()
            if current in found:
                raise Repeats("section", current)
            found[current] = []
        else:
            found[current].append(line)
    return {key: "\n".join(value).strip() for key, value in found.items()}


class Steps:
    """Records the writes of one change; a stop after the first of them is a `PartialTransition`."""

    def __init__(self, flow: Workflow, label: str, repeat: str):
        self.flow, self.label, self.repeat = flow, label, repeat
        self.done: list[tuple[str, str]] = []

    def __call__(self, name: str, detail: str, action: Callable[[], Any], record: bool = True) -> Any:
        try:
            result = action()
        except PartialTransition:
            raise
        except Exception as failure:
            if not self.done:
                raise
            raise error(self.flow.transport, PartialTransition,
                        f"{self.label}: step «{name}» failed ({failure}); done: "
                        + ", ".join(f"{n} {d}" for n, d in self.done) + f" — repeat {self.repeat}",
                        getattr(failure, "status", None), tuple(self.done), "partial_transition",
                        {"label": self.label}) from failure
        if record:
            self.done.append((name, detail))
        return result

    def read(self, action: Callable[[], Any]) -> Any:
        return self("read", "", action, record=False)


class Workflow:
    """`issues`: the records. `statuses`: the parsed table. `modules`: module name -> description (the labels of
    the module scope). `template`: the path of the card template that lists the placeholder lines."""

    def __init__(self, issues: Issues, statuses: data.Statuses, *, modules: dict[str, str] | None = None,
                 template: Path | str | None = None, batch_probe: Callable[..., bool] | None = None,
                 vet: Callable[[dict[str, str]], None] | None = None):
        self.batch_probe = batch_probe
        self.vet = vet          # checks the text a write is about to send; raises to stop it (a public tracker)
        self.issues, self.statuses, self.form = issues, statuses, statuses.form
        self.transport = issues.transport
        self.relations = Relations(issues, ParentLine(self.form.parent_pattern, self.form.parent_template))
        self.claims = Claims(issues, Markers(self.form.claim_prefix, self.form.release_prefix))
        self.modules = dict(modules or {})
        self.template = Path(template) if template else None
        self.title_re = re.compile(rf"(?P<id>{self.form.id_pattern}){re.escape(self.form.title_separator)}(?P<name>.+)")
        self.id_re = re.compile(self.form.id_pattern)
        self.executor_re = re.compile(self.form.executor_pattern)
        self.working = statuses.event("working")
        self.takeable_status = statuses.event("takeable")
        self.done_status = statuses.event("merged")
        self.idea_status = statuses.event("idea")
        self.owner_status = statuses.event("owner")

    # -- cards ------------------------------------------------------------------------------------------------

    @contextmanager
    def naming(self, **cards: Task | None) -> Iterator[None]:
        """A refusal of the relations layer names issues by number; it leaves here with the cards themselves too."""
        try:
            yield
        except Refused as refusal:
            refusal.params.update(cards)
            raise

    def refuse(self, text: str, case: str | None = None, **params: Any) -> Exception:
        return error(self.transport, Refused, text, case=case, params=params)

    def title_id(self, title: str) -> str | None:
        found = self.title_re.fullmatch(title)
        return found.group("id") if found else None

    @staticmethod
    def scoped(name: str, scope: str) -> str | None:
        return name.removeprefix(scope) if name.startswith(scope) else None

    def task_of(self, issue: dict[str, Any]) -> Task:
        title = issue.get("title") or ""
        parsed = self.title_re.fullmatch(title)
        labels = issue.get("labels") or []
        names = [label.get("name", "") for label in labels]
        body = issue.get("body") or ""
        return Task(number=int(issue["number"]), task_id=parsed.group("id") if parsed else None,
                    name=parsed.group("name") if parsed else title, state=issue.get("state", ""),
                    statuses=tuple(s for s in (self.scoped(n, self.form.status_scope) for n in names) if s is not None),
                    modules=tuple(m for m in (self.scoped(n, self.form.module_scope) for n in names) if m is not None),
                    label_ids=tuple(int(label["id"]) for label in labels), parent=self.relations.line.parse(body),
                    body=body)

    def task(self, number: int) -> Task:
        """The card as the server has it now."""
        return self.task_of(self.issues.issue(number))

    def tasks(self, state: str = "all") -> list[Task]:
        return [self.task_of(record) for record in self.issues.records(state)]

    def by_id(self, task_id: str) -> Task | None:
        found: list[Task] = []
        for cached in [record for record in self.issues.records() if self.title_id(record["title"]) == task_id]:
            try:
                issue = self.issues.issue(cached["number"])
            except Exception as failure:
                if getattr(failure, "status", None) == 404:
                    self.issues.forget(cached["number"])
                    continue
                raise
            if self.title_id(issue.get("title") or "") == task_id:
                found.append(self.task_of(issue))
        if len(found) > 1:
            raise self.refuse(f"{task_id}: several cards — " + ", ".join(f"#{task.number}" for task in found),
                              "several_cards", task_id=task_id, cards=found)
        return found[0] if found else None

    def find(self, reference: str) -> Task:
        number = NUMBER_RE.fullmatch(reference)
        if number:
            return self.task(int(number.group("number")))
        task = self.by_id(self.check_id(reference))
        if task is None:
            raise self.refuse(f"no card {reference}", "no_card", reference=reference)
        return task

    def resolve(self, reference: Task | int | str) -> Task:
        if isinstance(reference, Task):
            return self.task(reference.number)
        if isinstance(reference, int):
            return self.task(reference)
        return self.find(reference)

    def dependencies(self, task: Task) -> list[Task]:
        return [self.task_of(issue) for issue in self.relations.dependency_issues(task.number)]

    def dependents(self, task: Task) -> list[Task]:
        return [self.task_of(issue) for issue in self.transport.pages(f"/issues/{task.number}/blocks")]

    def neighbours(self, task: Task) -> Neighbours:
        dependencies = self.dependencies(task)
        children = tuple(item for item in dependencies if item.parent == task.number)
        blockers = tuple(item for item in dependencies if item.parent != task.number)
        blocks = tuple(item for item in self.dependents(task) if item.number != task.parent)
        parent = self.task(task.parent) if task.parent is not None else None
        return Neighbours(parent, children, blockers, blocks)

    def children_closed(self, epic: Task) -> tuple[int, int]:
        """(closed, all) among the subtasks of an epic, from the snapshot's edges."""
        records = self.issues.snapshot()
        found = [self.task_of(records[str(number)]) for number in records.get(str(epic.number), {}).get("deps") or []
                 if str(number) in records]
        children = [child for child in found if child.parent == epic.number]
        return sum(1 for child in children if not child.open), len(children)

    # -- checks, all before the first write -------------------------------------------------------------------

    def check_id(self, task_id: str) -> str:
        if self.id_re.fullmatch(task_id) is None:
            raise self.refuse(f"ID «{task_id}» does not match {self.form.id_pattern}", "bad_id", task_id=task_id,
                              pattern=self.form.id_pattern)
        return task_id

    def check_name(self, name: str) -> str:
        name = name.strip()
        if not name or "\n" in name or "\r" in name:
            raise self.refuse("the card name is one non-empty line", "bad_name")
        return name

    def check_status(self, status: str) -> str:
        if status not in self.statuses.definitions:
            raise self.refuse(f"status «{status}» is unknown; known: {', '.join(self.statuses.definitions)}",
                              "unknown_status", status=status, known=list(self.statuses.definitions))
        return status

    def check_executor(self, executor: str) -> str:
        if self.executor_re.fullmatch(executor) is None:
            raise self.refuse(f"executor «{executor}» does not match {self.form.executor_pattern}", "bad_executor",
                              executor=executor, pattern=self.form.executor_pattern)
        return executor

    def check_modules(self, modules: Sequence[str]) -> list[str]:
        unique = list(dict.fromkeys(modules))
        if not unique:
            raise self.refuse(f"at least one module is needed; known: {', '.join(self.modules)}", "need_module",
                              known=list(self.modules))
        unknown = [module for module in unique if module not in self.modules]
        if unknown:
            raise self.refuse(f"module {', '.join(unknown)} is unknown; known: {', '.join(self.modules)}",
                              "unknown_module", unknown=unknown, known=list(self.modules))
        return unique

    def placeholders(self) -> frozenset[str]:
        path = self.template
        try:
            if path is None:
                raise OSError("no template path")
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as failure:
            raise self.refuse(f"card template {path} cannot be read ({type(failure).__name__})", "template_unreadable",
                              path=path, reason=type(failure).__name__) from None
        parts = text.split("---\n", 2)
        body = parts[2] if text.startswith("---\n") and len(parts) == 3 else text
        return frozenset(line.strip() for line in body.splitlines()
                         if line.strip() and not line.startswith("## ") and not line.startswith(self.form.executor_prefix))

    def check_readiness(self, name: str, body: str) -> None:
        form, refusals = self.form, []
        missing = [prefix for prefix in form.required_header
                   if (header_line(body, prefix) or "").removeprefix(prefix).strip() == ""]
        if missing:
            refusals.append("the header has no " + ", ".join(f"«{prefix} …»" for prefix in missing) + " line")
        empty = [heading for heading in form.required_sections if not section_lines(body, heading)]
        if empty:
            refusals.append("sections are empty or missing: " + ", ".join(f"«{h.removeprefix('## ')}»" for h in empty))
        placeholders = self.placeholders()
        found = [line.strip() for line in body.splitlines() if line.strip() in placeholders]
        if found:
            refusals.append("template placeholder lines: " + "; ".join(f"«{line}»" for line in found))
        if refusals:
            raise self.refuse(f"{name}: not ready — " + "; ".join(refusals), "not_ready", name=name,
                              missing_header=missing, empty_sections=[h.removeprefix("## ") for h in empty],
                              placeholders=found, template=form.template)
        try:
            headers: set[str] = set()
            for line in sections(body)[""].splitlines():
                key, separator, _ = line.partition(":")
                if separator:
                    if key in headers:
                        raise Repeats("field", key)
                    headers.add(key)
        except Repeats as failure:
            raise self.refuse(f"{name}: preparation is not confirmed: {failure}", "not_confirmed", name=name,
                              kind=failure.kind, key=failure.key) from None

    def owner_question(self, body: str) -> str:
        lines = section_lines(body, self.form.owner_question)
        return BULLET_RE.sub("", lines[0], count=1) if lines else ""

    def first_question(self, body: str) -> str:
        for line in section_lines(body, self.form.open_questions):
            item = re.match(rf"^{BULLET_RE.pattern}(.*)$", line)
            text = item.group(1).strip() if item else ""
            if text and text != "—" and not text.startswith("~~"):
                return text
        return "—"

    def check_body(self, name: str, body: str, status: str) -> None:
        form, definition = self.form, self.statuses.definitions[status]
        questions, owner = form.open_questions, form.owner_question
        if has_section(body, questions) and (status in self.statuses.closing or definition.prepared):
            raise self.refuse(f"{name}: «{status}» with the section «{questions[3:]}» is not allowed — make its items "
                              f"in the card or move them to «{owner[3:]}» as one question",
                              "open_questions_status", name=name, status=status, questions=questions[3:],
                              owner=owner[3:])
        if has_section(body, owner) and status != self.owner_status:
            raise self.refuse(f"{name}: with the section «{owner[3:]}» the status is only {self.owner_status}; the "
                              f"owner's answer goes to the card as a line and the section is removed",
                              "owner_section_status", name=name, owner=owner[3:], owner_status=self.owner_status)
        if status == self.owner_status:
            items = [line for line in section_lines(body, owner) if re.match(BULLET_RE.pattern, line)]
            if not self.owner_question(body):
                raise self.refuse(f"{name}: {self.owner_status} needs the section «{owner[3:]}» with one question",
                                  "owner_needs_section", name=name, owner=owner[3:], owner_status=self.owner_status)
            if len(items) > 1:
                raise self.refuse(f"{name}: «{owner[3:]}» has {len(items)} items — one question is needed",
                                  "owner_items", name=name, owner=owner[3:], count=len(items))
        if definition.prepared:
            self.check_readiness(name, body)

    def check_text(self, name: str, body: str) -> None:
        if has_section(body, self.form.open_questions):
            raise self.refuse(f"{name}: the section «{self.form.open_questions[3:]}» is not in the template — make "
                              f"its items in the card or move them to «{self.form.owner_question[3:]}»",
                              "text_open_questions", name=name, questions=self.form.open_questions[3:],
                              owner=self.form.owner_question[3:])

    def check_transition(self, task: Task, status: str, dependencies: list[Task]) -> None:
        definition = self.statuses.definitions[status]
        children = [item for item in dependencies if item.parent == task.number]
        if children and not definition.with_children:
            raise self.refuse(f"{task.label} has subtasks ({references(children)}): allowed are "
                              f"{', '.join(self.statuses.with_children)}; the work goes in the subtasks",
                              "has_subtasks", label=task.label, children=children,
                              allowed=list(self.statuses.with_children))
        if status == self.working:
            blockers = [item for item in dependencies if item.open and item.parent != task.number
                        and not self.in_batch(item)]
            if blockers:
                raise self.refuse(f"{task.label} is blocked: " + references(blockers), "blocked", label=task.label,
                                  blockers=blockers)
        if status in self.statuses.closing:
            waiting = [item for item in dependencies if item.open]
            if waiting:
                raise self.refuse(f"{task.label} cannot be closed, open: " + references(waiting), "not_closable",
                                  label=task.label, waiting=waiting)

    def check_parent(self, parent: Task) -> Task:
        if not parent.open and parent.statuses != (self.done_status,):
            raise self.refuse(f"parent {parent.reference} is closed", "parent_closed", parent=parent)
        if len(parent.statuses) != 1 or parent.statuses[0] not in self.statuses.with_children:
            raise self.refuse(f"parent {parent.reference} cannot have subtasks: only "
                              f"{', '.join(self.statuses.with_children)} take them; set the status first",
                              "parent_not_epic", parent=parent, allowed=list(self.statuses.with_children))
        return parent

    def label_id(self, labels: dict[str, dict[str, Any]], name: str) -> int:
        label = labels.get(name)
        if label is None:
            raise self.refuse(f"label {name} is missing: reconcile the labels first", "label_missing", name=name)
        return int(label["id"])

    # -- body markers -----------------------------------------------------------------------------------------

    def with_execution(self, body: str, started: bool) -> str:
        form = self.form
        lines = body.splitlines()
        end = header_end(lines)
        header = [line for line in lines[:end] if not line.startswith(form.execution_prefix)]
        value = form.execution_started if started else form.execution_not_started
        return "\n".join([f"{form.execution_prefix} {value}", *header, *lines[end:]]) + "\n"

    def execution_started(self, body: str) -> bool:
        """Whether the header says the execution started; the header is read as the sections of a card read it
        (a fenced `## ` is not a heading), and a repeated heading is a refusal, as for a prepared card."""
        try:
            header = sections(body)[""].splitlines()
        except Repeats as failure:
            raise self.refuse(f"preparation is not confirmed: {failure}", "not_confirmed", name=None,
                              kind=failure.kind, key=failure.key) from None
        for line in header:
            if line.startswith(self.form.execution_prefix):
                return line[len(self.form.execution_prefix):].strip() not in ("", self.form.execution_not_started)
        return False

    @staticmethod
    def qa_checkpoint(task: Task) -> bool:
        return has_section(task.body, "## QA checkpoint")

    def checkpoint_scenario(self, task: Task) -> str:
        if section_lines(task.body, "## QA checkpoint") != ["pre-retirement"]:
            return ""
        return "\n".join(self.qa_scenario(task))

    def checkpoint_satisfied(self, blocker, batch, accepted):
        if not self.qa_checkpoint(blocker):
            return True
        scenario = self.checkpoint_scenario(blocker)
        return bool(accepted and scenario and batch and blocker.parent == batch.number
                    and accepted(blocker.number, self.batch_branch(batch), scenario))

    def qa_scenario(self, task: Task) -> list[str]:
        """The lines of the card's «QA» block: the scenario of the step `qa` and what counts as success. A card with no
        such block, or an empty one, has no step `qa`."""
        return section_lines(task.body, self.form.qa_heading)

    def execution_body(self, body: str, status: str) -> str:
        if status == self.working:
            return self.with_execution(body, True)
        if status in self.statuses.restart:
            return self.with_execution(body, False)
        return body

    def with_executor(self, body: str, executor: str | None) -> str:
        prefix = self.form.executor_prefix
        lines = body.splitlines()
        end = header_end(lines)
        line = prefix + (executor or self.form.no_executor)
        index = next((i for i, text in enumerate(lines[:end]) if text.startswith(prefix)), None)
        if index is None:
            lines.insert(1 if lines and self.relations.line.parse(lines[0]) is not None else 0, line)
        else:
            lines[index] = line
        return "\n".join(lines) + ("\n" if body.endswith("\n") or not body else "")

    # -- batches and readiness --------------------------------------------------------------------------------

    def epic_of(self, task: Task, tasks: list[Task] | None = None) -> Task | None:
        """The open epic the card is a subtask of: its batch. A card of no epic, or of a closed one, is delivered alone."""
        if task.parent is None:
            return None
        known = self.tasks() if tasks is None else tasks
        parent = next((item for item in known if item.number == task.parent), None)
        return parent if parent is not None and parent.open else None

    def batch_branch(self, epic: Task) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (epic.task_id or f"epic-{epic.number}").lower()).strip("-")
        return f"batch/{slug}"

    def batch_order(self, epic: Task, tasks: list[Task] | None = None) -> list[Task]:
        """The subtasks of the epic in the order their blockers allow, the lower number first among the free ones; the
        last one delivers the batch. A cycle among them is a refusal."""
        known = self.tasks() if tasks is None else tasks
        records = self.issues.snapshot()
        children = sorted((item for item in known if item.parent == epic.number), key=lambda item: item.number)
        numbers = {item.number for item in children}
        before = {item.number: {int(n) for n in records.get(str(item.number), {}).get("deps") or []} & numbers
                  for item in children}
        order: list[Task] = []
        while len(order) < len(children):
            placed = {item.number for item in order}
            free = [item for item in children if item.number not in placed and before[item.number] <= placed]
            if not free:
                raise self.refuse(f"{epic.reference}: the blockers of its subtasks make a cycle", "batch_cycle", epic=epic)
            order.append(free[0])
        return order

    def epics(self, tasks: list[Task]) -> list[Task]:
        """The open cards that have subtasks: an epic is a card with subtasks, not a status."""
        parents = {task.parent for task in tasks if task.parent is not None}
        return [task for task in tasks if task.open and task.number in parents]

    def section(self, tasks: list[Task], section: str) -> list[Task]:
        definitions = self.statuses.definitions
        parents = {task.parent for task in tasks if task.parent is not None}
        return [task for task in tasks if len(task.statuses) == 1 and task.statuses[0] in definitions
                and definitions[task.statuses[0]].section == section and task.number not in parents]

    def takeable(self, tasks: list[Task]) -> list[Task]:
        """The open cards of the takeable section whose every open blocker is in the batch of the card's epic."""
        known = self.tasks()
        records = self.issues.snapshot()
        found = []
        for task in self.section(tasks, data.TAKEABLE):
            if not task.open:
                continue
            deps = records.get(str(task.number), {}).get("deps")
            if deps is None:
                deps = [int(item["number"]) for item in self.relations.dependency_issues(task.number)]
            open_deps = [number for number in deps if records.get(str(number), {}).get("state") != "closed"]
            held = [number for number in open_deps
                    if not (str(number) in records and self.in_batch(self.task_of(records[str(number)]), known))]
            if not held:
                found.append(task)
        return found

    def in_batch(self, task: Task, tasks: list[Task] | None = None) -> bool:
        """Whether the card's work is already in its epic's batch branch: asked of Git by the adapter that has the
        repository (`batch_probe`); a workflow without one has no card in a batch."""
        return self.batch_probe is not None and self.batch_probe(self, task, tasks)

    def needed(self, task: Task) -> str:
        definition = self.statuses.definitions[task.statuses[0]]
        if definition.need == "owner-question":
            return self.owner_question(task.body)
        if definition.need == "owner-or-first-open-question":
            return self.owner_question(task.body) or self.first_question(task.body)
        return definition.need_text or "—"

    # -- state and cascade ------------------------------------------------------------------------------------

    def wanted_state(self, status: str, dependencies: list[Task]) -> str:
        return self.statuses.definitions[status].state

    def apply_state(self, task: Task, status: str, dependencies: list[Task], steps: Steps) -> Task:
        wanted = self.wanted_state(status, dependencies)
        if task.state != wanted:
            number = task.number
            task = self.task_of(steps("state", f"#{number} {wanted}", lambda: self.issues.set_state(number, wanted)))
        steps.read(lambda: self.settle_dependents(task, steps))
        return task

    def settle(self, task: Task, steps: Steps) -> Task:
        """A card with subtasks takes its status from them: `merged`'s word when everything it waits for is closed, the
        working status once a subtask is started or closed, the idea status before that."""
        if len(task.statuses) != 1 or task.statuses[0] not in (self.idea_status, self.working, self.done_status):
            return task
        dependencies = steps.read(lambda: self.dependencies(task))
        children = [item for item in dependencies if item.parent == task.number]
        if not children:
            return task
        started = (self.working, self.owner_status)
        if not any(item.open for item in dependencies):
            wanted = self.done_status
        elif any(not item.open or item.statuses[:1] in [(status,) for status in started + (self.done_status,)]
                 for item in children):
            wanted = self.working
        else:
            wanted = self.idea_status
        if task.statuses != (wanted,):
            task = self.replace_status(task, wanted, steps, self.issues.labels())
        return self.apply_state(task, wanted, dependencies, steps)

    def settle_epic(self, reference: Task | int | str) -> Task:
        """Brings a card with subtasks to the status its subtasks give it (the repair of a cascade nobody ran)."""
        task = self.resolve(reference)
        return self.settle(task, Steps(self, f"#{task.number}", f"settle_epic(#{task.number})"))

    def settle_dependents(self, task: Task, steps: Steps) -> None:
        for dependent in self.dependents(task):
            self.settle(dependent, steps)

    def replace_status(self, task: Task, status: str, steps: Steps, labels: dict[str, dict[str, Any]]) -> Task:
        scope, wanted = self.form.status_scope, self.label_id(labels, self.form.status_scope + status)
        issue = steps("label", f"#{task.number} {status}",
                      lambda: self.issues.replace_labels(task.number, lambda label: label.get("name", "").startswith(scope),
                                                         [wanted]))
        return self.task_of(issue)

    def patch_body(self, task: Task, body: str, steps: Steps, name: str = "body") -> Task:
        if body == task.body:
            return task
        return self.task_of(steps(name, f"#{task.number}", lambda: self.issues.set_body(task.number, body)))

    # -- writing ----------------------------------------------------------------------------------------------

    def vetted(self, **fields: str) -> None:
        """Hands the text a write will send, as rendered, to the check of the workflow; called before the write's
        first request, so a refusal leaves the tracker as it was."""
        if self.vet is not None:
            self.vet(fields)

    def set_status(self, reference: Task | int | str, status: str) -> Task:
        self.check_status(status)
        task = self.resolve(reference)
        dependencies = self.dependencies(task)
        self.check_transition(task, status, dependencies)
        self.check_body(task.label, task.body, status)
        labels = self.issues.labels()
        self.label_id(labels, self.form.status_scope + status)
        body = self.execution_body(task.body, status)
        self.vetted(body=body, label=self.form.status_scope + status)
        steps = Steps(self, f"#{task.number}", f"set_status(#{task.number}, {status!r})")
        if status in self.statuses.restart:
            task = self.patch_body(task, body, steps, "restart")
        updated = self.replace_status(task, status, steps, labels)
        updated = self.apply_state(updated, status, dependencies, steps)
        return self.patch_body(updated, body, steps)

    def claim(self, reference: Task | int | str, executor: str) -> Task:
        self.check_executor(executor)
        task = self.resolve(reference)
        if not task.open:
            raise self.refuse(f"{task.reference} is closed", "closed", task=task)
        if any(item.parent == task.number for item in self.dependencies(task)):
            raise self.refuse(f"{task.reference} has subtasks: the work goes in them", "epic_not_taken", task=task)
        if self.idea_status in task.statuses:
            raise self.refuse(f"{task.reference}: an idea is not taken — prepare it first (acceptance, "
                              f"{self.takeable_status})", "idea_not_taken", task=task,
                              takeable_status=self.takeable_status)
        dependencies = self.dependencies(task)
        self.check_transition(task, self.working, dependencies)
        self.check_body(task.label, task.body, self.working)
        labels = self.issues.labels()
        self.label_id(labels, self.form.status_scope + self.working)
        self.vetted(body=self.execution_body(self.with_executor(task.body, executor), self.working),
                    journal=self.form.claim_prefix + executor, label=self.form.status_scope + self.working)
        steps = Steps(self, f"#{task.number}", f"claim(#{task.number}, {executor!r})")
        try:
            steps("claim", executor, lambda: self.claims.claim(task.number, executor))
        except ClaimLost as lost:
            lost.params["task"] = task
            raise
        updated = self.replace_status(task, self.working, steps, labels)
        updated = self.apply_state(updated, self.working, dependencies, steps)
        return self.patch_body(updated, self.execution_body(self.with_executor(updated.body, executor), self.working),
                               steps)

    def released_by(self, number: int, executor: str) -> bool:
        """The last claim-or-release comment of the journal is the release by `executor`: a release that stopped
        after its marker."""
        last: tuple[str, str] | None = None
        for comment in self.claims.journal(number):
            text = (comment.get("body") or "").strip()
            if text.startswith(self.form.release_prefix):
                last = ("release", text.removeprefix(self.form.release_prefix).strip())
            elif text.startswith(self.form.claim_prefix):
                last = ("claim", text.removeprefix(self.form.claim_prefix).strip())
        return last == ("release", executor)

    def release(self, reference: Task | int | str, executor: str, status: str) -> Task:
        self.check_executor(executor)
        self.check_status(status)
        task = self.resolve(reference)
        holder = self.claims.holder(task.number)
        resumed = False
        if holder != executor:
            # a release that stopped after its marker: the journal ends with the marker and the card still names
            # the executor (the executor line is the last thing a release clears)
            if holder is None and self.released_by(task.number, executor) \
                    and header_field(task.body, self.form.executor_prefix) == executor:
                resumed = True
            else:
                raise self.refuse(f"{task.reference}: executor {holder or 'not assigned'}, not {executor}",
                                  "not_holder", task=task, holder=holder, executor=executor)
        dependencies = self.dependencies(task)
        self.check_transition(task, status, dependencies)
        self.check_body(task.label, self.with_executor(task.body, None), status)
        labels = self.issues.labels()
        self.label_id(labels, self.form.status_scope + status)
        body = self.execution_body(task.body, status)
        self.vetted(restart_body=body, body=self.execution_body(self.with_executor(task.body, None), status),
                    journal=self.form.release_prefix + executor, label=self.form.status_scope + status)
        steps = Steps(self, f"#{task.number}", f"release(#{task.number}, {executor!r}, {status!r})")
        if status in self.statuses.restart:
            task = self.patch_body(task, body, steps, "restart")
        if not resumed:
            steps("marker", executor, lambda: self.claims.release(task.number, executor))
        updated = self.replace_status(task, status, steps, labels)
        updated = self.apply_state(updated, status, dependencies, steps)
        return self.patch_body(updated, self.execution_body(self.with_executor(updated.body, None), status), steps)

    def set_body(self, reference: Task | int | str, body: str) -> Task:
        task = self.resolve(reference)
        self.check_text(task.label, body)
        text = self.relations.line.render(body, task.parent)
        if self.takeable_status in task.statuses:
            self.check_body(task.label, text, self.takeable_status)
        elif any(self.statuses.definitions[s].prepared for s in task.statuses if s in self.statuses.definitions):
            self.check_readiness(task.label, text)
        restart = any(status in self.statuses.restart for status in task.statuses)
        text = self.with_execution(text, False if restart else self.execution_started(task.body))
        self.vetted(body=text)
        return self.task_of(self.issues.set_body(task.number, text))

    def set_modules(self, reference: Task | int | str, modules: Sequence[str]) -> Task:
        task = self.resolve(reference)
        names = self.check_modules(modules)
        labels, scope = self.issues.labels(), self.form.module_scope
        wanted = [self.label_id(labels, scope + name) for name in names]
        self.vetted(labels="\n".join(scope + name for name in names))
        return self.task_of(self.issues.replace_labels(
            task.number, lambda label: label.get("name", "").startswith(scope), wanted))

    def rename(self, reference: Task | int | str, name: str) -> Task:
        task = self.resolve(reference)
        if task.task_id is None:
            raise self.refuse(f"#{task.number}: the title has no ID", "no_title_id", task=task)
        title = f"{task.task_id}{self.form.title_separator}{self.check_name(name)}"
        self.vetted(title=title)
        return self.task_of(self.issues.set_title(task.number, title))

    def create(self, task_id: str, name: str, status: str, body: str, modules: Sequence[str],
               parent: str | None = None, blocked_by: Sequence[str] = (), owner_word: str | None = None,
               extra_labels: Sequence[str] = ()) -> Task:
        """`extra_labels` are further existing repository labels; a status or module label has its own argument."""
        self.check_id(task_id)
        name = self.check_name(name)
        self.check_status(status)
        if owner_word is None or not owner_word.strip():
            raise self.refuse(f"{task_id}: a new card only by the owner word: owner_word=\"<the owner's words>\"",
                              "owner_word_needed", task_id=task_id)
        self.check_text(task_id, body)
        modules = self.check_modules(modules)
        labels = self.issues.labels()
        label_ids = [self.label_id(labels, self.form.status_scope + status)]
        label_ids += [self.label_id(labels, self.form.module_scope + module) for module in modules]
        extra = list(dict.fromkeys(extra_labels))
        for label in extra:
            if label.startswith((self.form.status_scope, self.form.module_scope)):
                raise self.refuse(f"label {label} is a status or module label: pass it as the status or a module",
                                  "scoped_label", name=label)
        label_ids += [self.label_id(labels, label) for label in extra]
        if self.by_id(task_id) is not None:
            raise self.refuse(f"card {task_id} already exists", "card_exists", task_id=task_id)
        parent_task = self.check_parent(self.find(parent)) if parent else None
        blockers = list({task.number: task for task in (self.find(ref) for ref in blocked_by)}.values())
        if parent_task is not None and parent_task.number in {task.number for task in blockers}:
            raise self.refuse("the parent cannot be a blocker of the same card", "parent_is_blocker")
        pending = Task(0, task_id, name, "open", (status,), tuple(modules), (), None, "")
        self.check_transition(pending, status, blockers)
        self.check_body(task_id, body, status)
        text = self.relations.line.render(self.execution_body(body, status), parent_task.number if parent_task else None)
        self.vetted(title=f"{task_id}{self.form.title_separator}{name}", body=text,
                    journal=self.form.owner_word_prefix + " ".join(owner_word.split()),
                    labels="\n".join([self.form.status_scope + status, *(self.form.module_scope + m for m in modules), *extra]))
        issue = self.issues.create(f"{task_id}{self.form.title_separator}{name}", text, label_ids)
        task = self.task_of(issue)
        steps = Steps(self, f"#{task.number}", f"by hand: finish the card #{task.number} (links, state, owner word)")
        steps.done.append(("create", f"#{task.number}"))
        if parent_task is not None:
            steps("parent", f"#{parent_task.number}→#{task.number}",
                  lambda: self.relations.edge(parent_task.number, task.number, True))
        for blocker in blockers:
            steps("blocker", f"#{blocker.number}→#{task.number}",
                  lambda blocker=blocker: self.relations.add_blocker(task.number, blocker.number))
        task = self.apply_state(task, status, blockers, steps)
        steps("owner word", f"#{task.number}",
              lambda: self.issues.comment(task.number, self.form.owner_word_prefix + " ".join(owner_word.split())))
        return task

    def set_parent(self, reference: Task | int | str, parent: Task | int | str | None) -> Task:
        task = self.resolve(reference)
        parent_task = self.resolve(parent) if parent is not None else None
        if parent_task is not None:
            self.check_parent(parent_task)
        new = parent_task.number if parent_task is not None else None
        with self.naming(task=task, parent=parent_task):
            self.relations.set_parent(task.number, new)
        steps = Steps(self, f"#{task.number}", f"set_parent(#{task.number}, {new!r})")
        steps.done.append(("parent", f"#{task.number}"))
        for number in dict.fromkeys(item for item in (task.parent, new) if item is not None):
            steps.read(lambda number=number: self.settle(self.task(number), steps))
        return self.task(task.number)

    def block(self, reference: Task | int | str, blocker: Task | int | str) -> Task:
        task, blocking = self.resolve(reference), self.resolve(blocker)
        with self.naming(task=task, blocker=blocking):
            self.relations.add_blocker(task.number, blocking.number)
        return self.settled(task)

    def unblock(self, reference: Task | int | str, blocker: Task | int | str) -> Task:
        task, blocking = self.resolve(reference), self.resolve(blocker)
        with self.naming(task=task, blocker=blocking):
            self.relations.remove_blocker(task.number, blocking.number)
        return self.settled(task)

    def settled(self, task: Task) -> Task:
        steps = Steps(self, f"#{task.number}", f"the same call (the epic #{task.number} is settled again)")
        steps.done.append(("edge", f"#{task.number}"))
        steps.read(lambda: self.settle(self.task(task.number), steps))
        return self.task(task.number)

    # -- labels: only on an explicit call ---------------------------------------------------------------------

    def reconcile_labels(self) -> list[tuple[str, str]]:
        """Makes the status and module labels match the data: creates, fixes colour/exclusivity/description,
        deletes a status label that no definition names when no card holds it. Never called by another method."""
        form = self.form
        existing = self.issues.labels()
        report = []
        for name, label in existing.items():
            status = self.scoped(name, form.status_scope)
            if status is None or status in self.statuses.definitions:
                continue
            holders = [task for task in self.tasks() if status in task.statuses]
            if holders:
                report.append((name, "лишний, у задач: " + ", ".join(f"#{task.number}" for task in holders)))
            else:
                self.issues.delete_label(int(label["id"]))
                report.append((name, "удалён"))
        wanted = [(form.status_scope + d.name, d.color, True, d.meaning) for d in self.statuses.definitions.values()]
        wanted += [(form.module_scope + module, form.module_color, False, text) for module, text in self.modules.items()]
        for name, color, exclusive, description in wanted:
            report.append((name, self.issues.ensure_label(name, color, exclusive, description)))
        return report
