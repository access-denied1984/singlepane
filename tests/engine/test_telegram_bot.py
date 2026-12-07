"""The own-bot adapter: the keyboard, the taps, the offset, and what is closed when (C3, C4)."""
import json
from pathlib import Path

import pytest

from singlepane.engine import notify
from singlepane.engine.adapters import telegram_bot
from singlepane.engine.adapters.telegram_bot import BotNotify
from singlepane.engine.ports import NotifyError

FIXTURES = Path(__file__).parent / "fixtures" / "telegram"
OPEN = "https://page.example/#api=x"
QID = "demo#5@1"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


class Api:
    """The Bot API: records every call, answers like the recorded fixtures, serves queued callback updates."""

    def __init__(self):
        self.calls, self.updates, self.failing, self.next_message = [], [], set(), 100
        self.answer_failure = None

    def __call__(self, url, payload, timeout):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, payload))
        if method == "sendMessage":
            if payload["chat_id"] in self.failing:
                return fixture("send_message_refused.json")
            self.next_message += 1
            body = fixture("send_message.json")
            body["result"].update(message_id=self.next_message, chat={"id": payload["chat_id"]})
            return body
        if method == "getUpdates":
            return {"ok": True, "result": [u for u in self.updates if u["update_id"] >= payload.get("offset", 0)]}
        if method == "answerCallbackQuery" and self.answer_failure:
            return self.answer_failure
        return fixture("answer_callback_ok.json") if method == "answerCallbackQuery" else fixture("edit_reply_markup.json")

    def of(self, method):
        return [payload for name, payload in self.calls if name == method]

    def tap(self, short, k, user, chat=42, message=1, update_id=1, option="yes", g=1):
        data = f"sp2:{short}:{g}:{k}" if g is not None else f"sp:{short}:{k}"
        self.updates.append({"update_id": update_id, "callback_query": {
            "id": f"cb{update_id}", "from": {"id": user}, "data": data,
            "message": {"message_id": message, "chat": {"id": chat},
                        "reply_markup": {"inline_keyboard": [[{"text": option, "callback_data": data}]]}}}})


class Daemon:
    """What the daemon wires as `answer`: the first tap of a qid is ok, the next ones are already answered."""

    def __init__(self):
        self.answered, self.calls = set(), []

    def __call__(self, qid, option, user):
        self.calls.append((qid, option, user))
        if qid in self.answered:
            return "already answered"
        self.answered.add(qid)
        return "ok"


def item(qid=QID, options=("yes", "no")):
    return {"qid": qid, "kind": "merge", "ref": qid.rpartition("@")[0], "title": "Fix it", "step": "owner yes on merge",
            "options": list(options), "pr": None, "output": "all green", "head": None, "question": None, "recommended": None,
            "choices": [{"key": f"e:{o}", "label": o, "recommended": False} for o in options]}


AGENT = (("worker-runs", "The worker runs the check itself", "on this box"), ("stop", "Nobody does it", ""))


def structured(qid=QID, agent=AGENT, engine=("one more round", "stop"), text="Who runs the live check?"):
    """An open question of a role with its options: `a:` choices first, then the engine's."""
    options = [{"id": i, "label": label, "detail": detail, "recommended": False} for i, label, detail in agent]
    found = item(qid, engine)
    found.update(kind="question", question={"text": text, "done": [], "not_done": [], "options": options}, step="worker")
    found["choices"] = [{"key": f"a:{o['id']}", "label": o["label"], "recommended": False} for o in options] + found["choices"]
    return found


def build(tmp_path, owners=(42,), api=None, answer=None, state=None, translate=None):
    api = api or Api()
    sent = notify.Sent(state or tmp_path)
    open_items = {}
    bot = BotNotify("TOKEN", list(owners), api, sent, answer or Daemon(), poll_timeout=7, items=open_items.get, translate=translate)
    bot.open = open_items
    return bot, api, sent


def deliver(bot, sent, found=None):
    found = found or item()
    if hasattr(bot, "open"):
        bot.open[found["qid"]] = found
    sent.mark_sending(found["qid"])
    sent.mark_sent(found["qid"], bot.send(found, OPEN))
    return sent.short_of(found["qid"])


