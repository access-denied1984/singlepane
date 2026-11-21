"""A project's card process as data: the `[statuses]` table of `projects/<name>.toml`, checked before any use.

Two forms of `[statuses]` exist. The flat one (`started = "in-progress"`, ...) maps harness events to tracker column
slugs and stays as it is for projects whose tracker keeps its own columns. The structured one has three tables:

  [statuses.events]               which definition plays which part (roles) and, optionally, the column events
  [statuses.definitions.<name>]   one table per status: label colour and text, open/closed rule, board section, ...
  [statuses.form]                 header lines, sections, markers and label scopes of a card

Nothing here names a project, a status or a header field: everything comes from the table. The checks are strict
and run before the first write: an unknown key, a wrong type, a reference to a status that is not defined, a missing
form key or a regular expression that does not compile stops the load with a `StatusesError` that names the key.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

OPEN, CLOSED, WHEN_DEPENDENCIES_CLOSE = "open", "closed", "when-dependencies-close"
STATES = (OPEN, CLOSED, WHEN_DEPENDENCIES_CLOSE)
TAKEABLE, WAITING, ACTIVE, EPICS = "takeable", "waiting", "active", "epics"
SECTIONS = (TAKEABLE, WAITING, ACTIVE, EPICS)
NEEDS = ("owner-question", "owner-or-first-open-question")
ROLES = ("takeable", "working", "batch", "epic", "idea", "owner")
COLUMN_EVENTS = ("started", "pr_open", "fix", "published", "merged")
TABLES = ("events", "definitions", "form")
NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")
FIELDS = {"color", "meaning", "state", "with_children", "section", "need", "need_text", "prepared"}

# form key -> kind: text; pattern (a regular expression); color; heading (`## ...`); lines (a list of header
# prefixes); headings (a list of `## ...`)
FORM_KEYS = {
    "id_pattern": "pattern", "title_separator": "text", "status_scope": "text", "module_scope": "text",
    "module_color": "color", "parent_pattern": "pattern", "parent_template": "text", "executor_prefix": "text",
    "executor_pattern": "pattern", "no_executor": "text", "execution_prefix": "text", "execution_started": "text",
    "execution_not_started": "text", "queue_prefix": "text", "batch_prefix": "text", "claim_prefix": "text",
    "release_prefix": "text", "owner_word_prefix": "text", "live_prefix": "text", "no_live": "text",
    "open_questions": "heading", "owner_question": "heading",
    "required_header": "lines", "required_sections": "headings", "template": "text",
}


class StatusesError(ValueError):
    pass


@dataclass(frozen=True)
class StatusDef:
    name: str
    color: str
    meaning: str
    state: str = OPEN
    with_children: bool = False
    section: str | None = None
    need: str | None = None
    need_text: str | None = None
    prepared: bool = False


@dataclass(frozen=True)
class Form:
    id_pattern: str
    title_separator: str
    status_scope: str
    module_scope: str
    module_color: str
    parent_pattern: str
    parent_template: str
    executor_prefix: str
    executor_pattern: str
    no_executor: str
    execution_prefix: str
    execution_started: str
    execution_not_started: str
    queue_prefix: str
    batch_prefix: str
    claim_prefix: str
    release_prefix: str
    owner_word_prefix: str
    live_prefix: str
    no_live: str
    open_questions: str
    owner_question: str
    required_header: tuple[str, ...]
    required_sections: tuple[str, ...]
    template: str


@dataclass(frozen=True)
class Statuses:
    events: Mapping[str, str]
    definitions: Mapping[str, StatusDef]
    form: Form

    def event(self, name: str) -> str:
        return self.events[name]

    @property
    def closing(self) -> frozenset[str]:
        return frozenset(d.name for d in self.definitions.values() if d.state == CLOSED)

    @property
    def with_children(self) -> tuple[str, ...]:
        return tuple(d.name for d in self.definitions.values() if d.with_children)

    @property
    def restart(self) -> tuple[str, ...]:
        """The statuses a card goes back to not started in: takeable and idea."""
        return (self.events["takeable"], self.events["idea"])


def is_structured(raw: Any) -> bool:
    """A `[statuses]` value is structured when it names one of the structured keys, whatever it holds there (a
    malformed one is then refused by `parse_statuses`, never taken for the flat form); a flat event map never has
    these keys (they are not events)."""
    return isinstance(raw, Mapping) and any(key in raw for key in TABLES)


def _fail(where: str, text: str) -> StatusesError:
    return StatusesError(f"statuses.{where}: {text}")


def _text(where: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(where, f"must be a non-empty string, not {value!r}")
    return value


def _flag(where: str, value: Any) -> bool:
    if type(value) is not bool:
        raise _fail(where, f"must be true or false, not {value!r}")
    return value


def _pattern(where: str, value: Any) -> str:
    _text(where, value)
    try:
        re.compile(value)
    except re.error as error:
        raise _fail(where, f"is not a regular expression ({error})") from None
    return value


def _color(where: str, value: Any) -> str:
    _text(where, value)
    if not COLOR_RE.fullmatch(value):
        raise _fail(where, f"must be #rrggbb, not {value!r}")
    return value


def _definition(name: str, raw: Any) -> StatusDef:
    where = f"definitions.{name}"
    if not NAME_RE.fullmatch(name):
        raise _fail(where, f"the name must match {NAME_RE.pattern}")
    if not isinstance(raw, Mapping):
        raise _fail(where, "must be a table")
    unknown = sorted(set(raw) - FIELDS)
    if unknown:
        raise _fail(where, f"unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(FIELDS))}")
    state = raw.get("state", OPEN)
    if state not in STATES:
        raise _fail(f"{where}.state", f"must be one of {', '.join(STATES)}, not {state!r}")
    section = raw.get("section")
    if section is not None and section not in SECTIONS:
        raise _fail(f"{where}.section", f"must be one of {', '.join(SECTIONS)}, not {section!r}")
    need = raw.get("need")
    if need is not None and need not in NEEDS:
        raise _fail(f"{where}.need", f"must be one of {', '.join(NEEDS)}, not {need!r}")
    need_text = _text(f"{where}.need_text", raw["need_text"]) if "need_text" in raw else None
    if need is not None and need_text is not None:
        raise _fail(where, "need and need_text exclude each other")
    return StatusDef(name, _color(f"{where}.color", raw.get("color")), _text(f"{where}.meaning", raw.get("meaning")),
                     state, _flag(f"{where}.with_children", raw.get("with_children", False)), section, need,
                     need_text, _flag(f"{where}.prepared", raw.get("prepared", False)))


def _form(raw: Any) -> Form:
    if not isinstance(raw, Mapping):
        raise _fail("form", "must be a table")
    missing = [key for key in FORM_KEYS if key not in raw]
    if missing:
        raise _fail("form", f"missing key(s) {', '.join(missing)}")
    unknown = sorted(set(raw) - set(FORM_KEYS))
    if unknown:
        raise _fail("form", f"unknown key(s) {', '.join(unknown)}")
    values: dict[str, Any] = {}
    for key, kind in FORM_KEYS.items():
        where, value = f"form.{key}", raw[key]
        if kind == "pattern":
            values[key] = _pattern(where, value)
        elif kind == "color":
            values[key] = _color(where, value)
        elif kind == "heading":
            values[key] = _text(where, value)
            if not value.startswith("## "):
                raise _fail(where, f"must start with '## ', not {value!r}")
        elif kind in ("lines", "headings"):
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
                raise _fail(where, "must be a list of non-empty strings")
            if kind == "headings" and not all(item.startswith("## ") for item in value):
                raise _fail(where, "every heading must start with '## '")
            values[key] = tuple(value)
        else:
            values[key] = _text(where, value)
    _consistent(values)
    return Form(**values)


def _overlap(first: str, second: str) -> bool:
    return first.startswith(second) or second.startswith(first)


def _consistent(values: dict[str, Any]) -> None:
    """The parts of the form that must agree with each other, so that what the executor writes it can read back."""
    if "number" not in re.compile(values["parent_pattern"]).groupindex:
        raise _fail("form.parent_pattern", "needs a group named number")
    try:
        composed = re.compile(rf"(?P<id>{values['id_pattern']}){re.escape(values['title_separator'])}(?P<name>.+)")
    except re.error as error:
        raise _fail("form.id_pattern", f"does not compose into the title pattern ({error})") from None
    if composed.groupindex.keys() != {"id", "name"}:
        raise _fail("form.id_pattern", "must not have named groups")
    try:
        line = values["parent_template"].format(number=1)
    except (KeyError, IndexError, ValueError) as error:
        raise _fail("form.parent_template", f"must be a format string with only {{number}} ({error!r})") from None
    found = re.fullmatch(values["parent_pattern"], line)
    if "{number}" not in values["parent_template"] or found is None or found.group("number") != "1":
        raise _fail("form.parent_template", "must render a line that parent_pattern reads back as the number")
    markers = ("claim_prefix", "release_prefix", "owner_word_prefix")
    for index, first in enumerate(markers):
        for second in markers[index + 1:]:
            if _overlap(values[first], values[second]):
                raise _fail(f"form.{second}", f"must not overlap {first} (one starts with the other)")
    lines = ("executor_prefix", "execution_prefix", "queue_prefix", "batch_prefix", "live_prefix")
    for index, first in enumerate(lines):
        for second in lines[index + 1:]:
            if _overlap(values[first], values[second]):
                raise _fail(f"form.{second}", f"must not overlap {first}: both are matched by the start of a header line")
    if values["execution_started"] == values["execution_not_started"]:
        raise _fail("form.execution_started", "must differ from execution_not_started")
    if _overlap(values["status_scope"], values["module_scope"]):
        raise _fail("form.module_scope", "must not overlap status_scope (one starts with the other)")
    executor = re.compile(values["executor_pattern"])
    if any(executor.fullmatch(text) for text in (" ", "a b", "a\n", "")):
        raise _fail("form.executor_pattern", "must match one word: no spaces, line breaks or empty text")
    if executor.fullmatch(values["no_executor"]):
        raise _fail("form.no_executor", "must not be a value that executor_pattern accepts")


def parse_statuses(raw: Any) -> Statuses:
    """The structured table as `Statuses`, or a `StatusesError` naming the key that is wrong."""
    if not isinstance(raw, Mapping):
        raise _fail("", "must be a table")
    unknown = sorted(set(raw) - set(TABLES))
    if unknown:
        raise _fail(unknown[0], f"unknown key(s) {', '.join(unknown)}; the structured form has "
                    f"{', '.join(TABLES)} (the flat event map cannot be mixed with it)")
    missing = [table for table in TABLES if not isinstance(raw.get(table), Mapping)]
    if missing:
        raise _fail(missing[0], f"missing table(s) {', '.join(missing)}")
    if not raw["definitions"]:
        raise _fail("definitions", "no definitions")
    definitions = {name: _definition(name, spec) for name, spec in raw["definitions"].items()}
    events = dict(raw["events"])
    for event, target in events.items():
        if event not in ROLES + COLUMN_EVENTS:
            raise _fail(f"events.{event}", f"unknown event; allowed: {', '.join(ROLES + COLUMN_EVENTS)}")
        if not isinstance(target, str) or target not in definitions:
            raise _fail(f"events.{event}", f"names {target!r}, which is not a definition")
    absent = [role for role in ROLES if role not in events]
    if absent:
        raise _fail("events", f"missing role(s) {', '.join(absent)}")
    epic, takeable, working = (definitions[events[role]] for role in ("epic", "takeable", "working"))
    if epic.state != WHEN_DEPENDENCIES_CLOSE:
        raise _fail(f"definitions.{epic.name}.state", f"the epic role needs {WHEN_DEPENDENCIES_CLOSE}")
    if not epic.with_children:
        raise _fail(f"definitions.{epic.name}.with_children", "the epic role needs with_children = true")
    if takeable.section != TAKEABLE:
        raise _fail(f"definitions.{takeable.name}.section", f"the takeable role needs section = {TAKEABLE!r}")
    if working.state != OPEN:
        raise _fail(f"definitions.{working.name}.state", "the working role needs state = open")
    return Statuses(events, definitions, _form(raw["form"]))
