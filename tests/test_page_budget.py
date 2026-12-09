"""Every page of the owner interface has a time and a size budget (`web.budget_ms.<page>`, `web.budget_kb.<page>`), held on a state
of the size of a real one; its reads go out together, and a list row costs no journal read once the journal is known."""
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from singlepane.engine import api, settings, store
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Facts, Task
from tests.engine.test_daemon import REPOSITORY, Machine
from tests.engine.test_settings_sections import machine_text, reading

QUEUED, IN_WORK, ASKING, LONG_ENDED, DELIVERED = 200, 30, 8, 200, 20
EPIC = f"{REPOSITORY}#900"
COUNT = "/api/inbox"        # the inbox badge: one of every screen's reads
PAGES = {
    "inbox": ["/api/inbox"],
    "tasks": ["/api/tasks?view=page", COUNT],
    "queue": ["/api/tasks?view=page", "/api/queue?view=page", "/api/settings?section=queue", COUNT],
    "report": ["/api/report", COUNT],
    "settings": ["/api/settings?section=look", "/api/look?lang=en", COUNT],
    "providers": ["/api/providers", COUNT],
}


def written(state, number, entries):
    """A journal written at once (an append syncs the disk each time)."""
    path = Journal(REPOSITORY, number, state).path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return path


def work(at, rounds=15):
    return [{"step": "worker", "result": "done", "head": f"h{i}", "source": "role", "data": {"summary": "what was changed and checked. " * 20}, "at": at}
            for i in range(rounds)]


def delivery(at):
    return [{"step": "merge", "result": "ok", "data": {"pr_url": "https://example.invalid/pr/1"}, "at": at},
            {"ended": "merged", "at": at}, {"step": "cleanup", "result": "ok", "at": at}]


def fixture(root):
    machine = Machine(root)
    machine.set(machine_text())
    state, now = machine.state, datetime.now(timezone.utc)
    recent, old = now.isoformat(), (now - timedelta(days=60)).isoformat()
    known = {}
    for number in range(1, QUEUED + IN_WORK + 1):
        task = Task(number, f"Task {number}: a title of the usual length for a card of the tracker", "open", "queue", "u", "b")
        known[f"{REPOSITORY}#{number}"] = store.Entry(Facts(task=task, head="h", base="main", pr=None, checks="passed", closed=False), None, 1.0)
    for number in range(1, IN_WORK + 1):
        asked = [{"asked": "owner yes on merge", "options": {}, "source": "engine", "head": "h", "at": recent}] if number <= ASKING else []
        written(state, number, work(recent) + asked)
    for number in range(1000, 1000 + LONG_ENDED):
        os.utime(written(state, number, work(old) + delivery(old)), (time.time() - 60 * 86400,) * 2)
    for number in range(2000, 2000 + DELIVERED):
        written(state, number, work(recent) + delivery(recent))
    members = {number: store.Member("open", f"Task {number}", recent) for number in range(1, 6)}
    store.save(state, store.Stored(known, {EPIC: store.EpicEntry("900", "The epic", members, (1, 2, 3, 4, 5), 1.0, recent)}))
    (state / "providers.jsonl").write_text("".join(json.dumps(reading(name, 40, 20)) + "\n" for name in ("claude", "codex") for _ in range(200)))
    found = machine.daemon()
    return SimpleNamespace(daemon=found, loaded=found.loaded, events=SimpleNamespace(append=lambda *a: None))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    before = os.environ.pop("SINGLEPANE_CONFIG", None)
    try:
        yield fixture(tmp_path_factory.mktemp("budget"))
    finally:
        if before is not None:
            os.environ["SINGLEPANE_CONFIG"] = before


def get(server, url):
    """`(answer, its bytes as sent)` of `GET url`."""
    parts = urlsplit(url)
    status, found = api.ROUTES[("GET", parts.path)](server, dict(parse_qsl(parts.query)), {}, b"")
    assert status == 200, (url, found)
    return found, len(api.reply(status, found)[2])


