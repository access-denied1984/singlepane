"""The page (singlepane/web): its sections, the fields it reads against the API's shapes, the offline text, the packaging,
the local listener serving it, and `engine open`. No JS runtime: the page is read as text."""
import json
import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest

from singlepane import cli
from singlepane.engine import api, api_json, chat, daemon, run, settings
from singlepane.engine.inbox import Item
from singlepane.engine.journal import Journal
from singlepane.engine.refs import Ref
from tests.engine.test_api_server import ask, loaded, server  # noqa: F401  (fixtures)

WEB = Path(api.__file__).resolve().parent.parent / "web"
SECTIONS = ("tasks", "inbox", "queue", "history", "report", "chat")


class Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sections, self.scripts = [], []

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if tag == "section":
            self.sections.append(found.get("id"))
        if tag == "script":
            self.scripts.append(found.get("src"))


def test_index_has_the_six_sections_and_no_remote_script():
    page = Ids()
    page.feed((WEB / "index.html").read_text())
    assert page.sections == list(SECTIONS)
    assert page.scripts and all(src and not re.match(r"\w+:|//", src) for src in page.scripts)
    assert "telegram.org" not in (WEB / "index.html").read_text()


LOADED = settings.load(None, machine_file="/nonexistent/machine.toml")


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
            "DetailJson": api_json.detail(engine, Ref("a/b", "task", "5", ""), journal.read(), "worker", None),
            "QueueJson": api_json.queue(loaded_, [row]),
            "ChatJson": chat.chat_json(engine, Ref("a/b", "task", "5", ""), message)}


def test_fields_are_a_subset_of_the_api_shapes(tmp_path, monkeypatch):
    fields = json.loads((WEB / "fields.json").read_text())
    produced = shapes(tmp_path, monkeypatch)
    for name, names in fields.items():
        if name in produced:        # ReportJson has no serializer yet: C2 alone fixes it
            assert set(names) <= set(produced[name]), name
    assert set(produced) <= set(fields)
    assert set(fields["ReportJson"]) <= {"week", "from", "to", "merged", "ended", "rounds", "owner_answers", "gave_up"}


def test_offline_text_in_api_js():
    text = (WEB / "api.js").read_text()
    assert "singlepane is offline (" in text
    assert '"last answer "' in text and '"no answer yet"' in text
    assert "EventSource(base + \"/api/events?auth=\" + encodeURIComponent(state.auth))" in text
    assert "replaceState" in text
    for kind in ("journal", "queue", "chat", "reset"):    # events.frame names each event by its kind: onmessage never sees them
        assert f'"{kind}"' in text, kind
    assert "onmessage" not in text


def test_package_data_includes_web():
    data = tomllib.loads(Path(api.__file__).resolve().parents[2].joinpath("pyproject.toml").read_text())
    assert "web/*" in data["tool"]["setuptools"]["package-data"]["singlepane"]
    assert data["project"]["dependencies"] == []


def test_local_listener_serves_the_page_files(server):  # noqa: F811
    status, body, headers = ask(server.local_port, "/")
    assert status == 200 and b'id="tasks"' in body and headers["Content-Type"].startswith("text/html")
    for name in ("app.js", "api.js", "style.css", "fields.json"):
        assert ask(server.local_port, "/" + name)[0] == 200, name


def test_engine_open_starts_the_browser_at_the_fragment(loaded, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: seen.append(argv))
    monkeypatch.setattr(settings, "load", lambda *a, **k: loaded)
    assert cli.run_engine_open(SimpleNamespace(config=None)) == 0
    opener, url = seen[0]
    assert opener in ("xdg-open", "open")
    assert url == f"http://127.0.0.1:{loaded.value('api.port')}/#auth={api.token(loaded)}"
