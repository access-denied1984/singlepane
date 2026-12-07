"""The own bot (`telegram.via = "bot"`): one message per owner chat with the question's buttons, and the owners' taps.

Messages go out with `sendMessage`; a tap is read by long-polling `getUpdates` in a daemon thread of its own. The offset
(`<state>/telegram.offset`) is saved only after a tap was handled (`answer` returned), so a crash replays the tap, and the
qid check of `inbox.answer_qid` ("already answered") makes the replay harmless. A button's `callback_data` is
`sp2:<short>:<g>:<k>`: `g` is the generation of the keyboard (a `keys` line of `notify.Sent` holds the choice keys it was sent with)
and `k` the index in them, so a tap always acts on the key its button showed, however the choices changed since. `short -> qid` comes
from `notify.Sent`. The older `sp:<short>:<k>` is never answered: the keyboard is sent again.
"""
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from .. import look, notify, settings
from ..ports import NotifyError, Tap

API = "https://api.telegram.org/bot{token}/{method}"
PREFIX = "sp"
PREFIX_CHOICES = "sp2"
DONE = f"{PREFIX}:closed:0"         # the inert button a closed message shows
NOT_MODIFIED = "message is not modified"
RETRY_AFTER = 5                     # seconds before the poll thread asks again after a failure
TEXT_LIMIT = 3500                   # of the output shown in a message
MESSAGE_LIMIT = 4096                # characters of one Telegram message


def parse(data):
    """`(short, g, k, v)` of a button's `callback_data`: `sp2:<short>:<g>:<k>` is `v` 2, the older `sp:<short>:<k>` is `v` 1 with no `g`; None
    when it is none of ours."""
    parts = str(data).split(":")
    if len(parts) == 4 and parts[0] == PREFIX_CHOICES and parts[1] and parts[2].isdigit() and parts[3].isdigit():
        return parts[1], int(parts[2]), int(parts[3]), 2
    if len(parts) == 3 and parts[0] == PREFIX and parts[1] and parts[2].isdigit():
        return parts[1], None, int(parts[2]), 1
    return None


def post(url, payload, timeout):
    """POST `payload` as JSON; the parsed answer, also of a 4xx (Telegram explains a refusal in its body). OSError when unreachable."""
    request = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            return json.loads(error.read())
        except ValueError:
            raise OSError(f"HTTP {error.code}") from None
    except ValueError as error:
        raise OSError(f"not JSON: {error}") from None


