"""The scenario reader (vataga/engine/walk/scenarios.py): which Gherkin scenarios a task's QA walks."""
import pytest

from vataga.engine.walk.scenarios import Scenario, Selection, Step, select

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


def kinds(sel):
    return [(s.keyword, s.text) for s in sel.scenarios[0].steps]


def test_and_after_then_is_then():
    text = feature(body="Scenario: s\n    When w\n    And more\n    Then t\n    And also\n    But not\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert kinds(sel) == [("When", "w"), ("When", "more"), ("Then", "t"), ("Then", "also"), ("Then", "not")]


def test_step_without_a_kind_is_a_star():
    text = feature(body="Scenario: s\n    * first\n    Then t\n")
    assert kinds(select("", {"a.feature": text}, SUBJECT, LIVE)) == [("*", "first"), ("Then", "t")]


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
    text = "# language: ru\n@subj @live\nФункция: Ф\n  Сценарий: с\n    Дано д\n    Тогда т\n    И ещё\n"
    sel = select("", {"ru.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert kinds(sel) == [("Given", "д"), ("Then", "т"), ("Then", "ещё")]
    body = "## QA\n# language: ru\nСценарий: с\n  Тогда т\n"
    assert select(body, {}, SUBJECT, LIVE).errors == []


def test_data_table_kept_with_outline_values():
    text = feature(body="Scenario Outline: o\n    Then the list shows:\n      | name | note |\n      | <n>  | a\\|b |\n"
                        "    Examples:\n      | n   |\n      | one |\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert kinds(sel) == [("Then", "the list shows:\n| name | note |\n| one | a\\|b |")]


def test_doc_string_kept_with_outline_values():
    text = feature(body='Scenario Outline: o\n    Then the reply is:\n      """json\n      {"v": <v>}\n\n      end\n      """\n'
                        "    Examples:\n      | v |\n      | 7 |\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert kinds(sel) == [("Then", 'the reply is:\n"""json\n{"v": 7}\n\nend\n"""')]


@pytest.mark.parametrize("opening, closing", [("```gherkin", "```"), ("```", "```"), ("~~~cucumber", "~~~")])
def test_fenced_section_is_read(opening, closing):
    sel = select(f"## QA\n\n{opening}\nScenario: s\n  Then t\n{closing}\n", {}, SUBJECT, LIVE)
    assert sel.errors == []
    assert kinds(sel) == [("Then", "t")]


def test_fenced_section_keeps_line_numbers():
    sel = select("## QA\n```gherkin\nScenario: s\n  Given g\n  Bogus line\n```\n", {}, SUBJECT, LIVE)
    assert any(e.startswith("body:5:") for e in sel.errors), sel.errors


def test_backtick_doc_string_is_not_a_fence():
    sel = select("## QA\nScenario: s\n  Then t\n  ```\n  x\n  ```\n", {}, SUBJECT, LIVE)
    assert sel.errors == []
    assert kinds(sel) == [("Then", 't\n"""\nx\n"""')]


def test_later_language_comment_and_feature_line_do_not_steer_the_wrap():
    body = ('## QA\nScenario: s\n  # language: ru\n  Then t\n    """\n    Feature: quoted\n    # language: xx\n    """\n')
    sel = select(body, {}, SUBJECT, LIVE)
    assert sel.errors == []
    assert names(sel) == ["s"]


def test_section_with_its_own_tagged_feature_line():
    sel = select("## QA\n# note\n@x\nFeature: mine\n  Scenario: s\n    Then t\n", {}, SUBJECT, LIVE)
    assert sel.errors == []
    assert names(sel) == ["s"]


@pytest.mark.parametrize("header", ["time (s)", "a(", "x+y", "[n"])
def test_examples_header_is_substituted_literally(header):
    text = feature(body=f"Scenario Outline: o <{header}>\n    Then <{header}>\n      | <{header}> |\n"
                        f"    Examples:\n      | {header} |\n      | 5\\\\d |\n")
    sel = select("", {"a.feature": text}, SUBJECT, LIVE)
    assert sel.errors == []
    assert names(sel) == ["o 5\\d"]
    assert kinds(sel) == [("Then", "5\\d\n| 5\\\\d |")]


@pytest.mark.parametrize("lead", ["Scenaro: typo\n  Then lost\n", "Given g\nThen lost\n"])
@pytest.mark.parametrize("rest", ["", "\nScenario: fine\n  Then t\n"])
def test_section_text_before_the_first_scenario_is_error(lead, rest):
    sel = select(f"intro\n## QA\n\n# note\n{lead}{rest}", {}, SUBJECT, LIVE)
    assert len(sel.errors) == 1 and sel.errors[0].startswith("body:5:"), sel.errors
    assert sel.scenarios == []


def test_description_under_an_own_feature_line_is_allowed():
    sel = select("## QA\nFeature: mine\n  What it is about.\n  Scenario: s\n    Then t\n", {}, SUBJECT, LIVE)
    assert sel.errors == []
    assert names(sel) == ["s"]


@pytest.mark.parametrize("body, features, where", [
    ("x\n## QA\n\nScenario: lonely\n  Given g\n", {}, "body:4:"),
    ("## QA\n# note\n@a\nScenario: lonely\n  Given g\n", {}, "body:4:"),
    ("## QA\nFeature: mine\n  Scenario: lonely\n    Given g\n", {}, "body:3:"),
    ("", {"a.feature": feature(body="Scenario: lonely\n    Given g\n")}, "a.feature:3:"),
    ("", {"a.feature": feature(body="Scenario Outline: lonely\n    Given <v>\n    Examples:\n      | v |\n      | 1 |\n")},
     "a.feature:7:"),
])
def test_no_then_error_names_the_line(body, features, where):
    sel = select(body, features, SUBJECT, LIVE)
    assert len(sel.errors) == 1 and sel.errors[0].startswith(where), sel.errors


def test_scenario_tags_inherited():
    text = "@web\nFeature: F\n  @x\n  Rule: R\n    @live @task-12\n    Scenario: s\n      Given g\n      Then t\n"
    sel = select("", {"f.feature": text}, "@task-12", "@live")
    assert [s.tags for s in sel.scenarios] == [("live", "task-12", "web", "x")]
