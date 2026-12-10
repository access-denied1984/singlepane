"""C1: `product/glossary.md` is the one glossary; its column `Name in code` names things that exist."""
import importlib
from pathlib import Path

import pytest

from vataga.engine import settings

ROOT = Path(__file__).resolve().parents[2]
GLOSSARY = ROOT / "product" / "glossary.md"
HEADER = ["Word", "Meaning", "Example", "Name in code"]
FORMS = ("module", "name", "setting")


def cells(line):
    """The cells of one table row; a `|` inside backticks is part of a cell."""
    out, cell, ticks = [], "", False
    for char in line.strip().strip("|") if line.strip().startswith("|") else line:
        if char == "`":
            ticks = not ticks
        if char == "|" and not ticks:
            out.append(cell.strip())
            cell = ""
        else:
            cell += char
    return out + [cell.strip()]


def rows(text):
    """`[(word, name in code)]` of the glossary table; ValueError when the table or a row is malformed."""
    lines = [line for line in text.splitlines() if line.startswith("|")]
    if not lines or cells(lines[0]) != HEADER:
        raise ValueError(f"the table header is not {' | '.join(HEADER)}")
    found = []
    for line in lines[2:]:
        row = cells(line)
        if len(row) != len(HEADER):
            raise ValueError(f"row {row[0]!r}: {len(row)} cells, not {len(HEADER)}")
        found.append((row[0].strip("*"), row[3]))
    return found


def resolve(item):
    """None when the item of a `Name in code` cell exists, else why not."""
    form, _, target = item.strip().strip("`").partition(":")
    if form not in FORMS or not target:
        return f"{item!r} is not one of module:<path>, name:<path>, setting:<key>"
    try:
        if form == "module":
            importlib.import_module(target)
        elif form == "name":
            module, _, attribute = target.rpartition(".")
            getattr(importlib.import_module(module), attribute)
        else:
            segments = settings.parse_key(target)
            if not (settings.leaf_of(segments) or settings.is_table(segments)):
                return f"{item!r}: the settings schema has no key {target}"
    except (ImportError, AttributeError, ValueError) as error:
        return f"{item!r}: {error}"
    return None


def problems(text):
    found = []
    for word, code in rows(text):
        if code == "—":
            continue
        for item in code.split(","):
            if (why := resolve(item)):
                found.append(f"row {word!r}: {why}")
    return found


def test_one_glossary():
    assert GLOSSARY.is_file()
    assert not (ROOT / "docs" / "glossary.md").exists()


def test_name_in_code_resolves():
    assert rows(GLOSSARY.read_text("utf-8"))
    assert problems(GLOSSARY.read_text("utf-8")) == []


def test_dash_allowed():
    table = "| Word | Meaning | Example | Name in code |\n|---|---|---|---|\n| **head** | the latest commit | | — |\n"
    assert problems(table) == []


def test_bad_form_fails():
    table = "| Word | Meaning | Example | Name in code |\n|---|---|---|---|\n| **head** | x | | foo |\n"
    [error] = problems(table)
    assert "head" in error and "foo" in error


def test_missing_target_fails():
    table = ("| Word | Meaning | Example | Name in code |\n|---|---|---|---|\n"
             "| **a** | x | | module:vataga.engine.nothing_here |\n| **b** | x | | setting:no.such.key |\n")
    assert len(problems(table)) == 2
