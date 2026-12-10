"""E6: every word of a `Feature:` or `Rule:` line is a glossary word or a plain word (`plain_words.txt`)."""
import re
from pathlib import Path

HERE = Path(__file__).parent
PRODUCT = HERE.parents[1] / "product"
GLOSSARY = PRODUCT / "glossary.md"
LINE = re.compile(r"^\s*(Feature|Rule):\s*(.*)$")
WORD = re.compile(r"[A-Za-z][A-Za-z'-]*")


def forms(word):
    """The word as written and without a plural or possessive ending."""
    word = word.lower()
    stem = re.sub(r"'s?$", "", word)
    return {word, stem, stem.removesuffix("es"), stem.removesuffix("s")}


def known_words(glossary_text, plain_text):
    """Single words of the glossary's words (a two-word entry gives both) and of the plain list (`#` starts a comment)."""
    known = set()
    table = [line for line in glossary_text.splitlines() if line.startswith("|")]
    for line in table[2:]:                      # after the header and its rule; the word is the first cell
        known.update(WORD.findall(line.strip("|").split("|")[0].lower()))
    for line in plain_text.splitlines():
        known.update(WORD.findall(line.split("#")[0].lower()))
    return known


def unknown(path, known):
    """`["file:line: word"]` for each word of the `Feature:` and `Rule:` lines of one file that is not known."""
    found = []
    for number, line in enumerate(path.read_text("utf-8").splitlines(), 1):
        if not (match := LINE.match(line)):
            continue
        text = re.sub(r"`[^`]*`", "", match.group(2))      # code in backticks is a name, not a word
        for word in WORD.findall(text):
            if not forms(word) & known:
                found.append(f"{path}:{number}: {word}")
    return found


def test_feature_and_rule_words_known():
    known = known_words(GLOSSARY.read_text("utf-8"), (HERE / "plain_words.txt").read_text("utf-8"))
    problems = [item for path in sorted(PRODUCT.rglob("*.feature")) for item in unknown(path, known)]
    shown = [item.replace(f"{PRODUCT.parent}/", "") for item in problems]     # `file:line: word`, from the repository root
    assert problems == [], "words not in product/glossary.md or tests/product/plain_words.txt:\n" + "\n".join(shown)


def test_unknown_word_reported(tmp_path):
    feature = tmp_path / "x.feature"
    feature.write_text("Feature: A task\n  Rule: A gizmo is not a task\n    Scenario: A zorp\n")
    known = known_words(GLOSSARY.read_text("utf-8"), "a\nis\nnot\n")
    assert unknown(feature, known) == [f"{feature}:2: gizmo"]


def test_plain_words_comments_and_forms(tmp_path):
    feature = tmp_path / "y.feature"
    feature.write_text("Feature: The tasks' heads\n  Rule: `code_name` stays\n")
    known = known_words(GLOSSARY.read_text("utf-8"), "the  # an article\nstays\n")
    assert unknown(feature, known) == []
