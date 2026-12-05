"""The own bot (`telegram.via = "bot"`): one message per owner chat with the question's buttons, and the owners' taps.

Messages go out with `sendMessage`; a tap is read by long-polling `getUpdates` in a daemon thread of its own. The offset
(`<state>/telegram.offset`) is saved only after a tap was handled (`answer` returned), so a crash replays the tap, and the
qid check of `inbox.answer_qid` ("already answered") makes the replay harmless. A button's `callback_data` is
`sp:<short>:<k>` (`k` = the option's index); `short -> qid` comes from `notify.Sent`.
"""
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from .. import notify
from ..ports import NotifyError, Tap

API = "https://api.telegram.org/bot{token}/{method}"
PREFIX = "sp"
DONE = f"{PREFIX}:closed:0"         # the inert button a closed message shows
NOT_MODIFIED = "message is not modified"
RETRY_AFTER = 5                     # seconds before the poll thread asks again after a failure
TEXT_LIMIT = 3500                   # of the output shown in a message (Telegram's limit is 4096)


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
    def __init__(self, token, owners, http, sent, answer, poll_timeout=25, log=print, menu_url=None):
        self.token, self.owners, self.http, self.sent, self.answer = token, list(owners), http, sent, answer
        self.poll_timeout, self.log, self.menu_url = poll_timeout, log, menu_url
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

    def keyboard(self, item, short, open_url):
        rows = [[{"text": option, "callback_data": f"{PREFIX}:{short}:{k}"}] for k, option in enumerate(item["options"])]
        rows += [[{"text": action, "callback_data": f"{PREFIX}:{short}:{len(rows) + k}"}] for k, action in enumerate(item.get("actions", []))]
        if open_url:
            rows.append([{"text": "Open", "web_app": {"url": open_url}}])
        return {"inline_keyboard": rows}

    def text(self, item):
        parts = [item["title"], f"{item['ref']}: {item['step']}"]
        if item.get("pr"):
            parts.append(f"PR {item['pr']}")
        if item.get("output"):
            parts.append(item["output"][:TEXT_LIMIT])
        return "\n\n".join(parts)

    def send(self, item, open_url):
        """One message to each owner that has none yet for this question; the ones that went out are returned. When an owner's
        send fails the earlier ones are recorded here (they are not returned) and only the rest is sent on the next try."""
        qid = item["qid"]
        short = self.sent.short_of(qid) or self.sent.mark_sending(qid)
        have = {line["chat"] for line in self.sent.lines() if line["qid"] == qid and line.get("state") == "sent" and "chat" in line}
        markup, text, out = self.keyboard(item, short, open_url), self.text(item), []
        for owner in self.owners:
            if owner in have:
                continue
            try:
                message = self.call("sendMessage", {"chat_id": owner, "text": text, "reply_markup": markup})
            except NotifyError as error:
                for one in out:
                    self.sent.add({"qid": qid, "short": short, "state": "sent", **one})
                self.sent.add({"qid": qid, "short": short, "state": "sending"})     # last line: notify.run sends the rest again
                raise NotifyError(f"owner {owner}: {error}") from None
            out.append({"chat": owner, "message": message["message_id"]})
        return out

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

    def tapped(self, query):
        """`(qid, option)` of a button tap, None when it is not one of ours or cannot be resolved."""
        parts = str(query.get("data", "")).split(":")
        if len(parts) != 3 or parts[0] != PREFIX or not parts[2].isdigit():
            return None
        qid = self.sent.qid(parts[1])
        buttons = ((query.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard", [])
        option = next((button["text"] for row in buttons for button in row if button.get("callback_data") == query["data"]), None)
        return (qid, option) if qid and option else None

    def handle(self, update):
        query = update.get("callback_query")
        if not query:
            return
        if query.get("from", {}).get("id") not in self.owners:
            return self.reply(query, "not allowed")
        found = self.tapped(query)
        if found is None:
            return self.reply(query, "already answered")
        qid, option = found
        try:
            result = self.answer(qid, option, query["from"]["id"])
        except Exception as error:           # a refused answer (bad option, busy): tell the owner, never replay it forever
            self.log(f"engine: telegram: {qid}: {error}")
            return self.reply(query, str(error)[:150] or "failed")
        self.reply(query, result)
        if result in ("ok", "already answered"):
            messages = [{"chat": line["chat"], "message": line["message"]} for line in self.sent.lines()
                        if line["qid"] == qid and line.get("state") == "sent" and "chat" in line]
            try:
                self.close(qid, messages, "answered")
                self.sent.mark_closed(qid)
            except NotifyError as error:
                self.log(f"engine: {qid}: buttons not removed: {error}")


def build(loaded, log=print, answer=None, sent=None, http=post, **_):
    """`(loaded, log)` of `notify.connect`; `answer` is wired by the daemon (`inbox.answer_qid` behind it)."""
    path = Path(loaded.value("telegram.token_file")).expanduser()
    try:
        token = path.read_text().strip()
    except OSError as error:
        raise NotifyError(f"telegram.token_file: {error.strerror or error}") from None
    if not token:
        raise NotifyError("telegram.token_file is empty")
    return BotNotify(token, loaded.value("telegram.owners"), http, sent or notify.Sent(), answer or (lambda *_: "already answered"),
                     loaded.value("telegram.poll_timeout"), log,
                     notify.open_url(loaded, None, None) if loaded.value("web.api_url") else None)


notify.NOTIFIERS["bot"] = build
