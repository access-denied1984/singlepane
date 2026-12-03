"""Every text's language is a setting per audience (docs/items.md §9)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from singlepane.core import kanban_run, language, modes, next_cards
from singlepane.settings import config
from singlepane.settings import workflow

ALL_DIFFERENT = {"owner": "en", "tracker": "de", "code": "fr", "colleagues": "es"}


def test_defaults_are_today_languages():
    assert config.language_settings({}) == {"owner": "ru", "tracker": "en", "code": "en", "colleagues": "en"}


@pytest.mark.parametrize("bad", [{"nobody": "en"}, {"owner": ""}, {"owner": 5}, {"owner": "xx"}, "en"])
def test_invalid_language_settings_name_the_problem(bad):
    with pytest.raises(config.ConfigError, match="language"):
        config.language_settings(bad)


def test_settings_layer_project_file_over_machine_file_over_shared(tmp_path):
    root = tmp_path / "config"
    (root / "projects").mkdir(parents=True)
    (root / "harness.toml").write_text('[language]\nowner = "en"\ntracker = "de"\ncode = "fr"\n')
    (root / "projects" / "sample.toml").write_text('[language]\ncode = "es"\n')
    machine = tmp_path / "machine.toml"
    machine.write_text(f'config_repo = "{root}"\n[pools.c]\nclient = "claude"\n[language]\ntracker = "it"\n'
                       '[projects.sample]\nrepo = "/repo"\nkey = "S"\n')
    loaded = config.load(machine, repo=root)
    assert loaded.projects["sample"].language == {"owner": "en", "tracker": "it", "code": "es", "colleagues": "en"}
    assert loaded.language["owner"] == "en"


def test_an_unknown_language_key_in_a_project_file_is_a_config_error(tmp_path):
    root = tmp_path / "config"
    (root / "projects").mkdir(parents=True)
    (root / "harness.toml").write_text("")
    (root / "projects" / "sample.toml").write_text('[language]\nowners = "en"\n')
    machine = tmp_path / "machine.toml"
    machine.write_text(f'config_repo = "{root}"\n[pools.c]\nclient = "claude"\n[projects.sample]\nrepo = "/r"\nkey = "S"\n')
    with pytest.raises(config.ConfigError, match="owners"):
        config.load(machine, repo=root)


def run_state():
    return {"worktree": "/w", "branch": "b", "base_sha": "x", "assessment": "/a.json", "worker": "w",
            "reviewer": "r", "ref": "NT-1", "question": "/q.txt"}


def fix_brief_with(settings):
    return kanban_run.fix_brief(SimpleNamespace(verify=None, language=settings),
                                {"number": 9, "title": "t", "baseRefName": "b", "threads": []}, run_state())


def line_starting(brief, start):
    return next(line for line in brief.splitlines() if line.startswith(start))


def test_the_fix_brief_names_the_language_of_each_text():
    brief = fix_brief_with(ALL_DIFFERENT)
    assert "## Languages" in brief
    assert "question.txt" in line_starting(brief, "- Owner")
    assert "English" in line_starting(brief, "- Owner")
    assert "de" in line_starting(brief, "- Tracker")
    assert "fr" in line_starting(brief, "- Code")
    assert "es" in line_starting(brief, "- Colleagues")
    assert "comment_owner" in brief and "did_owner" in brief
    assert "plain Russian" not in brief and "comment_ru" not in brief
    assert "plain English" in brief


def test_the_default_brief_keeps_russian_for_the_owner_and_english_elsewhere():
    brief = fix_brief_with(language.DEFAULTS)
    assert "plain Russian" in brief
    assert "Russian" in line_starting(brief, "- Owner")
    assert "English" in line_starting(brief, "- Colleagues")


def test_the_language_lines_name_every_audience():
    lines = kanban_run.language_lines(SimpleNamespace(language=ALL_DIFFERENT))
    text = "\n".join(lines)
    assert lines[0] == "## Languages"
    assert "English" in text and "de" in text and "fr" in text and "es" in text


RUN = {"pr_number": 492, "title": "wip: x [ACME-1]", "ref": "ACME-1",
       "said": {"T1": "alena: Use a map here (apps/a.ts:3)"}}


def test_the_owner_question_from_a_recorded_assessment_uses_the_owner_language():
    assessment = [{"thread": "T1", "verdict": "disagree", "why": "Slower.", "comment_owner": "replace the loop",
                   "did_owner": "the loop is faster, kept"},
                  {"thread": "T2", "verdict": "fixed", "why": "x"}]
    english = kanban_run.publish_question(RUN, assessment, "en")
    assert "The reviewer left 2 remarks" in english
    assert "replace the loop" in english and "the loop is faster, kept" in english
    assert "Yes — send the fixes" in english
    assert "Ревьюер" not in english
    russian = kanban_run.publish_question(RUN, assessment)
    assert russian.startswith("Ревьюер оставил 2 замечания")
    assert kanban_run.publish_title(RUN, "en") == "PR #492 “wip: x”: send the fixes and replies to the reviewer?"
    assert kanban_run.publish_title(RUN).endswith("отправить правки и ответы ревьюеру?")


def test_the_old_assessment_names_are_still_read():
    assessment = [{"thread": "T1", "verdict": "disagree", "why": "Slower.", "comment_ru": "заменить цикл",
                   "did_ru": "оставил цикл"}]
    text = kanban_run.publish_question(RUN, assessment)
    assert "заменить цикл" in text and "оставил цикл" in text
    both = [{"thread": "T1", "verdict": "disagree", "comment_ru": "old", "comment_owner": "new",
             "did_ru": "old", "did_owner": "new"}]
    text = kanban_run.publish_question(RUN, both)
    assert "new" in text and "old" not in text


def test_an_owner_item_is_found_by_either_did_name():
    assert kanban_run.asks_owner({"verdict": "disagree", "why": "", "did_owner": "the owner decision is needed"})
    assert kanban_run.asks_owner({"verdict": "disagree", "why": "", "did_ru": "Нужно решение владельца"})
    assert not kanban_run.asks_owner({"verdict": "disagree", "why": "no", "did_owner": "kept"})


def test_a_notify_line_uses_the_configured_owner_language():
    sent = []
    notify = language.localized(sent.append, "en")
    next_cards.run([(7, [])], lambda n: "Title", 0, 1, lambda n, on: None, notify, set(), lambda n: f"NT-{n}")
    assert sent == ["▶️ NT-7 “Title” started."]


def test_a_notify_line_without_settings_is_unchanged():
    sent = []
    next_cards.run([(7, [4, 5])], lambda n: "Title", 0, 1, lambda n, on: None, sent.append, set(), lambda n: f"NT-{n}")
    assert sent == ["▶️ NT-7 «Title» запущена, стопкой на PR #4, #5."]


def test_nested_fields_follow_the_language():
    text = language.say("sync_started", number=3, title="T", base="main", why=language.say("sync_conflict"))
    assert text == "ℹ️ PR #3 «T»: main не вливается сам (конфликт), отдал worker."
    assert text.render("en") == "ℹ️ PR #3 “T”: main does not merge by itself (conflict), handed to a worker."


def test_every_russian_message_has_an_english_one_with_the_same_fields():
    import string
    assert language.RU.keys() == language.EN.keys()
    for key in language.RU:
        def names(text):
            return {name for _, name, _, _ in string.Formatter().parse(text) if name}
        assert names(language.RU[key]) == names(language.EN[key]), key


def test_a_sweep_notifies_in_the_project_language(tmp_path):
    from singlepane.adapters.github.git_tools import TargetError
    project = SimpleNamespace(name="p", repo=str(tmp_path), delivery="pr", language={**language.DEFAULTS, "owner": "en"},
                              workflow=workflow.build())
    sent = []

    def no_release(project):
        raise TargetError("none")
    kanban_run.sweep([project], lambda repo: tmp_path, lambda p: None, sent.append, latest_release=no_release)
    assert sent == ["⛔ p: no release found (none); not opening or merging PRs."]


def test_the_mode_line_follows_the_language():
    tz = timezone(timedelta(hours=1))
    now = datetime(2026, 11, 19, 15, 0, tzinfo=tz)
    window = {"kind": "window", "start": "14:00", "end": "19:00", "every_min": 90, "max_active": 2}
    assert modes.describe(window, now, 1, None).startswith("окно 14:00–19:00, раз в 90 мин; в работе 1 из 2")
    assert modes.describe(window, now, 1, None, "en").startswith("window 14:00–19:00, every 90 min; 1 of 2 running")
    count, why = modes.allowed({"kind": "pause", "max_active": 2}, now, 0, None)
    assert count == 0 and why == "пауза: новые карточки не берутся"
    assert why.render("en") == "paused: no new cards are taken"


def test_the_machine_notifier_writes_owner_texts_in_the_machine_language(capsys):
    from singlepane import cli
    machine = SimpleNamespace(owner_channel=None, language={**language.DEFAULTS, "owner": "en"})
    cli.notifier(machine)(language.say("sync_done", number=1, title="T", target="main"))
    assert "[info] ℹ️ PR #1 “T”: main pulled in, the conflict is resolved." in capsys.readouterr().out
    cli.notifier(machine)(language.say("no_release", project="p", error="e"))
    assert "⛔ p: no release found (e)" in capsys.readouterr().err


def test_a_waiting_item_announcement_uses_the_project_owner_language(tmp_path, monkeypatch):
    from singlepane import cli
    from singlepane.core.items import Store
    store = Store(tmp_path)
    store.collect("pr:7", [dict(id="comment:1", subject="pr:7", source="conversation", ref="url", thread=None,
                                author="me", text="fix", created_at="now")])
    with store.locked("pr:7"):
        data = store.read("pr:7")
        data["items"][0]["waiting"] = [{"qid": "q1", "kind": "owner_question", "question": "Proceed?", "answer": None}]
        store.write("pr:7", data)
    monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path)
    project = SimpleNamespace(repo="repo", items={"announce": "notify"}, language={**language.DEFAULTS, "owner": "en"})
    sent = []
    cli.notify_items(SimpleNamespace(projects={"x": project}), sent.append)
    assert sent == ["waiting for you: pr:7 comment:1: Proceed? — answer: singlepane item answer …"]