class BotNotify:
    def __init__(self, token, owners, http, sent, answer, poll_timeout=25, log=print, menu_url=None, items=None, translate=None, link=None):
        """`answer(qid, key, user)`: what a tap does (a key of the item's `choices`); `items(qid)`: the open `ItemJson` of `qid`, or None;
        `translate(option)`: the label of an engine option in the language of `look.language`; `link(item)`: the Open button's URL."""
        self.token, self.owners, self.http, self.sent, self.answer = token, list(owners), http, sent, answer
        self.poll_timeout, self.log, self.menu_url = poll_timeout, log, menu_url
        self.items, self.translate, self.link = items or (lambda qid: None), translate or str, link
        self.offset_file = Path(sent.path).parent.parent / "telegram.offset"
        self.stopped, self.thread = threading.Event(), None

    def call(self, method, payload, timeout=30):
        """One Bot API call; `result`, or `NotifyError` saying why (never holding the token)."""
        try:
            body = self.http(API.format(token=self.token, method=method), payload, timeout)
        except OSError as error:
            raise NotifyError(f"{method}: {str(error).replace(self.token, '<token>')}") from None
        if not isinstance(body, dict) or not body.get("ok"):
            description = body.get("description", "refused") if isinstance(body, dict) else "unreadable answer"
            raise NotifyError(f"{method}: {description}")
        return body.get("result")

    # sending

    def label(self, choice):
        """A button's text: the agent's own label as written, an engine option in the language of `look.language`."""
        return self.translate(choice["key"][2:]) if choice["key"].startswith("e:") else choice["label"]

    def keyboard(self, item, short, g, open_url):
        rows = [[{"text": self.label(choice), "callback_data": f"{PREFIX_CHOICES}:{short}:{g}:{k}"}] for k, choice in enumerate(notify.choices_of(item))]
        if open_url:
            rows.append([{"text": "Open", "web_app": {"url": open_url}}])
        return {"inline_keyboard": rows}

    def text(self, item):
        parts = [item["title"], f"{item['ref']}: {item['step']}"]
        question = item.get("question")
        if question:
            parts.append(question["text"])
            parts.append("\n".join(f"{n}. {o['label']}" + (f" \u2014 {o['detail']}" if o.get("detail") else "") for n, o in enumerate(question["options"], 1)))
        if item.get("pr"):
            parts.append(f"PR {item['pr']}")
        room = MESSAGE_LIMIT - len("\n\n".join(parts)) - 3
        if item.get("output") and room > 0:
            parts.append(item["output"][:min(TEXT_LIMIT, room)])
        return "\n\n".join(parts)[:MESSAGE_LIMIT]

    def send(self, item, open_url):
        """One message to each owner that has none yet for this question; the ones that went out are returned. When an owner's
        send fails the earlier ones are recorded here (they are not returned) and only the rest is sent on the next try. The keyboard's
        keys are written (a new generation) before the first message goes out."""
        qid = item["qid"]
        short = self.sent.short_of(qid) or self.sent.mark_sending(qid)
        have = {line["chat"] for line in self.sent.lines() if line["qid"] == qid and line.get("state") == "sent" and "chat" in line}
        markup, text, out = None, self.text(item), []
        for owner in self.owners:
            if owner in have:
                continue
            if markup is None:
                markup = self.keyboard(item, short, self.sent.next_generation(qid, short, [c["key"] for c in notify.choices_of(item)]), open_url)
            try:
                message = self.call("sendMessage", {"chat_id": owner, "text": text, "reply_markup": markup})
            except NotifyError as error:
                for one in out:
                    self.sent.add({"qid": qid, "short": short, "state": "sent", **one})
                self.sent.add({"qid": qid, "short": short, "state": "sending"})     # last line: notify.run sends the rest again
                raise NotifyError(f"owner {owner}: {error}") from None
            out.append({"chat": owner, "message": message["message_id"]})
        return out

    def refresh(self, item, chat, message, short):
        """Put the current choices on the tapped message: the next generation's keys are written, then the keyboard is edited. A failed
        edit is logged (the next tap tries again); older generations still resolve to their own keys."""
        g = self.sent.next_generation(item["qid"], short, [c["key"] for c in notify.choices_of(item)])
        try:
            self.call("editMessageReplyMarkup", {"chat_id": chat, "message_id": message,
                                                 "reply_markup": self.keyboard(item, short, g, self.link(item) if self.link else None)})
        except NotifyError as error:
            if NOT_MODIFIED not in str(error):
                self.log(f"engine: {item['qid']}: keyboard not refreshed: {error}")

    def close(self, qid, sent, text):
        """Replace the buttons of every message in `sent` by one inert button showing `text`; every message is tried."""
        failed = []
        markup = {"inline_keyboard": [[{"text": text, "callback_data": DONE}]]}
        for one in sent:
            try:
                self.call("editMessageReplyMarkup", {"chat_id": one["chat"], "message_id": one["message"], "reply_markup": markup})
            except NotifyError as error:
                if NOT_MODIFIED not in str(error):
                    failed.append(str(error))
        if failed:
            raise NotifyError("; ".join(failed))

    # taps

    def set_menu(self):
        """The bot's menu button opens the Mini App (`web_app`); a refusal is logged, it never stops the taps."""
        if not self.menu_url:
            return
        try:
            self.call("setChatMenuButton", {"menu_button": {"type": "web_app", "text": "singlepane", "web_app": {"url": self.menu_url}}})
        except NotifyError as error:
            self.log(f"engine: telegram menu button: {error}")

    def taps(self, timeout):
        """Starts the poll thread (once); the taps are handled in it, so there is nothing to return."""
        if self.thread is None or not self.thread.is_alive():
            self.set_menu()
            self.poll_timeout = timeout or self.poll_timeout
            self.stopped.clear()
            self.thread = threading.Thread(target=self.loop, daemon=True, name="telegram-taps")
            self.thread.start()
        return []

    def stop(self):
        self.stopped.set()

    def loop(self):
        while not self.stopped.is_set():
            try:
                self.poll_once()
            except NotifyError as error:
                self.log(f"engine: telegram taps: {error}")
                self.stopped.wait(RETRY_AFTER)

    def offset(self):
        try:
            return int(self.offset_file.read_text().strip())
        except (OSError, ValueError):
            return None

    def save_offset(self, offset):
        self.offset_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.offset_file.with_suffix(".tmp")
        temporary.write_text(f"{offset}\n")
        temporary.replace(self.offset_file)

    def poll_once(self):
        """One `getUpdates`; each update is handled and only then is its offset saved. The number of updates seen."""
        payload = {"timeout": self.poll_timeout, "allowed_updates": ["callback_query"]}
        if self.offset() is not None:
            payload["offset"] = self.offset()
        updates = self.call("getUpdates", payload, self.poll_timeout + 10) or []
        for update in updates:
            self.handle(update)
            self.save_offset(update["update_id"] + 1)
        return len(updates)

    def reply(self, query, text):
        try:
            self.call("answerCallbackQuery", {"callback_query_id": query["id"], "text": text})
        except NotifyError as error:        # a replayed tap's query is too old to be answered: nothing to do
            self.log(f"engine: telegram: {error}")

    def tap(self, short, g, k, v, user, chat=None, message=None):
        """What a tap says back, and does (C4). `v` 2: the key is `keys[k]` of generation `g` of `short`, acted on only while the open item still
        offers it; else (`changed`) or for the older `v` 1 (`sent again`) the tapped message gets the current keyboard. A closed question is
        `already answered`. A refused answer raises."""
        if user not in self.owners:
            return "not allowed"
        qid = self.sent.qid(short)
        item = self.items(qid) if qid else None
        if item is None:
            return "already answered"
        refresh = lambda: self.refresh(item, chat, message, short) if chat is not None and message is not None else None
        if v != 2:
            refresh()
            return "sent again"
        keys = self.sent.generation(short, g) or []
        key = keys[k] if k < len(keys) else None
        if key is None or key not in [c["key"] for c in notify.choices_of(item)]:
            refresh()
            return "changed"
        result = self.answer(qid, key, user)
        if result in ("ok", "already answered"):
            messages = [{"chat": line["chat"], "message": line["message"]} for line in self.sent.lines()
                        if line["qid"] == qid and line.get("state") == "sent" and "chat" in line]
            try:
                self.close(qid, messages, "answered")
                self.sent.mark_closed(qid)
            except NotifyError as error:
                self.log(f"engine: {qid}: buttons not removed: {error}")
        return result

    def handle(self, update):
        query = update.get("callback_query")
        if not query:
            return
        found = parse(query.get("data", ""))
        if found is None or query.get("from", {}).get("id") not in self.owners:
            return self.reply(query, "already answered" if found is None and query.get("from", {}).get("id") in self.owners else "not allowed")
        shown = query.get("message") or {}
        try:
            text = self.tap(*found, query["from"]["id"], (shown.get("chat") or {}).get("id"), shown.get("message_id"))
        except Exception as error:           # a refused answer (bad option, busy): tell the owner, never replay it forever
            self.log(f"engine: telegram: {found[0]}: {error}")
            return self.reply(query, str(error)[:150] or "failed")
        self.reply(query, text)


