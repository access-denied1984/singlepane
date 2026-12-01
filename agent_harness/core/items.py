"""Durable open items and their transitions."""
import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


MARKER = "<!-- harness -->"


def marked(text):
    return text if MARKER in text else f'{text}\n\n{MARKER}'


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def profile(by):
    return by not in ("owner", None) and not by.startswith(("session:", "github:", "action:"))


class Store:
    def __init__(self, state_dir):
        self.directory = Path(state_dir) / "items"

    def path(self, subject):
        if not isinstance(subject, str) or not subject.startswith(("pr:", "run:")) or "/" in subject or "\\" in subject:
            raise ValueError(f"invalid subject: {subject!r}")
        return self.directory / f"{subject}.json"

    @contextmanager
    def locked(self, subject):
        path = self.path(subject)
        self.directory.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def read(self, subject):
        path = self.path(subject)
        if not path.exists():
            raise KeyError(f"unknown subject: {subject}")
        return json.loads(path.read_text())

    def write(self, subject, data):
        path = self.path(subject)
        fd, name = tempfile.mkstemp(dir=self.directory, prefix=".item-")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def collect(self, subject, records, *, include_bots=False, resolved=None, me=None,
                resolved_closes=True, complete=False, unreadable=None):
        with self.locked(subject):
            try:
                data = self.read(subject)
            except KeyError:
                data = {"subject": subject, "items": []}
            existing = {item["id"]: item for item in data["items"]}
            present = set()
            for record in records:
                present.add(record["id"])
                text = record["text"]
                if MARKER in text or (not include_bots and record["author"].endswith("[bot]")):
                    continue
                if record["subject"] != subject:
                    raise ValueError("item subject differs from collection subject")
                sha = digest(text)
                item = existing.get(record["id"])
                if item is None:
                    item = dict(record, text_sha=sha, status="open", by=None, evidence=None, reason=None,
                                closed_at=None, confirmed=None, actions=[], waiting=[], history=[])
                    data["items"].append(item)
                    existing[item["id"]] = item
                else:
                    changed = item["text_sha"] != sha
                    item.update(record, text_sha=sha)
                    if changed:
                        item["actions"] = []        # a request and its consent belong to the text they were made for
                    if changed and item["status"] != "open":
                        old = item["status"]
                        item.update(status="open", by=None, evidence=None, reason=None, closed_at=None, confirmed=None)
                        item["history"].append(dict(at=now(), **{"from": old, "to": "open", "by": None, "note": "edited"}))
            for item in data["items"]:
                if complete and item["id"] not in present:
                    if not item.get("deleted", False):
                        item["history"].append(dict(at=now(), **{"from": item["status"], "to": item["status"],
                                                                   "by": None, "note": "deleted"}))
                        item["deleted"] = True
                else:
                    item.pop("deleted", None)
                login = (resolved or {}).get(item.get("thread"))
                if (resolved_closes and me and login and login.lower() != me.lower()
                        and item["status"] == "open"):
                    detail = f"resolved by {login}"
                    item.update(status="done", by=f"github:{login}", evidence=detail, reason=None,
                                closed_at=now(), confirmed=None)
                    item["history"].append(dict(at=now(), **{"from": "open", "to": "done",
                                                               "by": f"github:{login}", "note": detail}))
            if unreadable is not None:
                data["unreadable"] = unreadable
            self.write(subject, data)

    def set_unreadable(self, subject):
        with self.locked(subject):
            try:
                data = self.read(subject)
            except KeyError:
                data = {"subject": subject, "items": []}
            data["unreadable"] = True
            self.write(subject, data)

    def mark(self, subject, ident, status, detail, by="owner"):
        if status not in ("done", "not_doing") or not isinstance(detail, str) or not detail.strip():
            raise ValueError("closing requires done with evidence or not_doing with a reason")
        with self.locked(subject):
            data = self.read(subject)
            item = next((i for i in data["items"] if i["id"] == ident), None)
            if item is None:
                raise KeyError(f"unknown item: {ident}")
            if item["status"] != "open":
                raise ValueError(f"item is not open: {ident}")
            old = item["status"]
            item.update(status=status, by=by, evidence=detail if status == "done" else None,
                        reason=detail if status == "not_doing" else None, closed_at=now(), confirmed=None)
            item["history"].append(dict(at=now(), **{"from": old, "to": status, "by": by, "note": detail}))
            self.write(subject, data)

    def answer(self, subject, ident, qid, text):
        if not text or not text.strip():
            raise ValueError('answer is required')
        with self.locked(subject):
            data = self.read(subject)
            item = next((i for i in data['items'] if i['id'] == ident), None)
            if item is None:
                raise KeyError(f'unknown item: {ident}')
            pending = [q for q in item['waiting'] if q.get('answer') is None or
                       (q['kind'] in ('refusal', 'action') and q['answer']['text'].strip().lower() not in ('yes', 'no'))]
            if qid is None and len(pending) != 1:
                raise ValueError('question id required unless exactly one question is open')
            question = next((q for q in pending if qid is None or q['qid'] == qid), None)
            if question is None:
                raise KeyError(f'unknown open question: {qid}')
            question['answer'] = {'text': text, 'at': now()}
            if question['kind'] == 'refusal' and text.strip().lower() == 'no':
                old = item['status']
                item.update(status='open', by=None, evidence=None, reason=None, closed_at=None, confirmed=None)
                item['history'].append(dict(at=now(), **{'from': old, 'to': 'open', 'by': 'owner', 'note': 'refusal rejected'}))
            self.write(subject, data)

    def review(self, subject, confirmations):
        with self.locked(subject):
            data = self.read(subject)
            for item in data["items"]:
                if item["status"] == "open" or item.get("confirmed") is True or not profile(item["by"]):
                    continue
                confirmed = confirmations.get(item["id"]) is True
                item["confirmed"] = confirmed
                if not confirmed:
                    old = item["status"]
                    item.update(status="open", by=None, evidence=None, reason=None, closed_at=None)
                    item["history"].append(dict(at=now(), **{"from": old, "to": "open", "by": "reviewer", "note": "not confirmed"}))
            self.write(subject, data)
