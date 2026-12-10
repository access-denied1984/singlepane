"""The page (vataga/web): its sections, the fields it reads against the API's shapes, the offline text, the packaging,
the local listener serving it, and `engine open`. No JS runtime: the page is read as text."""
from vataga import shipped
import json
import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import api, api_json, chat, daemon, run, settings
from vataga.engine.inbox import Item
from vataga.engine.journal import Journal
from vataga.engine.refs import Ref
from tests.engine.test_api_server import ask, loaded, server  # noqa: F401  (fixtures)

WEB = Path(api.__file__).resolve().parent.parent / "web"
SECTIONS = ("tasks", "inbox", "report")


class Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sections, self.scripts, self.tags, self.tabs, self.tab_bars = [], [], set(), [], 0

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        self.tags.add(tag)
        if tag == "ion-tab-bar":
            self.tab_bars += 1
        if tag == "ion-tab-button":
            self.tabs.append(found.get("tab"))
        if tag == "section":
            self.sections.append(found.get("id"))
        if tag == "script":
            self.scripts.append(found.get("src"))


def test_index_is_the_ionic_frame_and_the_six_screens_are_modules():
    page = Ids()
    page.feed((WEB / "index.html").read_text())
    assert "ion-app" in page.tags and "main" in page.tags and not page.sections
    assert page.scripts and all(src and not re.match(r"\w+:|//", src) for src in page.scripts)
    assert "vendor/ionic/ionic.esm.js" in page.scripts and "app.js" in page.scripts
    assert "telegram.org" not in (WEB / "index.html").read_text()
    for name in SECTIONS:
        assert "export function register" in (WEB / "screens" / f"{name}.js").read_text(), name


def test_tab_bar():
    page = Ids()
    page.feed((WEB / "index.html").read_text())
    assert page.tab_bars == 1
    assert page.tabs == ["inbox", "tasks", "report", "settings"]


LOADED = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)


def shapes(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "read", lambda engine, ref, entries=None: SimpleNamespace(title="t", closed=False))
    row = daemon.Row("a/b#5", "t", "worker", "waiting", "2026-12-01 10:00", "out", "https://x/pr/1")
    task = SimpleNamespace(state="open", title="t")
    engine = SimpleNamespace(repository="a/b", state=tmp_path, loaded=LOADED, tracker=SimpleNamespace(task=lambda n: task))
    journal = Journal("a/b", "5", tmp_path)
    journal.append({"step": "worker", "result": "done"})
    loaded_ = SimpleNamespace(value={"queue.mode": "always", "queue.parallel": 1}.get)
    message = {"id": "m1", "text": "hi", "state": "queued", "reply": None, "session": None, "error": None}
    return {"TaskJson": api_json.task(row),
            "ItemJson": api_json.item(Item("a/b#5", "5", "t", "owner yes on merge", ["yes"], None, "", "abc"), "a/b#5@1"),
            "DetailJson": {**api_json.detail(engine, Ref("a/b", "task", "5", ""), journal.read(), "worker", None), "row": api_json.task(row)},
            "QueueJson": api_json.queue(loaded_, [row]),
            "ChatJson": chat.chat_json(engine, Ref("a/b", "task", "5", ""), message)}


def test_fields_are_a_subset_of_the_api_shapes(tmp_path, monkeypatch):
    fields = json.loads((WEB / "fields.json").read_text())
    produced = shapes(tmp_path, monkeypatch)
    for name, names in fields.items():
        if name in produced:        # ReportJson has no serializer yet: C2 alone fixes it
            assert set(names) <= set(produced[name]), name
    assert set(produced) <= set(fields)
    assert set(fields["ReportJson"]) <= {"week", "from", "to", "merged", "ended", "rounds", "owner_answers", "orchestrator_answers", "gave_up", "done", "limits", "stuck"}


