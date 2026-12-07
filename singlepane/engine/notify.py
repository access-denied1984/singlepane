"""Telling the owner that a question waits: what is due, when, and what was already sent (C3).

No second store of workflow state: a question is the open `asked` entry of a journal. This module keeps only what was
*sent*, in `<state>/telegram/sent.jsonl`: one line per fact, `{qid, short, state: sending}` before a send,
`{qid, short, state: sent, chat, message}` after each owner's message, `{qid, state: closed}` when answered. Delivery is at
least once: a `sending` without `sent` is sent again on start.
"""
import fcntl
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .journal import state_root
from .ports import NotifyError

NOTIFIERS = {}          # via -> a function `(loaded, log) -> Notify`; the adapters register themselves (adapters/notify_*.py)
ALL, GAVE_UP = "all", "gave up"
KEYS = "keys"           # the `kind` of a line of sent.jsonl that records a keyboard generation
SHORTS = (10, 16, 40)   # hex digits of a short, tried in turn


def status(loaded):
    """`"ok"`, or `not set up (<key>)` naming the first setting missing; nothing is sent while it is not `ok`."""
    via = loaded.value("telegram.via")
    if via == "none":
        return "not set up (telegram.via)"
    if via == "bot" and not loaded.value("telegram.token_file"):
        return "not set up (telegram.token_file)"
    if not loaded.value("telegram.owners"):
        return "not set up (telegram.owners)"
    if not loaded.value("web.api_url"):
        return "not set up (web.api_url)"
    return "ok"


def ready(loaded):
    """Whether the daemon goes through the notifications at all: `none` does (its adapter only logs), the others need `status` ok."""
    return loaded.value("telegram.via") == "none" or status(loaded) == "ok"


def connect(loaded, log=print, **wiring):
    """The adapter of `telegram.via`; `wiring` (what the daemon hands an adapter that takes taps: `answer`) goes to it."""
    from .adapters import notify_hermes, notify_none, telegram_bot     # noqa: F401  each adapter registers itself in NOTIFIERS
    via = loaded.value("telegram.via")
    if via.startswith("process:"):      # an adapter program (bridge.py): `[adapters.<name>]`
        from . import bridge
        try:
            return bridge.NotifyProxy(bridge.process_for(loaded, via.partition(":")[2], None), answer=wiring.get("answer"))
        except bridge.AdapterError as error:
            raise NotifyError(str(error)) from None
    if via not in NOTIFIERS:
        raise NotifyError(f"telegram.via = {via!r} has no adapter")
    return NOTIFIERS[via](loaded, log, **wiring)


def open_url(loaded, ref, qid, choice=None):
    """The link of the "Open" button: the page, and the API it reaches, the task, the question and the choice to show selected (a key of
    `ItemJson.choices`; the page sends nothing until the owner presses Send)."""
    return (loaded.value("web.page") + "#api=" + quote(loaded.value("web.api_url"), safe="")
            + (f"&ref={quote(ref, safe='')}" if ref else "") + (f"&qid={quote(qid, safe='')}" if qid else "")
            + (f"&choice={quote(choice, safe=':')}" if choice else ""))


def choices_of(item):
    """The choices of an `ItemJson`: its `choices`, or (an item of an adapter that predates them) its `options` as engine choices."""
    return item.get("choices") or [{"key": f"e:{option}", "label": option, "recommended": False} for option in item.get("options", [])]


def recommended_key(item):
    return next((one["key"] for one in choices_of(item) if one.get("recommended")), None)


def wanted(loaded, item):
    """Whether `telegram.notify` lists this question: `all`, its step's name, or `gave up`."""
    listed = loaded.value("telegram.notify", [])
    step = item["step"]
    return ALL in listed or step.partition(": ")[0] in listed or (GAVE_UP in listed and step.endswith(f": {GAVE_UP}"))


def quiet(loaded, now):
    from .daemon import in_window       # the daemon imports this module
    return in_window(now, loaded.value("telegram.quiet_hours", []))


def due(loaded, items, sent, now):
    """The questions to send now: listed in `telegram.notify`, not sent before (`sent`: every qid in `sent.jsonl`), and none
    while `now` is inside a quiet window (they stay due and go out when it ends)."""
    if quiet(loaded, now):
        return []
    return [item for item in items if item["qid"] not in sent and wanted(loaded, item)]