def link(loaded):
    """`link(item)`: the Open button's URL of an item, with the recommended choice selected."""
    return lambda item: (notify.open_url(loaded, item["ref"], item["qid"], notify.recommended_key(item)) if loaded.value("web.api_url") else None)


def translator(loaded):
    """`translate(option)`: the engine option in the language of `look.language` (`""`: English), the option itself when no table has it."""
    def translate(option):
        tables = look.tables(loaded.files[settings.MACHINE].parent)
        return tables[look.resolve(loaded.value("look.language"), None, tables)].get("option." + option.replace(" ", "_"), option)
    return translate


def build(loaded, log=print, answer=None, sent=None, http=post, items=None, **_):
    """`(loaded, log)` of `notify.connect`; `answer` and `items` are wired by the daemon (`inbox.answer_qid` and the open items behind them)."""
    path = Path(loaded.value("telegram.token_file")).expanduser()
    try:
        token = path.read_text().strip()
    except OSError as error:
        raise NotifyError(f"telegram.token_file: {error.strerror or error}") from None
    if not token:
        raise NotifyError("telegram.token_file is empty")
    return BotNotify(token, loaded.value("telegram.owners"), http, sent or notify.Sent(), answer or (lambda *_: "already answered"),
                     loaded.value("telegram.poll_timeout"), log,
                     notify.open_url(loaded, None, None) if loaded.value("web.api_url") else None, items, translator(loaded), link(loaded))


notify.NOTIFIERS["bot"] = build
