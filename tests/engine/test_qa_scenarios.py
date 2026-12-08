"""The scenario reader (singlepane/engine/qa_scenarios.py): which Gherkin scenarios a task's QA walks."""
from singlepane.engine.qa_scenarios import Scenario, Selection, Step, select

SUBJECT = "@subj"
LIVE = "@live"

BODY = """Intro text

## QA
Scenario: first
  Given a thing
  When it is used
  Then it works

Scenario: second
  When x
  Then y

## Other
Scenario: not mine
  Then nothing
"""


def feature(tags="@subj @live", extra="", body="Scenario: s\n    Given g\n    Then t\n"):
    return f"{tags}\nFeature: F\n{extra}  {body}"


def names(sel):
    return [s.name for s in sel.scenarios]


def test_section_scenarios_selected():
    sel = select(BODY, {}, SUBJECT, LIVE)
    assert sel.errors == []
    assert names(sel) == ["first", "second"]
    assert sel.scenarios[0] == Scenario("first", "body", [Step("Given", "a thing"), Step("When", "it is used"), Step("Then", "it works")])


def test_feature_example_needs_both_tags():
    feats = {
        "both.feature": feature("@subj @live"),
        "subject_only.feature": feature("@subj"),
        "live_only.feature": feature("@live"),
    }
    sel = select("", feats, SUBJECT, LIVE)
    assert [s.source for s in sel.scenarios] == ["both.feature"]


def test_other_subject_tag_not_selected():
    feats = {"other.feature": feature("@other @live")}
    sel = select("## QA\n", feats, SUBJECT, LIVE)
    assert sel == Selection([], [])


def test_tags_inherited_from_feature_rule_examples():
    text = """@subj
Feature: F
  @live
  Rule: R
    Scenario: from rule
      Then ok

  Rule: R2
    @subj
    Scenario Outline: outline
      Then <v>
      @live
      Examples:
        | v |
        | 1 |
      Examples:
        | v |
        | 2 |
"""
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert [(s.name, s.steps[0].text) for s in sel.scenarios] == [("from rule", "ok"), ("outline", "1")]


def test_outline_expanded_per_row():
    text = feature(body="Scenario Outline: o\n    When I add <a>\n    Then I see <b>\n    Examples:\n      | a | b |\n      | 1 | 2 |\n      | 3 | 4 |\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert [[st.text for st in s.steps] for s in sel.scenarios] == [["I add 1", "I see 2"], ["I add 3", "I see 4"]]


def test_background_prepended():
    text = feature(extra="  Background:\n    Given base\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert [(s.keyword, s.text) for s in sel.scenarios[0].steps] == [("Given", "base"), ("Given", "g"), ("Then", "t")]


def test_and_after_then_is_then():
    text = feature(body="Scenario: s\n    When w\n    And more\n    Then t\n    And also\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert [s.keyword for s in sel.scenarios[0].steps] == ["When", "And", "Then", "And"]
    onlyand = feature(body="Scenario: s\n    Then t\n    But not\n")
    assert select("", {"a.feature": onlyand}, SUBJECT, LIVE).errors == []


def test_scenario_without_then_is_error():
    text = feature(body="Scenario: lonely\n    Given g\n    And h\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert len(sel.errors) == 1 and "lonely" in sel.errors[0] and "a.feature" in sel.errors[0]
    assert sel.scenarios == []
    bad = select("## QA\nScenario: x\n  Given g\n", {}, SUBJECT, LIVE)
    assert len(bad.errors) == 1 and "x" in bad.errors[0]


def test_parse_error_names_source_and_line():
    sel = select("", {"bad.feature": "Feature: F\n  Scenario: s\n    Given g\n  Bogus line\n"}, SUBJECT, LIVE)
    assert sel.scenarios == []
    assert any(e.startswith("bad.feature:4") for e in sel.errors), sel.errors
    body = "text\n## QA\nScenario: s\n  Given g\n  Bogus line\n"
    sel = select(body, {}, SUBJECT, LIVE)
    assert any(e.startswith("body:5") for e in sel.errors), sel.errors


def test_language_comment_keywords():
    text = "# language: ru\n@subj @live\nФункция: Ф\n  Сценарий: с\n    Дано д\n    Тогда т\n"
    sel = select("", {"ru.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert [(s.keyword, s.text) for s in sel.scenarios[0].steps] == [("Дано", "д"), ("Тогда", "т")]
    body = "## QA\n# language: ru\nСценарий: с\n  Тогда т\n"
    assert select(body, {}, SUBJECT, LIVE).errors == []