def test_offline_text_in_api_js():
    text = (WEB / "api.js").read_text()
    for key in ("api.offline", "api.last_answer", "api.no_answer", "api.reopen", "api.http_error"):     # the texts are keys
        assert f'"{key}"' in text, key
    assert "vataga is offline" not in text
    assert "EventSource(base + \"/api/events?auth=\" + encodeURIComponent(state.auth))" in text
    assert "replaceState" in text
    for kind in ("journal", "queue", "chat", "settings", "reset"):    # events.frame names each event by its kind: onmessage never sees them
        assert f'"{kind}"' in text, kind
    assert "onmessage" not in text


def test_package_data_includes_web():
    data = tomllib.loads(Path(api.__file__).resolve().parents[2].joinpath("pyproject.toml").read_text())
    assert {"web/*", "web/*/*", "web/vendor/*/*"} <= set(data["tool"]["setuptools"]["package-data"]["vataga"])
    assert "web/*" in data["tool"]["setuptools"]["package-data"]["vataga"]
    assert data["project"]["dependencies"] == ["gherkin-official>=43.1"]  # the page adds none; the QA scenario reader parses Gherkin


def test_local_listener_serves_the_page_files(server):  # noqa: F811
    status, body, headers = ask(server.local_port, "/")
    assert status == 200 and b"<ion-app" in body and headers["Content-Type"].startswith("text/html")
    for name in ("app.js", "api.js", "style.css", "fields.json", "strings.js", "strings/en.json", "screens/tasks.js", "frame.js",
                 "vendor/LOCK", "vendor/ionic/ionic.esm.js", "vendor/ionic/svg/list-outline.svg"):
        assert ask(server.local_port, "/" + name)[0] == 200, name


def test_engine_open_starts_the_browser_at_the_fragment(loaded, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: seen.append(argv))
    monkeypatch.setattr(settings, "load", lambda *a, **k: loaded)
    assert cli.run_engine_open(SimpleNamespace(config=None)) == 0
    opener, url = seen[0]
    assert opener in ("xdg-open", "open")
    assert url == f"http://127.0.0.1:{loaded.value('api.port')}/#auth={api.token(loaded)}"


def text_files():
    """The page's own files: everything of `web` but `vendor/` (third-party, checked by its LOCK)."""
    found = [path for path in WEB.rglob("*") if path.is_file() and "vendor" not in path.relative_to(WEB).parts
             and path.suffix in (".html", ".js", ".css", ".json")]
    assert len(found) > 8
    return found


def test_page_loads_nothing_remote():
    for path in text_files():
        assert not re.search(r"https?://", path.read_text()), path.name


LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'|`((?:[^`\\]|\\.)*)`')
DOM_NAMES = {"Enter"}
CLASS_NAMES = re.compile(r"\bclass\s*:\s*$")
KEY_CALL = re.compile(r"\bt\(\s*$")


def texts_in(source):
    """String literals of a module that read as text (a letter and a space, a capital, or a non-ASCII letter) and are not
    the key of a `t(...)` call. A regex over the source: the page's modules keep to one style (no regex literals)."""
    found = []
    source = re.sub(r"(?s:/\*.*?\*/)|(?<=\s)//[^\n]*|^//[^\n]*", lambda match: " " * len(match.group()), source, flags=re.M)
    for match in LITERAL.finditer(source):
        if KEY_CALL.search(source[:match.start()]):
            continue
        value = next(group for group in match.groups() if group is not None)
        if CLASS_NAMES.search(source[:match.start()]) or re.fullmatch(r"\s*[a-z][a-z-]*\s*", value) or value in DOM_NAMES:     # a class list, or a padded one-word fragment of one
            continue
        value = re.sub(r"\$\{[^}]*\}", "", value)
        if re.search(r"[^\W\d_]", value) and (re.search(r"\s", value) or re.match(r"[A-Z]", value.strip()) or not value.isascii()):
            found.append(value)
    return found


