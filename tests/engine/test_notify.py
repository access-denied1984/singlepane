"""The notify port: what is due, quiet hours, what was sent, and the daemon's pass over the open questions."""
from vataga import shipped
import hashlib
import json
from datetime import datetime

import pytest

from vataga.engine import notify, settings
from vataga.engine.decisions import Wait
from vataga.engine.run import Outcome
from tests.engine.test_daemon import REPOSITORY, Machine

SET_UP = '[telegram]\nvia = "bot"\ntoken_file = "/nowhere/bot.token"\nowners = [42]\n[web]\napi_url = "https://box.ts.net:8443"\n'


def load(tmp_path, text=""):
    machine = tmp_path / "machine.toml"
    machine.write_text("")
    (tmp_path / "engine.toml").write_text(text)
    return settings.load(None, machine_file=machine, shipped=shipped.DIR)


def item(qid="demo#5@1", step="owner yes on merge"):
    return {"qid": qid, "ref": qid.rpartition("@")[0], "title": "t", "step": step, "options": ["yes"], "pr": None,
            "output": None, "head": None}


class Recorder:
    """A notifier that remembers what it was asked to send."""

    def __init__(self):
        self.sends, self.closed = [], []

    def send(self, found, open_url):
        self.sends.append((found["qid"], open_url))
        return [{"chat": 42, "message": len(self.sends)}]

    def taps(self, timeout):
        return []

    def close(self, qid, sent, text):
        self.closed.append((qid, sent, text))


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    found = Machine(tmp_path, SET_UP)
    found.behaviour = lambda engine, number: Outcome(Wait("owner yes on merge"))
    found.tracker.add(5, status="backlog")
    return found


def ask(machine, number=5, step="owner yes on merge"):
    machine.journal(number).append({"asked": step, "options": {}, "head": "h1", "source": "role"})


def test_due_filters_by_notify_list(tmp_path):
    items = [item("demo#1@0", "owner yes on merge"), item("demo#2@0", "reviewer: round limit"), item("demo#3@0", "worker: gave up")]
    now = datetime(2026, 12, 5, 12, 0)
    assert [i["qid"] for i in notify.due(load(tmp_path), items, set(), now)] == ["demo#1@0", "demo#2@0", "demo#3@0"]
    only = load(tmp_path, '[telegram]\nnotify = ["owner yes on merge", "gave up"]\n')
    assert [i["qid"] for i in notify.due(only, items, set(), now)] == ["demo#1@0", "demo#3@0"]
    assert [i["qid"] for i in notify.due(only, items, {"demo#1@0"}, now)] == ["demo#3@0"]
    assert notify.due(load(tmp_path, "[telegram]\nnotify = []\n"), items, set(), now) == []


def test_quiet_hours_hold_and_release(tmp_path):
    loaded = load(tmp_path, '[telegram]\nquiet_hours = ["22:00-07:00"]\n')
    items = [item()]
    assert notify.due(loaded, items, set(), datetime(2026, 12, 5, 23, 30)) == []
    assert notify.due(loaded, items, set(), datetime(2026, 12, 6, 6, 59)) == []
    assert notify.due(loaded, items, set(), datetime(2026, 12, 6, 7, 0)) == items      # still due when the window ends
    with pytest.raises(settings.SettingsError, match="telegram.quiet_hours"):
        load(tmp_path, '[telegram]\nquiet_hours = ["25:00-07:00"]\n')


def test_sending_without_sent_is_resent_on_start(machine):
    ask(machine)
    qid = "demo#5@0"
    notify.Sent(machine.state).mark_sending(qid)          # the daemon died between `sending` and `sent`
    found = machine.daemon(notifier=Recorder())
    found.tick()
    assert [q for q, _ in found.notifier.sends] == [qid]
    assert notify.Sent(machine.state).pending() == []
    assert notify.Sent(machine.state).of(qid)["sent"] == [{"chat": 42, "message": 1}]
    found.inbox_changed = True
    found.tick()
    assert len(found.notifier.sends) == 1                  # sent once; the next pass does not repeat it


def test_inbox_change_triggers_send_without_waiting_for_poll(machine):
    found = machine.daemon(notifier=Recorder())
    found.tick()                                           # the first pass: nothing is asked
    assert found.notifier.sends == []
    machine.time += 1                                      # far from the next poll
    ask(machine)
    found.tick()
    assert found.notifier.sends == []                      # nothing told the daemon yet: no look, no send
    found.watched([("demo#5", 0, {})])                     # the watcher saw the journal line
    found.tick()
    assert [q for q, _ in found.notifier.sends] == ["demo#5@0"]
    assert found.notifier.sends[0][1].startswith("https://access-denied1984.github.io/vataga/#api=")


