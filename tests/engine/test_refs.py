"""References (C1): `<repository>#<prefix><id>`, the prefix and id pattern being settings of the workflow."""
from pathlib import Path

import pytest

from singlepane.engine import refs
from singlepane.engine.journal import Journal
from singlepane.engine.refs import Ref
from singlepane.engine.settings import Settings, SettingsError


def loaded_with(*extra):
    values = {"workflows.task.prefix": ("", "shipped"), "workflows.task.id_pattern": ("[1-9][0-9]*", "shipped"),
              "workflows.x.prefix": ("x-", "shipped"), "workflows.x.id_pattern": ("[0-9]+", "shipped"),
              "workflows.x.steps": (["a"], "shipped"), "workflows.task.steps": (["b"], "shipped")}
    for path, value in extra:
        values[path] = (value, "machine")
    return Settings(values, {"shipped": Path("defaults.toml"), "machine": Path("engine.toml")}, None)


def test_parse_an_empty_prefix_reference_is_a_task():
    assert refs.parse(loaded_with(), "o/r#12") == Ref("o/r", "task", "12")


def test_parse_keeps_slashes_of_the_repository_and_finds_the_prefix():
    found = refs.parse(loaded_with(), "a/b/c#x-7")
    assert found == Ref("a/b/c", "x", "7") and found.repository == "a/b/c"


@pytest.mark.parametrize("text", ["o/r#y-1", "o/r#12a", "o/r", "#12", "o/r#", "o/r#0", "o/r#012", "o/r#x-", "o/r#x-a"])
def test_parse_refuses_what_is_no_reference_and_names_the_text(text):
    with pytest.raises(ValueError) as error:
        refs.parse(loaded_with(), text)
    assert text in str(error.value)


def test_text_and_name_round_trip():
    loaded = loaded_with()
    for text, name in (("o/r#12", "12"), ("o/r#x-3", "x-3")):
        found = refs.parse(loaded, text)
        assert found.text() == text and found.name() == name
        assert refs.of_name(loaded, "o/r", name) == found


def test_journal_zero_is_no_reference():
    with pytest.raises(ValueError):
        refs.of_name(loaded_with(), "o/r", "0")
    with pytest.raises(ValueError):
        refs.of_name(loaded_with(), "o/r", "nonsense")


def test_prefixes_are_per_workflow():
    assert refs.prefixes(loaded_with(), "o/r") == {"task": "", "x": "x-"}


def test_a_prefix_that_is_a_prefix_of_another_is_a_settings_error():
    loaded = loaded_with(("workflows.y.prefix", "pr-"), ("workflows.y.id_pattern", "[0-9]+"),
                         ("workflows.z.prefix", "pr-x-"), ("workflows.z.id_pattern", "[0-9]+"))
    with pytest.raises(SettingsError) as error:
        refs.prefixes(loaded, "o/r")
    assert "pr-x-" in str(error.value)


def test_two_workflows_with_the_same_prefix_are_a_settings_error():
    with pytest.raises(SettingsError):
        refs.prefixes(loaded_with(("workflows.y.prefix", "x-"), ("workflows.y.id_pattern", "[0-9]+")), "o/r")


def test_a_prefix_must_be_lowercase_words_ending_in_a_dash():
    for bad in ("X-", "x", "1-", "-"):
        with pytest.raises(SettingsError):
            refs.prefixes(loaded_with(("workflows.x.prefix", bad)), "o/r")


def test_the_empty_prefix_needs_digits_not_starting_with_zero():
    with pytest.raises(SettingsError):
        refs.prefixes(loaded_with(("workflows.task.id_pattern", "[0-9]+")), "o/r")


def test_a_repository_may_override_a_prefix():
    loaded = loaded_with(("repositories.o/r.workflows.x.prefix", "xx-"))
    assert refs.prefixes(loaded, "o/r") == {"task": "", "x": "xx-"}
    assert refs.prefixes(loaded, "other") == {"task": "", "x": "x-"}


def test_journal_all_lists_references_and_the_notices_apart(tmp_path):
    for name in ("12", "x-3", "0"):
        Journal("o/r", name, root=tmp_path).append({"step": "s", "result": "ok"})
    assert Journal.all(tmp_path) == [("o/r", "12"), ("o/r", "x-3")]
    assert Journal.all(tmp_path, notices=True) == [("o/r", "0"), ("o/r", "12"), ("o/r", "x-3")]


def test_workflow_value_reads_the_repositorys_override_and_falls_back():
    loaded = loaded_with(("repositories.o/r.workflows.x.steps", ["c", "d"]))
    assert loaded.workflow_value("o/r", "x", "steps") == ["c", "d"]
    assert loaded.workflow_value("other", "x", "steps") == ["a"]
    assert loaded.workflow_value("o/r", "x", "missing") is None