def test_no_text_in_modules():
    assert texts_in('el("p", {}, "Nothing is asked of you.")') == ["Nothing is asked of you."]
    assert texts_in('el("p", {}, t("inbox.empty"))') == []
    assert texts_in('el("div", { class: "card" }, "step: " + x)') == ["step: "]
    assert texts_in('el("p", { placeholder: `Привет ${x}` })') == ["Привет "]
    assert texts_in('x(); // it\'s a comment, not text\nel("p", {}, t("a.b"))') == []
    assert texts_in('x();\nel("p", {}, "Visible")  // it\'s a comment') == ["Visible"]
    assert texts_in('SP.get("/api/tasks" + SP.ref(ref)); el("div", { class: "row grow" }, " · ")') == []
    for name in SECTIONS:
        source = (WEB / "screens" / f"{name}.js").read_text()
        assert texts_in(source) == [], name


def test_strings_have_the_same_keys():
    en = json.loads((WEB / "strings" / "en.json").read_text())
    ru = json.loads((WEB / "strings" / "ru.json").read_text())
    assert set(en) == set(ru)
    assert all(isinstance(value, str) and value.strip() for table in (en, ru) for value in table.values())
    for key in en:      # the same {placeholders} in both languages
        assert sorted(re.findall(r"\{(\w+)\}", en[key])) == sorted(re.findall(r"\{(\w+)\}", ru[key])), key


def used_keys():
    keys = set()
    for path in [*WEB.glob("*.js"), *(WEB / "screens").glob("*.js")]:
        keys |= set(re.findall(r'\bt\(\s*"([\w.]+)"', path.read_text()))
    keys |= set(re.findall(r'data-t="([\w.]+)"', (WEB / "index.html").read_text()))
    return keys


def test_every_key_the_page_uses_is_in_the_table():
    en = json.loads((WEB / "strings" / "en.json").read_text())
    assert used_keys() and used_keys() <= set(en), used_keys() - set(en)
    assert "error.options" in used_keys()      # frame.js is scanned too