def test_answered_question_closes_its_buttons(machine):
    ask(machine)
    found = machine.daemon(notifier=Recorder())
    found.tick()
    machine.journal(5).append({"step": "owner yes on merge", "result": "yes", "head": "h1", "source": "owner"})
    found.watched([])
    found.tick()
    assert [(q, text) for q, _, text in found.notifier.closed] == [("demo#5@0", "answered")]
    assert notify.Sent(machine.state).of("demo#5@0")["state"] == "closed"


def test_open_url_shape(tmp_path):
    loaded = load(tmp_path, SET_UP)
    page = "https://access-denied1984.github.io/vataga/"
    assert notify.open_url(loaded, None, None) == page + "#api=https%3A%2F%2Fbox.ts.net%3A8443"
    assert notify.open_url(loaded, "acme/app#5", "acme/app#5@2") == (
        page + "#api=https%3A%2F%2Fbox.ts.net%3A8443&ref=acme%2Fapp%235&qid=acme%2Fapp%235%402")


def test_owners_int_list(tmp_path):
    assert load(tmp_path, "[telegram]\nowners = [1, 2]\n").value("telegram.owners") == [1, 2]
    assert load(tmp_path, "[telegram]\nowners = []\n").value("telegram.owners") == []
    for bad in ('["1"]', "[true]", "[1.5]", "42"):
        with pytest.raises(settings.SettingsError, match="telegram.owners"):
            load(tmp_path, f"[telegram]\nowners = {bad}\n")


def test_short_collision_extends(tmp_path):
    sent = notify.Sent(tmp_path)
    qid = "demo#5@3"
    digest = hashlib.sha1(qid.encode()).hexdigest()
    sent.add({"qid": "demo#9@0", "short": digest[:10], "state": "sending"})       # an older, closed question holds the short
    sent.add({"qid": "demo#9@0", "state": "closed"})
    assert sent.mark_sending(qid) == digest[:16]
    assert sent.mark_sending(qid) == digest[:16]                                  # the same question keeps its short
    sent.add({"qid": "demo#8@0", "short": digest[:16], "state": "sending"})
    assert sent.mark_sending("demo#7@0") != digest[:16]
    other = "demo#6@1"
    full = hashlib.sha1(other.encode()).hexdigest()
    sent.add({"qid": "x", "short": full[:10], "state": "sending"})
    sent.add({"qid": "y", "short": full[:16], "state": "sending"})
    assert sent.mark_sending(other) == full                                       # all 40
    assert sent.qid(full) == other and sent.qid("nope") is None
    assert sent.of(qid)["short"] == digest[:16]


def test_via_bot_without_token_is_not_set_up(tmp_path, machine):
    bare = load(tmp_path, '[telegram]\nvia = "bot"\nowners = [42]\n[web]\napi_url = "https://box.ts.net"\n')
    assert notify.status(bare) == "not set up (telegram.token_file)"
    assert notify.status(load(tmp_path, SET_UP.replace("owners = [42]", ""))) == "not set up (telegram.owners)"
    assert notify.status(load(tmp_path, '[telegram]\ntoken_file = "/t"\nowners = [1]\n')) == "not set up (web.api_url)"
    assert notify.status(load(tmp_path, SET_UP)) == "ok"
    machine.set('[telegram]\nvia = "bot"\nowners = [42]\n')                         # no token_file
    ask(machine)
    found = machine.daemon(notifier=Recorder())
    found.tick()
    assert found.notifier.sends == [] and not notify.Sent(machine.state).path.exists()


def test_none_adapter_logs_what_it_would_send(machine):
    from vataga.engine.adapters.notify_none import NoneNotify
    lines = []
    assert NoneNotify(lines.append).send(item(), "https://p/#api=x") == []
    assert "demo#5@1" in lines[0] and "https://p/#api=x" in lines[0]
    machine.set('[telegram]\nvia = "none"\n')
    ask(machine)
    found = machine.daemon()
    logged = []
    found.log = logged.append
    found.tick()
    assert any("would send demo#5@0" in line for line in logged)
    assert json.loads(notify.Sent(machine.state).path.read_text().splitlines()[-1])["state"] == "sent"


class Tapped(Recorder):
    """A notifier with taps: it remembers its start-up calls."""

    def __init__(self, calls=None):
        super().__init__()
        self.calls = calls if calls is not None else []

    def taps(self, timeout):
        self.calls.append("taps")
        self.calls.append("set_menu")
        return []

    def stop(self):
        self.calls.append("stop")


def test_the_notifier_connects_at_start_before_any_inbox_change(machine, monkeypatch):
    built = []
    monkeypatch.setattr(notify, "connect", lambda loaded, log=print, **wiring: built.append(Tapped()) or built[-1])
    found = machine.daemon()
    found.connect_notifier()                               # what the daemon does when it starts, before the first tick
    assert built[0].calls == ["taps", "set_menu"]
    found.inbox_changed = True
    found.tick()
    found.inbox_changed = True
    found.tick()
    assert len(built) == 1 and built[0].calls == ["taps", "set_menu"]      # the menu button is set once


