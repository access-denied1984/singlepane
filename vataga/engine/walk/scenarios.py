"""The scenario reader (C3): which Gherkin scenarios a task's QA walks.

Two sources: the `## QA` section of the task body (every scenario in it) and the project's feature files (a scenario
only when its effective tags hold both the subject tag and the live tag). The parsing is `gherkin-official`'s: pickles
give the expanded outlines, the prepended Background steps, the inherited tags and the `And`/`But` resolution.

`Step.keyword` is the resolved kind in English in every dialect (`Given`, `When`, `Then`; `*` when the step has none),
so a consumer finds each Then step by it. A data table or doc string follows the step's text on its own lines.
"""
import re
from dataclasses import dataclass, field

from gherkin.dialect import Dialect
from gherkin.errors import CompositeParserException, ParserError
from gherkin.parser import Parser
from gherkin.pickles.compiler import Compiler

BODY_SOURCE = "body"
_HEADING = re.compile(r"^##[ \t]+QA[ \t]*$")
_NEXT_HEADING = re.compile(r"^##[ \t]")
_LANGUAGE = re.compile(r"^\s*#\s*language\s*:\s*(\S+)")
_ERROR_LINE = re.compile(r"^\((\d+):\d+\):\s*(.*)", re.S)
_OUTCOME = "Outcome"
_KEYWORDS = {"Context": "Given", "Action": "When", _OUTCOME: "Then"}  # pickle step type -> Step.keyword
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*(gherkin|cucumber)?[ \t]*$")


@dataclass(frozen=True)
class Step:
    keyword: str
    text: str


@dataclass(frozen=True)
class Scenario:
    name: str
    source: str
    steps: list[Step]
    tags: tuple[str, ...] = ()      # the effective tags (Feature, Rule, Scenario, Examples), `@` stripped, sorted, unique


@dataclass
class Selection:
    scenarios: list[Scenario] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class _LiteralCompiler(Compiler):
    """The library substitutes `<header>` with the header read as a regex: `(s)` stays unsubstituted, a lone `(` raises."""

    def _interpolate(self, name, variable_cells, value_cells):
        if name is not None:
            for header, value in zip(variable_cells, value_cells):
                name = name.replace(f"<{header['value']}>", value["value"])
        return name


def select(body: str, features: dict[str, str], subject_tag: str, live_tag: str) -> Selection:
    sel = Selection()
    wanted = {_tag(subject_tag), _tag(live_tag)}
    section, offset = _qa_section(body)
    if section is not None:
        _read(sel, BODY_SOURCE, section, offset, None)
    for path, text in features.items():
        _read(sel, path, text, 0, wanted)
    return sel


def _tag(name: str) -> str:
    return name if name.startswith("@") else "@" + name


def _qa_section(body: str) -> tuple[str | None, int]:
    """The lines under `## QA` up to the next `## ` heading, and the number of body lines before them."""
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if _HEADING.match(line):
            end = next((j for j in range(i + 1, len(lines)) if _NEXT_HEADING.match(lines[j])), len(lines))
            return "\n".join(_unfence(lines[i + 1:end])) + "\n", i + 1
    return None, 0


def _unfence(lines: list[str]) -> list[str]:
    """Blanks the markdown fences around Gherkin, keeping the line numbers. A bare fence counts only when it opens the
    section: further down it is a Gherkin doc string."""
    out, closing = list(lines), None
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    for i, line in enumerate(lines):
        if closing:
            if closing.match(line):
                out[i], closing = "", None
        elif (m := _FENCE.match(line)) and (m.group(2) or i == first):
            out[i], closing = "", re.compile(rf"^ {{0,3}}{m.group(1)}[`~]*[ \t]*$")
    return out


def _wrap(text: str) -> tuple[str, int]:
    """Section text without a Feature line gets one, so bare scenarios parse; returns the text and the line it took."""
    lines = text.split("\n")
    at = next((i for i, line in enumerate(lines) if line.strip() and not line.strip().startswith("#")), len(lines))
    # the parser reads the language only above everything else, and the Feature line only above the first keyword
    language = next((m.group(1) for m in map(_LANGUAGE.match, lines[:at]) if m), "en")
    dialect = Dialect.for_name(language)
    if dialect is None:  # unknown language: let the parser name it
        return text, 0
    feature_words = dialect.feature_keywords
    first = next((line.strip() for line in lines[at:] if line.strip() and not line.strip().startswith(("#", "@"))), "")
    if first.startswith(tuple(w + ":" for w in feature_words)):
        return text, 0
    lines.insert(at, feature_words[0] + ": QA")
    return "\n".join(lines), at + 1


def _read(sel: Selection, source: str, text: str, offset: int, wanted: set[str] | None) -> None:
    inserted = 0
    if wanted is None:
        text, inserted = _wrap(text)
    try:
        document = Parser().parse(text)
    except ParserError as e:
        sel.errors.extend(_parse_errors(source, e, offset, inserted))
        return
    # under the inserted Feature line, what is not a keyword parses as its description and would be dropped
    if inserted and (stray := document["feature"]["description"].strip()):
        sel.errors.append(f"{source}:{inserted + offset}: expected a scenario, got '{stray.splitlines()[0]}'")
        return
    document["uri"] = source
    for pickle in _LiteralCompiler().compile(document):
        if wanted is not None and not wanted <= {t["name"] for t in pickle["tags"]}:
            continue
        steps = [Step(_KEYWORDS.get(p["type"], "*"), _step_text(p)) for p in pickle["steps"]]
        if not any(p["type"] == _OUTCOME for p in pickle["steps"]):
            line = pickle["location"]["line"] - (1 if inserted and pickle["location"]["line"] > inserted else 0)
            sel.errors.append(f"{source}:{line + offset}: scenario '{pickle['name']}' has no Then step")
            continue
        tags = tuple(sorted({t["name"].lstrip("@") for t in pickle["tags"]}))
        sel.scenarios.append(Scenario(pickle["name"], source, steps, tags))


def _step_text(step: dict) -> str:
    """The step's text, then its data table or doc string as Gherkin writes them: they hold the expected values."""
    argument = step.get("argument") or {}
    lines = [step["text"]]
    if table := argument.get("dataTable"):
        lines += ["| " + " | ".join(_cell(c["value"]) for c in row["cells"]) + " |" for row in table["rows"]]
    if doc := argument.get("docString"):
        lines += ['"""' + doc.get("mediaType", ""), doc["content"], '"""']
    return "\n".join(lines)


def _cell(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n")


def _parse_errors(source: str, error: ParserError, offset: int, inserted: int) -> list[str]:
    parts = error.errors if isinstance(error, CompositeParserException) else [error]
    out = []
    for part in parts:
        m = _ERROR_LINE.match(str(part))
        if not m:
            out.append(f"{source}: {part}")
            continue
        line = int(m.group(1))
        if inserted and line > inserted:
            line -= 1
        out.append(f"{source}:{line + offset}: {m.group(2)}")
    return out