def node_json(script, *args):
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run the page's script")
    done = subprocess.run([node, str(Path(__file__).with_name(script)), *map(str, args)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_frame_exports():
    found = node_json("page_frame_exports.js", WEB)
    assert found == {name: "function" for name in ("el", "button", "guard", "notice", "footer", "makePages")}


def test_api_texts_follow_the_language_table():
    ru = json.loads((WEB / "strings" / "ru.json").read_text())
    found = node_json("page_strings.js", WEB)
    assert found["offline_no_answer"] == ru["api.offline"].replace("{last}", ru["api.no_answer"])
    assert found["offline_last"] == ru["api.offline"].replace("{last}", ru["api.last_answer"].replace("{time}", "10:30"))
    assert found["forbidden"] == ru["api.reopen"]
    assert found["http_error"] == ru["api.http_error"].replace("{status}", "500")
    assert found["fallback"] == "Back" and found["placeholder"] == "a 7 b"


def test_a_settings_event_reaches_both_page_instances():
    found = node_json("page_strings.js", WEB)
    assert found["settings"] == [[["settings", {"kind": "settings", "seq": 1}]], [["settings", {"kind": "settings", "seq": 1}]]]


@pytest.fixture(scope="module")
def settings_screen():
    return node_json("page_settings.js", WEB)


def test_field_builder_picks_one_widget_per_kind(settings_screen):
    found = settings_screen["widgets"]
    assert found["queue.parallel"] == "number" and found["queue.mode"] == "select" and found["roles.worker.models"] == "list"
    assert found["telegram.owners"] == "list" and found['repositories."o/r".base_order'] == "json"
    assert found['workflows.task.edges."merge: behind".to'] == "text" and found["agents.claude.env.X"] == "text"
    assert found["repository_defaults.merge_waits_for_threads"] == "toggle"
    assert found["telegram.token_file"] == "readonly" and found["web.public_readonly"] == "readonly"
    assert settings_screen["description"] == "Seconds between polls."


def test_field_builder_gives_the_reason_of_a_read_only_field(settings_screen):
    assert settings_screen["secret_reason"] == "settings.reason.secret"
    assert settings_screen["phone_reason"] == "settings.reason.phone"
    assert settings_screen["not_editable_reason"] == "settings.reason.not_editable"


def test_field_builder_parses_and_refuses_input(settings_screen):
    assert settings_screen["parse_int_bad"] == "settings.error.min"
    assert settings_screen["parse_int_ok"] == 4 and settings_screen["parse_list_ints"] == [5, 6]
    assert settings_screen["parse_json_bad"] == "settings.error.json"


def test_settings_root_has_the_four_groups_and_search_finds_both_poll_keys(settings_screen):
    assert settings_screen["root_groups"] == [True] * 4
    assert settings_screen["search_paths"] == ["daemon.poll_interval", "daemon.quiet_poll_interval"]


def test_a_saved_change_toasts_with_undo_and_undo_restores(settings_screen):
    assert settings_screen["put_set"] == {"version": "v1", "set": {"queue.parallel": 5}}
    assert settings_screen["toast_text"] and settings_screen["has_undo"]
    assert settings_screen["toast_after_event"]
    assert settings_screen["undo_put"]["set"] == {"queue.parallel": 2}
    assert settings_screen["undo_reset_put"]["reset"] == ["queue.mode"]


def test_a_conflict_reloads_and_a_refusal_shows_at_its_field(settings_screen):
    assert settings_screen["conflict_reloaded"] and settings_screen["conflict_notice"]
    assert settings_screen["field_error"] and settings_screen["field_error_not_elsewhere"]


def test_the_public_listener_shows_the_lock_and_no_edit(settings_screen):
    assert settings_screen["locked_icon"] == 1 and settings_screen["locked_inputs"] == 0


def test_look_rows_write_the_look_keys_and_the_page_reapplies(settings_screen):
    assert settings_screen["look_written"] == {"theme": {"look.theme": "linear"}, "appearance": {"look.appearance": "dark"},
                                               "font": {"look.font": "Roboto"}, "language": {"look.language": "ru"}}
    assert settings_screen["look_reapplied"]
    assert settings_screen["look_options"]["font"] == ["", "Inter", "Roboto"]
    assert settings_screen["look_options"]["language"] == ["", "en", "ru"]


def test_subscriptions_show_bars_stale_time_and_not_read_yet(settings_screen):
    assert settings_screen["bars"] == [0.42, 0.17] and settings_screen["not_read"] and settings_screen["fresh_has_no_stale"]
    assert settings_screen["stale_marked"]


def test_providers_view_removes_only_removable_and_adds_with_one_put(settings_screen):
    assert settings_screen["remove_count"] == 1
    assert settings_screen["add_puts"] == 1 and settings_screen["add_body"] == {"providers.local2.kind": "local"}
    assert settings_screen["remove_body"] == ["providers.extra"]


def test_roles_view_offers_provider_models_and_shows_the_pick(settings_screen):
    assert settings_screen["role_picks"]
    assert settings_screen["role_offers"] == ["extra:m"]       # claude:sonnet is in the list already


def test_the_settings_page_reads_the_settings_again_on_each_render(settings_screen):
    assert settings_screen["rerender_reads"] == 1


def test_a_role_instruction_is_saved_with_its_version_and_reset(settings_screen):
    assert settings_screen["instruction_shown"]
    assert settings_screen["instruction_put"] == ["/api/roles/worker/instruction", {"version": "v1.abc", "text": "new text"}]
    assert settings_screen["instruction_del"] == "/api/roles/worker/instruction?version=v1.abc"


def test_mini_app_link(tmp_path):
    """The Open button's URL (api, qid, choice in its fragment) opens a session with Telegram's initData and the question with the choice selected and Send enabled (nothing sent)."""
    import shutil
    import subprocess
    from urllib.parse import parse_qs, unquote
    from vataga.engine import notify
    from tests.engine.test_notify import SET_UP, load
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run the page's script")
    url = notify.open_url(load(tmp_path, SET_UP), "demo#5", "demo#5@1", "a:worker-runs")
    fragment = parse_qs(url.partition("#")[2])
    assert unquote(fragment["api"][0]) == "https://box.ts.net:8443" and fragment["qid"] == ["demo#5@1"] and fragment["choice"] == ["a:worker-runs"]
    done = subprocess.run([node, str(Path(__file__).with_name("page_link.js")), str(WEB)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    found = json.loads(done.stdout.strip().splitlines()[-1])
    assert found["session"] == ["init=1"] and (found["qid"], found["choice"]) == ("a/b#5@1", "a:worker-runs") and found["cleared"] == 1
    assert found["opened"] and found["chosen_selected"] == "a:worker-runs" and found["chosen_send"]["enabled"] and found["chosen_posts"] == 0
    assert found["plain_selected"] == "a:me" and found["old_selected"] == "e:stop" and not found["none_opened"]


@pytest.fixture(scope="module")
def tasks_screen():
    return node_json("page_tasks.js", WEB)


def test_now_groups_by_epic_with_the_asking_rows_first(tasks_screen):
    assert tasks_screen["now_titles"] == ["task 2", "task 1", "task 3"]
    assert len(tasks_screen["now_headers"]) == 2 and "The epic" in tasks_screen["now_headers"][0] and "2" in tasks_screen["now_headers"][0]
    assert not tasks_screen["now_has_queued_or_done"] and tasks_screen["segments"] == ["now", "queue", "done"]
    assert tasks_screen["tap_opens"] == ["task", "o/r#3"]


def test_the_queue_names_what_the_order_leaves_out(tasks_screen):
    shown = tasks_screen["picked_text"]
    assert "Not in the order" in shown and "o/r#20" in shown and "left out" in shown
    assert "o/r#21" in shown and "no open task" in shown
    assert "Not in the order" not in tasks_screen["queue_text"]


def test_moving_rows_under_the_order_sends_the_rows_moved(tasks_screen):
    assert tasks_screen["picked_reorder_put"] == ["/api/queue", {"rows": ["o/r#5", "o/r#4", "o/r#6"]}]
    assert tasks_screen["picked_top_put"] == ["/api/queue", {"rows": ["o/r#5", "o/r#1", "o/r#2", "o/r#3", "o/r#4", "o/r#6"]}]


def test_a_row_without_a_step_leaves_no_empty_part(tasks_screen):
    assert tasks_screen["no_step_line"].startswith("o/r#3 · ") and "·  ·" not in tasks_screen["no_step_line"]


def test_done_lists_the_delivered(tasks_screen):
    assert tasks_screen["done_titles"] == ["task 7"]


def test_queue_mode_and_parallel(tasks_screen):
    assert tasks_screen["queue_titles"] == ["task 4", "task 5", "task 6"]
    assert tasks_screen["mode_options"] == ["Always", "Schedule", "Pause", "Cancel"]
    assert tasks_screen["mode_put"] == ["/api/queue", {"mode": "pause"}]
    assert tasks_screen["parallel_put"] == ["/api/queue", {"parallel": 3}]
    assert tasks_screen["parallel_zero_put"] == ["/api/queue", {"parallel": 0}]
    assert tasks_screen["parallel_zero_notice"] == ["parallel must be an integer of at least 1"]
    assert "22:00-07:00" in tasks_screen["queue_text"]


def test_queue_drag_swipe_and_add_send_the_queue_calls(tasks_screen):
    refs = ["o/r#1", "o/r#2", "o/r#3", "o/r#5", "o/r#4", "o/r#6"]       # the begun first, then the queued with the first two swapped
    assert tasks_screen["reorder_put"] == ["/api/queue", {"order": refs}] and tasks_screen["reorder_completed"] == 1
    assert tasks_screen["remove_call"] == ["DELETE", "/api/queue/tasks?ref=o%2Fr%235"]
    assert tasks_screen["add_call"] == ["POST", "/api/queue/tasks", {"ref": "o/r#9"}]


def test_the_task_page_footer_follows_the_state(tasks_screen):
    assert tasks_screen["footer"] == {"asks the owner": ["Answer"], "running": ["Stop"], "waiting": ["Stop"], "queued": ["Move to top"], "done": None}
    assert tasks_screen["answer_shows"] == ["inbox", None]


def test_stop_asks_first_then_posts(tasks_screen):
    assert tasks_screen["stop_sheet_opened"] and not tasks_screen["stop_posted_before_confirm"] and not tasks_screen["stop_posted_after_cancel"]
    assert tasks_screen["stop_call"] == ["POST", "/api/task/stop", {"ref": "o/r#1"}]


def test_move_to_top_sends_the_order_with_the_ref_first(tasks_screen):
    assert tasks_screen["top_put"] == ["/api/queue", {"order": ["o/r#5", "o/r#1", "o/r#2", "o/r#3", "o/r#4", "o/r#6"]}]


def test_log_marks_failures_and_chat_keeps_send_and_poll(tasks_screen):
    assert tasks_screen["log_entries"] == 3 and tasks_screen["log_failed"] == ["2"]
    assert tasks_screen["chat_polled"] and tasks_screen["chat_post"] == ["POST", "/api/chat", {"ref": "o/r#1", "text": "hello agent"}]


@pytest.fixture(scope="module")
def report_screen():
    return node_json("page_report.js", WEB)


def test_report_reads_this_week_and_keeps_the_old_sections(report_screen):
    assert set(report_screen["first_query"]) == {"from", "to"} and len(report_screen["segments"]) == 4
    assert report_screen["segments"] == ["day", "week", "month", "custom"] and report_screen["more_after_blocks"]
    assert report_screen["more"] == {"ended": True, "rounds": True, "answers": True}
    assert "task one" in report_screen["done_row"] and "The epic" in report_screen["epic_row"]


def test_report_page_shows_error_on_500(report_screen):
    assert report_screen["failed"] == {"error": True, "title": True, "stale": False, "segments": 4}
    assert report_screen["recovered"]


def test_report_rows_open_the_task_page(report_screen):
    assert report_screen["row_opens"] == ["task", "o/r#1"]


def test_report_periods_set_from_and_to(report_screen):
    for name in ("day", "week", "month"):
        assert [report_screen[name]["from"], report_screen[name]["to"]] == report_screen[name + "_expected"]
    assert [report_screen["day_prev"]["from"], report_screen["day_prev"]["to"]] == report_screen["day_prev_expected"]
    assert [report_screen["month_prev"]["from"], report_screen["month_prev"]["to"]] == report_screen["month_prev_expected"]
    assert report_screen["next_disabled_now"] and report_screen["next_enabled_after_prev"]
    assert report_screen["day_next_back"] == report_screen["day"]


def test_report_custom_opens_the_date_sheet(report_screen):
    assert report_screen["custom_sheet"] and report_screen["custom"] == {"from": "2026-12-01", "to": "2026-12-04"}
    assert report_screen["custom_arrows_off"]


def test_report_limits_not_recorded_and_caveat(report_screen):
    assert report_screen["percent_shown"] and report_screen["caveat"] and report_screen["ru_caveat"]
    for state in ("none", "no_readings"):
        assert report_screen["state_" + state] == {"not_recorded": True, "no_percent": True}


def test_report_fixes_scope_label(report_screen):
    assert report_screen["fixes_scope"] and report_screen["scope_without_fixes"]
    assert report_screen["since_shown"] and report_screen["since_hidden"] and report_screen["cause_rows"]


@pytest.fixture(scope="module")
def inbox_screen():
    return node_json("page_inbox.js", WEB)


def test_inbox_lists_one_row_per_item_with_the_badge_of_its_kind(inbox_screen):
    assert inbox_screen["list_rows"] == 3 and inbox_screen["list_badges"] == ["question", "merge", "notice"]
    assert inbox_screen["list_open"] == ["question", "o/r#1@1"] and inbox_screen["list_count"] == ["count", 3]
    assert inbox_screen["list_epics"][0] == ["The epic · 2 of 5 · #3"] and inbox_screen["list_empty"] == "Nothing is asked of you."


def test_question_shows_text_lines_and_the_choices_in_order(inbox_screen):
    for part in ("Who runs the live check?", "docs written", "live check", "in a separate folder", "the agent's full text"):
        assert part in inbox_screen["q_text"]
    assert [r["value"] for r in inbox_screen["q_radios"]] == ["a:worker", "a:me", "e:stop", "e:one more round", "own"]
    assert "Recommended" in inbox_screen["q_radios"][0]["text"] and "Recommended" not in inbox_screen["q_radios"][1]["text"]
    assert "Stop task" in inbox_screen["q_radios"][2]["text"] and "One more round" in inbox_screen["q_radios"][3]["text"]
    assert "Own answer" in inbox_screen["q_radios"][4]["text"]
    assert inbox_screen["q_selected"] == "a:worker" and inbox_screen["q_send_enabled"] and inbox_screen["q_send_label"].strip() == "Send"


def test_own_answer_shows_the_text_field_and_needs_text(inbox_screen):
    assert inbox_screen["q_own_hidden"] == "none" and inbox_screen["q_own_shown"] == ""
    assert inbox_screen["q_own_empty_disabled"] and inbox_screen["q_own_filled_enabled"]
    assert inbox_screen["q_posted_before_send"] == 0
    assert inbox_screen["q_own_post"] == [["/api/answer", {"qid": "o/r#1@1", "choice": {"text": "do it by hand"}}]]
    assert inbox_screen["q_after_send"] == {"backs": 1, "refreshed": True}


def test_send_posts_a_choice_for_agent_options_and_an_option_for_engine_ones(inbox_screen):
    assert inbox_screen["q_agent_post"] == [["/api/answer", {"qid": "o/r#1@1", "choice": {"option": "me"}}]]
    assert inbox_screen["q_engine_post"] == [["/api/answer", {"qid": "o/r#1@1", "option": "one more round"}]]


def test_item_without_a_question_shows_its_choices(inbox_screen):
    assert [r["value"] for r in inbox_screen["m_radios"]] == ["e:yes", "e:no", "e:stop"]
    assert [r["text"].strip() for r in inbox_screen["m_radios"]] == ["Approve", "Send back", "Stop task"]
    assert inbox_screen["m_selected"] is None and not inbox_screen["m_send_enabled"] and inbox_screen["m_own"] == 0
    assert inbox_screen["m_pr"] == ["https://pr/2"]


def test_already_answered_is_said_and_the_list_read_again(inbox_screen):
    assert inbox_screen["conflict"] == {"noticed": ["Already answered; the list was read again."], "backs": 1, "refreshed": True}


def test_a_link_selects_its_choice_and_sends_nothing(inbox_screen):
    assert inbox_screen["link_selected"] == "a:me" and inbox_screen["link_posts"] == 0 and inbox_screen["link_send_enabled"]
    assert inbox_screen["link_consumed"] is None
    assert inbox_screen["link_bare_selected"] == "a:worker" and inbox_screen["link_gone_selected"] == "a:worker"


def test_a_notice_has_one_seen_button(inbox_screen):
    assert inbox_screen["n_radios"] == 0 and inbox_screen["n_button"].strip() == "Seen" and inbox_screen["n_enabled"]
    assert inbox_screen["n_post"] == [["/api/answer", {"qid": "o/r#0@3", "option": "seen"}]]


def test_epic_line_follows_the_epic(inbox_screen):
    assert inbox_screen["epic_line"] == ["The epic · 2 of 5 · #3"]
    assert len(inbox_screen["epic_unread"]) == 1 and "not read yet" in inbox_screen["epic_unread"][0]
    assert inbox_screen["epic_none"] == 0 and inbox_screen["epic_none_task"] == 0


@pytest.fixture(scope="module")
def frame():
    return node_json("page_frame.js", WEB)


def test_stale_render_does_not_write(frame):
    assert "the task row" in frame["stale"]["page"] and "the task page" not in frame["stale"]["page"]
    assert frame["stale"]["footer"] == ""
    assert "the task row" in frame["stale_failure"]["page"] and "late boom" not in frame["stale_failure"]["page"]
    assert frame["stale_failure"]["notice"] == ""
    assert "Parallel" not in frame["segment_stale"]


@pytest.mark.parametrize("case", ["stale_question", "stale_notice"])
def test_stale_question_render_does_not_change_what_send_posts(frame, case):
    assert "question B" in frame[case]["page"]
    assert frame[case]["posts"] == [{"qid": "B", "option": "retry"}]


def test_stale_render_does_not_write_the_inbox_badge(frame):
    assert frame["badge_inbox"] == "1" and frame["badge_question"] == "1"


def test_report_failed_read_names_the_status_once(frame):
    assert frame["report_bare"].count("HTTP 502") == 1
    assert "report is broken" in frame["report_text"] and frame["report_text"].count("HTTP 502") == 1


def test_tab_press_shows_its_page_after_slow_earlier_read(frame):
    for moment in ("before", "after"):
        assert "the task row" in frame["tab"][moment] and "Notifications" not in frame["tab"][moment]


def test_the_settings_list_is_drawn_on_return_from_another_tab(frame):
    assert "Notifications" in frame["returned"]


def test_failed_render_shows_error_state(frame):
    failed = frame["failed"]
    assert "the task page" in failed["shown"]["page"] and "Stop" in failed["shown"]["footer"]
    assert "internal error: boom" in failed["page"] and "HTTP 500" in failed["page"]
    assert "the task page" not in failed["page"] and failed["footer"] == "" and not failed["busy"]
    assert "the task page" in frame["recovered"] and "boom" not in frame["recovered"]
    assert "queue is broken" in frame["segment_failed"] and "HTTP 503" in frame["segment_failed"]
    assert "the task row" in frame["segment_back"] and "queue is broken" not in frame["segment_back"]


def test_background_count_does_not_clear_error(frame):
    assert frame["notice"] == {"first": "look is broken", "after": "look is broken", "cleared": ""}
    assert frame["count_error"]["notice"] == "count is broken" and "the task row" in frame["count_error"]["page"]


def test_loading_state_shown_while_reading(frame):
    assert "Loading" in frame["loading"]["page"] and "the task row" not in frame["loading"]["page"] and frame["loading"]["busy"]
    assert "Notifications" in frame["loaded"]["page"] and not frame["loaded"]["busy"]
    assert "Notifications" in frame["reread"]["page"] and "Loading" not in frame["reread"]["page"] and frame["reread"]["busy"]


def test_page_shows_buttons_for_unreadable_ask(inbox_screen):
    assert "the data holds no `question`" in inbox_screen["u_text"] and "in this branch" in inbox_screen["u_text"]
    assert [r["value"] for r in inbox_screen["u_radios"]] == ["c:0", "e:retry", "e:stop"]
    assert inbox_screen["u_custom_post"] == [["/api/answer", {"qid": "o/r#3@2", "option": "retry", "text": "Fix Here: Fix it here"}]]


def test_raw_text_only_under_fold(inbox_screen):
    assert "raw-marker" not in inbox_screen["u_outside_fold"]
    assert any("raw-marker" in part for part in inbox_screen["u_raw_in_fold"]) and inbox_screen["u_fold_open"] == [None]


def test_page_reads_section_on_open(settings_screen):
    assert settings_screen["reads_root"] == ["/api/settings?section=look"]
    assert settings_screen["reads_list"] == ["/api/settings"] and settings_screen["listed"]
    assert settings_screen["opened"] == ["settings-section", "daemon"]
    assert settings_screen["reads_section"] == ["/api/settings?section=daemon"]
    assert settings_screen["section_paths"] == ["daemon.poll_interval", "daemon.quiet_poll_interval"]
    assert "settings-queue" in settings_screen["early"] and "settings-all" in settings_screen["early"]


def test_a_toast_of_a_page_left_paints_nothing(settings_screen):
    assert settings_screen["late_toast"] == "quiet"


def test_a_search_after_a_conflict_reads_every_section(settings_screen):
    assert settings_screen["search_after_conflict"] == ["daemon.poll_interval", "daemon.quiet_poll_interval"]


def test_the_list_is_drawn_again_on_return_to_the_root(settings_screen):
    assert "settings-queue" in settings_screen["early_on_return"]


def test_a_late_section_read_does_not_replace_the_page_shown(settings_screen):
    assert settings_screen["late_undo"] == {"queue.parallel": 2}