def test_every_page_has_a_shipped_budget():
    loaded = settings.load(None, "/nonexistent/machine.toml")
    assert {page: (loaded.value(f"web.budget_ms.{page}"), loaded.value(f"web.budget_kb.{page}")) for page in PAGES} == dict.fromkeys(PAGES, (500, 100))


def test_the_fixture_is_of_the_size_of_a_real_state(server):
    tasks = get(server, "/api/tasks")[0]
    assert len(get(server, "/api/queue")[0]["tasks"]) >= 200 and len(tasks) >= 200
    assert len(get(server, "/api/inbox")[0]) == ASKING


@pytest.mark.parametrize("page", PAGES)
def test_every_page_within_time_budget(server, page):
    took = []
    for _ in range(3):          # the best of three: a busy test machine is not the page
        started = time.perf_counter()
        for url in PAGES[page]:
            get(server, url)
        took.append((time.perf_counter() - started) * 1000)
    assert min(took) <= server.loaded.value(f"web.budget_ms.{page}"), took


@pytest.mark.parametrize("page", PAGES)
def test_every_page_within_size_budget(server, page):
    sizes = {url: get(server, url)[1] for url in PAGES[page]}
    assert sum(sizes.values()) <= server.loaded.value(f"web.budget_kb.{page}") * 1024, sizes


def test_the_page_view_cuts_what_only_the_page_does_not_need(server):
    full = {row["ref"]: row for row in get(server, "/api/tasks")[0]}
    short = {row["ref"]: row for row in get(server, "/api/tasks?view=page")[0]}
    limit = server.loaded.value("web.row_output_chars")
    ref = f"{REPOSITORY}#1"
    assert len(full[ref]["last_output"]) > limit >= len(short[ref]["last_output"]) and short[ref]["last_output"].endswith("…")
    assert {**short[ref], "last_output": 0} == {**full[ref], "last_output": 0} and full.keys() == short.keys()
    queue, page = get(server, "/api/queue")[0], get(server, "/api/queue?view=page")[0]
    assert page == {key: value for key, value in queue.items() if key != "tasks"}


def test_an_inbox_item_carries_its_epic_and_position(server):
    items = {item["ref"]: item for item in get(server, "/api/inbox")[0]}
    one = items[f"{REPOSITORY}#2"]
    assert (one["epic"], one["position"]) == ({"ref": EPIC, "title": "The epic", "done": 0, "all": 5, "read": True}, 2)
    assert (items[f"{REPOSITORY}#7"]["epic"], items[f"{REPOSITORY}#7"]["position"]) == (None, None)


def test_list_rows_do_not_read_journals(server, monkeypatch):
    lists = ["/api/tasks", "/api/queue", "/api/inbox"]
    before = [get(server, url)[0] for url in lists]
    opened, real = [], Path.read_text

    def read_text(path, *args, **kwargs):
        if path.suffix == ".jsonl" and "journal" in path.parts:
            opened.append(path.stem)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read_text)
    assert [get(server, url)[0] for url in lists] == before and opened == []
    Journal(REPOSITORY, 9, server.daemon.state).append({"step": "worker", "result": "failed", "head": "h", "source": "role"})
    rows = {row["ref"]: row for row in get(server, "/api/tasks")[0]}
    assert opened == ["9"] and rows[f"{REPOSITORY}#9"]["last_output"] == "worker: failed"


def test_refresh_reads_in_parallel():
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run the page's script")
    web = Path(api.__file__).resolve().parent.parent / "web"
    done = subprocess.run([node, str(Path(__file__).parent / "engine" / "page_waves.js"), str(web)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    waves = json.loads(done.stdout.strip().splitlines()[-1])
    assert {name: len(found) for name, found in waves.items()} == dict.fromkeys(waves, 1), waves
    for page, urls in PAGES.items():       # what the budgets time is what the page asks
        asked = sorted(url.replace("/api/report", "/api/report?*") for url in urls)
        assert sorted("/api/report?*" if url.startswith("/api/report") else url for url in waves[page][0]) == asked, page
    assert {"question", "settings-role", "task-chat"} <= set(waves)
