"""The scenario reader (C3): which Gherkin scenarios a task's QA walks.

Two sources: the `## QA` section of the task body (every scenario in it) and the project's feature files (a scenario
only when its effective tags hold both the subject tag and the live tag). The parsing is `gherkin-official`'s: pickles
give the expanded outlines, the prepended Background steps, the inherited tags and the `And`/`But` resolution.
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


@dataclass(frozen=True)
class Step:
    keyword: str
    text: str


@dataclass(frozen=True)
class Scenario:
    name: str
    source: str
    steps: list[Step]


@dataclass
class Selection:
    scenarios: list[Scenario] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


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
            return "\n".join(lines[i + 1:end]) + "\n", i + 1
    return None, 0


def _wrap(text: str) -> tuple[str, int]:
    """Section text without a Feature line gets one, so bare scenarios parse; returns the text and the line it took."""
    lines = text.split("\n")
    language = next((m.group(1) for m in map(_LANGUAGE.match, lines) if m), "en")
    dialect = Dialect.for_name(language)
    if dialect is None:  # unknown language: let the parser name it
        return text, 0
    feature_words = dialect.feature_keywords
    if any(line.strip().startswith(w + ":") for line in lines for w in feature_words):
        return text, 0
    at = next((i for i, line in enumerate(lines) if line.strip() and not line.strip().startswith("#")), len(lines))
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
    document["uri"] = source
    keywords = {}
    _keywords(document.get("feature") or {}, keywords)
    for pickle in Compiler().compile(document):
        if wanted is not None and not wanted <= {t["name"] for t in pickle["tags"]}:
            continue
        steps = [Step(keywords.get(p["astNodeIds"][0], ""), p["text"]) for p in pickle["steps"]]
        if not any(p["type"] == _OUTCOME for p in pickle["steps"]):
            line = pickle["location"]["line"] - (1 if inserted and pickle["location"]["line"] > inserted else 0)
            sel.errors.append(f"{source}:{line + offset}: scenario '{pickle['name']}' has no Then step")
            continue
        sel.scenarios.append(Scenario(pickle["name"], source, steps))


def _keywords(node, out: dict[str, str]) -> None:
    """Step id -> the keyword as written (`Тогда`, `And`), from the document tree."""
    if isinstance(node, dict):
        if "keywordType" in node and "id" in node:
            out[node["id"]] = node["keyword"].strip()
        for value in node.values():
            _keywords(value, out)
    elif isinstance(node, list):
        for item in node:
            _keywords(item, out)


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
