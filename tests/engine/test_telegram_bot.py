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

    def tap(self, short, k, user, chat=42, message=1, update_id=1, option="yes"):
        data = f"sp:{short}:{k}"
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
    return {"qid": qid, "ref": qid.rpartition("@")[0], "title": "Fix it", "step": "owner yes on merge",
            "options": list(options), "pr": None, "output": "all green", "head": None}


def build(tmp_path, owners=(42,), api=None, answer=None, state=None):
    api = api or Api()
    sent = notify.Sent(state or tmp_path)
    return BotNotify("TOKEN", list(owners), api, sent, answer or Daemon(), poll_timeout=7), api, sent


def deliver(bot, sent, found=None):
    found = found or item()
    sent.mark_sending(found["qid"])
    sent.mark_sent(found["qid"], bot.send(found, OPEN))
    return sent.short_of(found["qid"])


def test_keyboard_matches_options_and_actions(tmp_path):
    bot, api, sent = build(tmp_path)
    short = deliver(bot, sent)
    (message,) = api.of("sendMessage")
    assert message["chat_id"] == 42
    assert message["reply_markup"]["inline_keyboard"] == [
        [{"text": "yes", "callback_data": f"sp:{short}:0"}],
        [{"text": "no", "callback_data": f"sp:{short}:1"}],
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
    assert daemon.calls == [(QID, "no", 42)]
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
    api2.tap(short, 0, 42)
    again.poll_once()
    assert again.answer.calls == [(QID, "yes", 42)]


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
    assert bot.answer.calls == [(QID, "yes", 42)]
    assert not (tmp_path / "telegram.offset").exists()
    again, api2, _ = build(tmp_path, answer=bot.answer)
    api2.updates = api.updates
    assert again.poll_once() == 1          # replayed ...
    assert bot.answer.calls[1:] == [(QID, "yes", 42)]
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