def test_a_handed_in_notifier_gets_its_taps_at_start(machine):
    found = machine.daemon(notifier=Tapped())
    found.connect_notifier()
    found.connect_notifier()
    assert found.notifier.calls == ["taps", "set_menu"]


def test_a_failing_connect_is_logged_and_retried_at_the_next_tick(machine, monkeypatch):
    attempts, logged = [], []

    def connect(loaded, log=print, **wiring):
        attempts.append(1)
        if len(attempts) == 1:
            raise notify.NotifyError("no network")
        return Tapped()

    monkeypatch.setattr(notify, "connect", connect)
    found = machine.daemon()
    found.log = logged.append
    found.connect_notifier()                               # does not raise
    assert found.notifier is None and any("no network" in text for text in logged)
    found.tick()
    assert len(attempts) == 2 and found.notifier.calls == ["taps", "set_menu"]


def test_a_telegram_change_reconnects_with_the_old_taps_stopped_first(machine, monkeypatch):
    calls, built = [], []
    monkeypatch.setattr(notify, "connect", lambda loaded, log=print, **wiring: built.append(Tapped(calls)) or built[-1])
    found = machine.daemon()
    found.connect_notifier()
    machine.set(SET_UP.replace("/nowhere/bot.token", "/nowhere/new.token"))
    found.tick()
    assert len(built) == 2
    assert calls == ["taps", "set_menu", "stop", "taps", "set_menu"]


def test_no_connect_without_a_notifier_set_up(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    found = Machine(tmp_path, "").daemon()
    monkeypatch.setattr(notify, "connect", lambda *a, **k: pytest.fail("connected"))
    found.connect_notifier()
    assert found.notifier is None


# ---- choices (C4)

def test_deep_link_choice(tmp_path):
    from urllib.parse import parse_qs, unquote
    loaded = load(tmp_path, SET_UP)
    found = {**item(), "choices": [{"key": "a:worker-runs", "label": "x", "recommended": True}, {"key": "e:stop", "label": "stop", "recommended": False}]}
    seen = []

    class Spy(Recorder):
        def send(self, one, open_url):
            seen.append(open_url)
            return super().send(one, open_url)

    notify.deliver(loaded, Spy(), notify.Sent(tmp_path), found)
    assert "choice=a:worker-runs" in seen[0]
    fragment = parse_qs(seen[0].partition("#")[2])
    assert fragment["qid"] == [found["qid"]] and unquote(fragment["api"][0]) == "https://box.ts.net:8443" and fragment["choice"] == ["a:worker-runs"]
    plain = {**found, "choices": [{"key": "e:yes", "label": "yes", "recommended": False}]}
    assert "choice=" not in notify.open_url(loaded, plain["ref"], plain["qid"], notify.recommended_key(plain))


def test_bounds_checked_against_message_limit(tmp_path):
    load(tmp_path, "[inbox]\nlabel_max = 64\n")
    with pytest.raises(settings.SettingsError, match="label_max|inbox.question_max"):
        load(tmp_path, "[inbox]\nlabel_max = 3000\n")


def test_sent_readers_skip_key_records(tmp_path):
    sent = notify.Sent(tmp_path)
    short = sent.mark_sending("demo#5@1")
    assert sent.next_generation("demo#5@1", short, ["e:yes"]) == 1
    assert sent.pending() == ["demo#5@1"] and sent.known() == {"demo#5@1"}      # a crash after a `keys` line, before the send
    assert "keys" in (tmp_path / "telegram" / "sent.jsonl").read_text()
    assert all("keys" not in line for line in sent.lines())
    sent.mark_sent("demo#5@1", [{"chat": 42, "message": 7}])
    assert sent.pending() == [] and sent.open_sent() == {"demo#5@1": [{"chat": 42, "message": 7}]}
    assert sent.of("demo#5@1") == {"qid": "demo#5@1", "short": short, "state": "sent", "sent": [{"chat": 42, "message": 7}]}
    sent.mark_closed("demo#5@1")
    assert sent.open_sent() == {} and sent.generation(short, 1) == ["e:yes"] and sent.generation(short, 2) is None


def test_a_crash_after_a_keys_line_sends_the_question_normally(tmp_path):
    loaded = load(tmp_path, SET_UP)
    sent = notify.Sent(tmp_path)
    short = sent.mark_sending("demo#5@1")
    sent.next_generation("demo#5@1", short, ["e:yes"])          # the daemon died before the message went out
    notifier = Recorder()
    notify.run(loaded, notifier, sent, [item()], datetime(2026, 12, 5, 12, 0))
    assert [q for q, _ in notifier.sends] == ["demo#5@1"] and sent.pending() == []