def test_keyboard_matches_options_and_actions(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    (message,) = api.of("sendMessage")
    assert message["chat_id"] == 42
    assert message["reply_markup"]["inline_keyboard"] == [
        [{"text": "yes", "callback_data": f"sp2:{short}:1:0"}],
        [{"text": "no", "callback_data": f"sp2:{short}:1:1"}],
        [{"text": "Open", "web_app": {"url": OPEN}}]]
    assert all(len(button.get("callback_data", "").encode()) <= 64 for row in message["reply_markup"]["inline_keyboard"] for button in row)
    assert "Fix it" in message["text"]
    assert sent.of(QID)["sent"] == [{"chat": 42, "message": 101}]


def test_callback_answers_and_closes_all_owner_messages(tmp_path):
    bot, api, sent = build(tmp_path)
    daemon = bot.answer
    short = deliver(bot, sent)
    api.tap(short, 1, 42, option="no")
    assert bot.poll_once() == 1
    assert daemon.calls == [(QID, "e:no", 42)]
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["ok"]
    assert [c["message_id"] for c in api.of("editMessageReplyMarkup")] == [101]
    assert sent.open_sent() == {}


def test_second_tap_already_answered(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    api.tap(short, 0, 42, update_id=1)
    api.tap(short, 0, 42, update_id=2)
    bot.poll_once()
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["ok", "already answered"]
    assert len(api.of("editMessageReplyMarkup")) >= 1


def test_non_owner_tap_refused(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    api.tap(short, 0, 999)
    bot.poll_once()
    assert bot.answer.calls == []
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["not allowed"]
    assert api.of("editMessageReplyMarkup") == []
    assert sent.open_sent()


def test_offset_persisted_across_restart(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    api.tap(short, 0, 42, update_id=7)
    bot.poll_once()
    assert (tmp_path / "telegram.offset").read_text().strip() == "8"
    again, api2, _ = build(tmp_path)
    api2.updates = api.updates
    assert again.poll_once() == 0
    assert api2.of("getUpdates")[0]["offset"] == 8
    assert api2.of("getUpdates")[0]["timeout"] == 7
    assert api2.of("getUpdates")[0]["allowed_updates"] == ["callback_query"]


def test_callback_after_restart_resolves_short(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    again, api2, _ = build(tmp_path)        # a new process: only the files are left
    again.open[QID] = item()
    api2.tap(short, 0, 42)
    again.poll_once()
    assert again.answer.calls == [(QID, "e:yes", 42)]


def test_two_owners_both_closed(tmp_path):
    bot, api, sent = build(tmp_path, owners=(42, 43))
    short = deliver(bot, sent)
    assert [m["chat_id"] for m in api.of("sendMessage")] == [42, 43]
    api.tap(short, 0, 43, chat=43)
    bot.poll_once()
    assert sorted((c["chat_id"], c["message_id"]) for c in api.of("editMessageReplyMarkup")) == [(42, 101), (43, 102)]


def test_second_owner_fails_first_kept(tmp_path):
    from datetime import datetime
    from tests.engine.test_notify import SET_UP, load
    loaded = load(tmp_path, SET_UP)
    bot, api, sent = build(tmp_path, owners=(42, 43))
    api.failing = {43}
    logs = []
    notify.run(loaded, bot, sent, [item()], datetime(2026, 1, 1, 12), log=logs.append)
    assert any("chat not found" in line for line in logs)
    assert sent.open_sent()[QID] == [{"chat": 42, "message": 101}]      # the first owner's message is kept
    api.failing = set()
    api.calls.clear()
    notify.run(loaded, bot, sent, [item()], datetime(2026, 1, 1, 12), log=logs.append)
    assert [m["chat_id"] for m in api.of("sendMessage")] == [43]       # only the failed one is sent again
    assert sorted(m["chat"] for m in sent.open_sent()[QID]) == [42, 43]
    assert sent.pending() == []


def test_crash_before_offset_replays_tap_once(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    api.tap(short, 0, 42, update_id=5)

    def crash(offset):
        raise SystemExit("killed")
    bot.save_offset = crash
    with pytest.raises(SystemExit):
        bot.poll_once()
    assert bot.answer.calls == [(QID, "e:yes", 42)]
    assert not (tmp_path / "telegram.offset").exists()
    again, api2, _ = build(tmp_path, answer=bot.answer)
    again.open[QID] = item()
    api2.updates = api.updates
    assert again.poll_once() == 1          # replayed ...
    assert bot.answer.calls[1:] == [(QID, "e:yes", 42)]
    assert [c["text"] for c in api2.of("answerCallbackQuery")] == ["already answered"]     # ... and the qid check made it harmless
    assert again.poll_once() == 0          # ... once


def test_empty_owners_sends_nothing(tmp_path):
    bot, api, sent = build(tmp_path, owners=())
    sent.mark_sending(QID)
    assert bot.send(item(), OPEN) == []
    assert api.calls == []


def test_unreachable_api_is_a_notify_error(tmp_path):
    def down(url, payload, timeout):
        raise OSError("no route")
    sent = notify.Sent(tmp_path)
    bot = BotNotify("TOKEN", [42], down, sent, Daemon())
    sent.mark_sending(QID)
    with pytest.raises(NotifyError, match="no route"):
        bot.send(item(), OPEN)


def test_error_text_never_holds_the_token(tmp_path):
    def down(url, payload, timeout):
        raise OSError(f"cannot reach {url}")
    sent = notify.Sent(tmp_path)
    bot = BotNotify("SECRET-TOKEN", [42], down, sent, Daemon())
    sent.mark_sending(QID)
    with pytest.raises(NotifyError) as error:
        bot.send(item(), OPEN)
    assert "SECRET-TOKEN" not in str(error.value)


def test_unknown_short_is_answered_and_skipped(tmp_path):
    bot, api, sent = build(tmp_path)
    api.tap("ffffffffff", 0, 42)
    assert bot.poll_once() == 1
    assert bot.answer.calls == []
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["already answered"]
    assert (tmp_path / "telegram.offset").exists()


def test_connect_builds_the_bot_from_settings(tmp_path):
    from tests.engine.test_notify import load
    token = tmp_path / "bot.token"
    token.write_text("123:abc\n")
    loaded = load(tmp_path, f'[telegram]\nvia = "bot"\ntoken_file = "{token}"\nowners = [42, 43]\npoll_timeout = 9\n')
    bot = notify.connect(loaded, answer=Daemon(), sent=notify.Sent(tmp_path), http=Api())
    assert (bot.token, bot.owners, bot.poll_timeout) == ("123:abc", [42, 43], 9)
    missing = load(tmp_path, '[telegram]\nvia = "bot"\ntoken_file = "/nowhere/t"\nowners = [42]\n')
    with pytest.raises(NotifyError, match="token_file"):
        notify.connect(missing)


def test_daemon_answers_a_tap_through_the_qid_check(tmp_path, monkeypatch):
    from tests.engine import test_notify
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    machine = test_notify.Machine(tmp_path, test_notify.SET_UP)
    machine.tracker.add(5, status="backlog")
    test_notify.ask(machine)
    found = machine.daemon(notifier=test_notify.Recorder())
    answered = []
    monkeypatch.setattr(telegram_bot.notify.inbox if hasattr(telegram_bot.notify, "inbox") else __import__("singlepane.engine.inbox", fromlist=["x"]),
                        "answer_qid", lambda engine, qid, option, text=None: answered.append((qid, option)))
    assert found.answer_tap("demo#5@0", "yes", 42) == "ok"
    assert answered == [("demo#5@0", "yes")]


# ---- choices (C4)

RU = {"one more round": "Ещё раунд", "stop": "Остановить"}


def keyboard_of(message):
    return message["reply_markup"]["inline_keyboard"]


def test_keyboard_from_choices(tmp_path):
    bot, api, sent = build(tmp_path, translate=lambda option: RU.get(option, option))      # look.language = "ru"
    short = deliver(bot, sent, structured())
    (message,) = api.of("sendMessage")
    rows = keyboard_of(message)
    assert [(row[0]["text"], row[0]["callback_data"]) for row in rows[:-1]] == [
        ("The worker runs the check itself", f"sp2:{short}:1:0"), ("Nobody does it", f"sp2:{short}:1:1"),
        ("Ещё раунд", f"sp2:{short}:1:2"), ("Остановить", f"sp2:{short}:1:3")]
    assert rows[-1] == [{"text": "Open", "web_app": {"url": OPEN}}]
    assert "Who runs the live check?" in message["text"] and "1. The worker runs the check itself — on this box" in message["text"]
    assert "2. Nobody does it" in message["text"] and "one more round" not in message["text"]       # the engine's options are buttons only
    assert sent.generation(short, 1) == ["a:worker-runs", "a:stop", "e:one more round", "e:stop"]


def test_keyboard_in_english_when_the_language_is_not_set(tmp_path):
    bot, api, sent = build(tmp_path)
    deliver(bot, sent, structured())
    assert [row[0]["text"] for row in keyboard_of(api.of("sendMessage")[0])[2:4]] == ["one more round", "stop"]


def test_a_question_at_every_bound_is_one_message(tmp_path):
    label = "Я" * 64
    agent = [(f"o{n}", label, "д" * 300) for n in range(6)]
    found = structured(agent=agent, engine=[f"engine option {n} " + "x" * 180 for n in range(20)], text="В" * 1000)
    found["output"] = "o" * 5000
    bot, api, sent = build(tmp_path)
    url = "https://page.example/#api=" + "a" * 1500
    sent.mark_sending(QID)
    bot.open[QID] = found
    bot.send(found, url)
    (message,) = api.of("sendMessage")
    assert len(message["text"]) < 4096 and all(f"{n}. {label}" in message["text"] for n in range(1, 7))
    rows = keyboard_of(message)
    assert len(rows) == 6 + 20 + 1 and rows[0][0]["text"] == label and rows[-1][0]["web_app"]["url"] == url
    assert all(len(row[0].get("callback_data", "").encode()) <= 64 for row in rows)


def tap_setup(tmp_path, found=None, **options):
    bot, api, sent = build(tmp_path, **options)
    short = deliver(bot, sent, found or structured())
    return bot, api, sent, short


def test_own_bot_parses_generation():
    assert telegram_bot.parse("sp2:abc:3:1") == ("abc", 3, 1, 2)
    assert telegram_bot.parse("sp:abc:1") == ("abc", None, 1, 1)
    for bad in ("sp2:abc:3", "sp2:abc:x:1", "sp:abc", "other:abc:1", "sp2:abc:3:1:9", ""):
        assert telegram_bot.parse(bad) is None


def test_tap_agent_choice(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    api.tap(short, 0, 42)
    bot.poll_once()
    assert bot.answer.calls == [(QID, "a:worker-runs", 42)]
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["ok"]


def test_tap_engine_choice(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    api.tap(short, 2, 42)
    bot.poll_once()
    assert bot.answer.calls == [(QID, "e:one more round", 42)]


def test_tap_old_message_in_range(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    api.tap(short, 0, 42, g=None, message=101)       # a `sp:<short>:<k>` button of an older engine
    bot.poll_once()
    assert bot.answer.calls == []
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["sent again"]
    (edit,) = api.of("editMessageReplyMarkup")
    assert (edit["chat_id"], edit["message_id"]) == (42, 101)
    assert keyboard_of(edit)[0][0]["callback_data"] == f"sp2:{short}:2:0"
    assert sent.generation(short, 2) == sent.generation(short, 1)


def test_tap_old_message_of_a_closed_question_is_already_answered(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    del bot.open[QID]
    api.tap(short, 0, 42, g=None)
    bot.poll_once()
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["already answered"] and api.of("editMessageReplyMarkup") == []


def test_tap_after_choices_reordered(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    reordered = structured(engine=("stop", "one more round"))          # the settings changed the engine options' order
    bot.open[QID] = reordered
    api.tap(short, 2, 42, message=101)                               # "one more round" was shown at 2
    bot.poll_once()
    assert bot.answer.calls == [(QID, "e:one more round", 42)]       # the key shown, not the one now at index 2
    gone = structured(engine=("stop",))
    bot.open[QID] = gone
    bot.answer.calls.clear()
    api.tap(short, 2, 42, message=101, update_id=2)
    bot.poll_once()
    assert bot.answer.calls == [] and api.of("answerCallbackQuery")[-1]["text"] == "changed"
    assert keyboard_of(api.of("editMessageReplyMarkup")[-1])[-1][0]["callback_data"] == f"sp2:{short}:2:2"


def test_tap_resolves_from_sent_keys(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    again, api2, _ = build(tmp_path)                  # a new process: the file is the only memory
    again.open[QID] = structured()
    api2.tap(short, 3, 42)
    again.poll_once()
    assert again.answer.calls == [(QID, "e:stop", 42)]
    (line,) = [l for l in (tmp_path / "telegram" / "sent.jsonl").read_text().splitlines() if '"keys"' in l]
    assert json.loads(line) == {"kind": "keys", "qid": QID, "short": short, "g": 1,
                                "keys": ["a:worker-runs", "a:stop", "e:one more round", "e:stop"]}


def test_refresh_crash_after_sent_line(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    bot.open[QID] = structured(engine=("stop", "one more round"))
    bot.call = lambda method, payload, timeout=30: (_ for _ in ()).throw(NotifyError("editMessageReplyMarkup: down"))
    bot.refresh(bot.open[QID], 42, 101, short)           # the new generation is written, the edit never went out
    assert sent.generation(short, 2)[2:] == ["e:stop", "e:one more round"]
    again, api2, _ = build(tmp_path)
    again.open[QID] = structured(engine=("stop", "one more round"))
    api2.tap(short, 2, 42)                               # the keyboard still on screen is generation 1
    again.poll_once()
    assert again.answer.calls == [(QID, "e:one more round", 42)]


def test_refresh_crash_after_edit(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    found = structured(engine=("stop", "one more round"))
    bot.open[QID] = found
    bot.refresh(found, 42, 101, short)                   # the edit went out; the process dies right after
    again, api2, _ = build(tmp_path)
    again.open[QID] = found
    api2.tap(short, 2, 42, g=2)                          # a tap on the new keyboard resolves by `g`
    again.poll_once()
    assert again.answer.calls == [(QID, "e:stop", 42)]


def test_two_refreshes_distinct_generations(tmp_path):
    import threading
    bot, api, sent, short = tap_setup(tmp_path)
    orders = [("stop", "one more round"), ("one more round", "stop", "extra")]
    barrier = threading.Barrier(2)

    def refresh(engine):
        found = structured(engine=engine)
        barrier.wait()
        bot.refresh(found, 42, 101, short)

    threads = [threading.Thread(target=refresh, args=(order,)) for order in orders]
    [t.start() for t in threads]
    [t.join() for t in threads]
    keys = {g: sent.generation(short, g) for g in (1, 2, 3)}
    assert None not in keys.values() and keys[2] != keys[3]
    bot.open[QID] = structured(engine=("stop", "one more round", "extra"))
    for g in (2, 3):
        api.tap(short, 2, 42, g=g, update_id=g)
    bot.poll_once()
    assert [call[1] for call in bot.answer.calls] == [keys[2][2], keys[3][2]]       # each acts on the key shown on its own keyboard


def test_tap_during_refresh(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path, structured(engine=("one more round", "accept", "stop")))
    found = structured(engine=("stop", "accept", "one more round"))
    bot.open[QID] = found
    bot.refresh(found, 42, 101, short)                   # generation 2: index 4 is "one more round"; in generation 1 it was "stop"
    api.tap(short, 4, 42, g=1)
    bot.poll_once()
    assert bot.answer.calls == [(QID, "e:stop", 42)]     # acts on generation 1's key, or `changed`: never a key it did not show


def test_two_taps_one_answer(tmp_path):
    bot, api, sent, short = tap_setup(tmp_path)
    api.tap(short, 0, 42, update_id=1)
    api.tap(short, 1, 42, update_id=2)
    bot.poll_once()
    assert [c["text"] for c in api.of("answerCallbackQuery")] == ["ok", "already answered"]
    assert bot.answer.calls == [(QID, "a:worker-runs", 42), (QID, "a:stop", 42)]
