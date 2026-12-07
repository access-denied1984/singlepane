"""The journals the golden harness replays: the real ones of this machine (read only) and the synthetic ones kept in `journals/`."""
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from singlepane.engine.journal import state_root

JOURNALS = Path(__file__).parent / "journals"


@dataclass(frozen=True)
class Journal:
    source: str         # "real" | "synthetic"
    workflow: str
    name: str
    entries: list


def read(path: Path) -> list[dict]:
    """The entries of a journal file; a line that is not an object (a torn tail) is dropped, as the engine's reader does."""
    entries = []
    for line in path.read_text(encoding="utf-8").split("\n"):
        try:
            found = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict):
            entries.append(found)
    return entries


def from_scheme_engine(entries: list[dict]) -> bool:
    return any("scheme" in entry or entry.get("kind") == "scheme" for entry in entries)


def real_journals(state: Path | None = None) -> list[Journal]:
    """The task journals under `<state>/journal/` (default: the engine's state directory), workflow `task`: files named by a bare number
    (journal 0 is the daemon's notices). A journal the scheme engine wrote (it holds a `scheme` entry) is skipped: the oracle compares
    journals of the old engine only. Nothing is written."""
    base = (Path(state) if state is not None else state_root()) / "journal"
    found = []
    for file in sorted(base.rglob("*.jsonl")):
        if not re.fullmatch(r"[1-9]\d*", file.stem):
            continue
        entries = read(file)
        if not from_scheme_engine(entries):
            found.append(Journal("real", "task", file.stem, entries))
    return found


def synthetic_journals(root: Path = JOURNALS) -> list[Journal]:
    """`<root>/<workflow>/<scenario>.jsonl`, in the order of workflow then scenario."""
    return [Journal("synthetic", file.parent.name, file.stem, read(file)) for file in sorted(Path(root).glob("*/*.jsonl"))]


def prefixes(journal: Journal) -> Iterator[list[dict]]:
    """Every prefix of the journal, length 0 to n."""
    for length in range(len(journal.entries) + 1):
        yield journal.entries[:length]