class Sent:
    """`<state>/telegram/sent.jsonl`: what was sent to whom, and the `short` of each question (the Telegram button's id)."""

    def __init__(self, state=None):
        self.path = (Path(state) if state is not None else state_root()) / "telegram" / "sent.jsonl"

    def records(self):
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return []
        found = []
        for raw in text.split("\n"):
            try:
                line = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(line, dict) and "qid" in line:
                found.append(line)
        return found

    def lines(self):
        """The delivery lines (sending, sent, closed); the `keys` records of the keyboards are `generation`'s."""
        return [line for line in self.records() if line.get("kind") != KEYS]

    def generation(self, short, g):
        """The choice keys of keyboard generation `g` of `short`, or None when there is none (never written)."""
        return next((line["keys"] for line in self.records() if line.get("kind") == KEYS and line.get("short") == short and line.get("g") == g), None)

    def next_generation(self, qid, short, keys):
        """Write the keys of the next keyboard generation of `short` (1 for the first) and return its number. Under the lock
        `<state>/telegram/sent.lock`: read the highest `g`, append, fsync, release, so two refreshes never get the same `g`."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_name("sent.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            g = 1 + max((line["g"] for line in self.records() if line.get("kind") == KEYS and line.get("short") == short), default=0)
            self.add({"kind": KEYS, "qid": qid, "short": short, "g": g, "keys": list(keys)})
        return g

    def add(self, line):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as handle:
            handle.write(json.dumps(line) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def known(self):
        """Every qid with a line, open or closed."""
        return {line["qid"] for line in self.lines()}

    def short_of(self, qid):
        return next((line["short"] for line in self.lines() if line["qid"] == qid and "short" in line), None)

    def mark_sending(self, qid):
        """Record that `qid` is about to be sent; its short (the same one when it was recorded before). A short is never
        reused: 10 hex of `sha1(qid)`, 16 when another qid (open or closed) has them, else all 40."""
        lines = self.lines()
        short = next((line["short"] for line in lines if line["qid"] == qid and "short" in line), None)
        if short is None:
            digest = hashlib.sha1(qid.encode()).hexdigest()
            taken = {line["short"] for line in lines if "short" in line}
            short = next((digest[:size] for size in SHORTS if digest[:size] not in taken), digest)
        self.add({"qid": qid, "short": short, "state": "sending"})
        return short

    def mark_sent(self, qid, sent):
        """`sent`: `[{chat, message}]`, one per owner; none (an adapter that sends nothing) still ends the `sending`."""
        short = self.short_of(qid)
        for one in sent or [{}]:
            self.add({"qid": qid, "short": short, "state": "sent", **one})

    def mark_closed(self, qid):
        self.add({"qid": qid, "short": self.short_of(qid), "state": "closed"})

    def pending(self):
        """The qids whose last line is `sending`: the send did not finish, it is done again."""
        last = {}
        for line in self.lines():
            last[line["qid"]] = line["state"]
        return [qid for qid, state in last.items() if state == "sending"]

    def of(self, qid):
        """`{qid, short, state, sent: [{chat, message}]}` of the last send of `qid`, or None."""
        found = None
        for line in self.lines():
            if line["qid"] != qid:
                continue
            if found is None or line["state"] == "sending":
                found = {"qid": qid, "short": line.get("short"), "state": line["state"], "sent": []}
            found["state"] = line["state"]
            if line["state"] == "sent" and "chat" in line:
                found["sent"].append({"chat": line["chat"], "message": line["message"]})
        return found

    def qid(self, short):
        return next((line["qid"] for line in self.lines() if line.get("short") == short), None)

    def open_sent(self):
        """The qids with messages out that were not closed: `{qid: [{chat, message}]}`."""
        found = {}
        for line in self.lines():
            if line["state"] == "closed":
                found.pop(line["qid"], None)
            elif line["state"] == "sent" and "chat" in line:
                found.setdefault(line["qid"], []).append({"chat": line["chat"], "message": line["message"]})
        return found


def deliver(loaded, notifier, sent, item):
    """Send one question: `sending` first, `sent` after; a refusal (`NotifyError`) leaves it `sending` and is raised."""
    sent.mark_sending(item["qid"])
    url = open_url(loaded, item["ref"], item["qid"], recommended_key(item)) if loaded.value("web.api_url") else ""
    sent.mark_sent(item["qid"], notifier.send(item, url))


def run(loaded, notifier, sent, items, now, log=print, still_open=lambda qid: True):
    """One pass: send what is due, send again what start left `sending`, close the buttons of answered questions."""
    if not ready(loaded):
        return
    known = sent.known()
    by_qid = {item["qid"]: item for item in items}
    todo = [by_qid[qid] for qid in sent.pending() if qid in by_qid and not quiet(loaded, now)]
    todo += [item for item in due(loaded, items, known, now) if item not in todo]
    for item in todo:
        try:
            deliver(loaded, notifier, sent, item)
        except NotifyError as error:
            log(f"engine: {item['qid']}: not sent: {error}")
    for qid, messages in sent.open_sent().items():
        if still_open(qid):
            continue
        try:
            notifier.close(qid, messages, "answered")
        except NotifyError as error:
            log(f"engine: {qid}: buttons not removed: {error}")
        sent.mark_closed(qid)
    for qid in sent.pending():
        if qid not in by_qid and not still_open(qid):
            sent.mark_closed(qid)       # asked once, answered before it went out: nothing to resend
