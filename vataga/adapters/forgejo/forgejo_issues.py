"""Forgejo issue records: read, snapshot and write, with the behaviour of an ordinary Forgejo project.

No project process lives here: no status labels, no header fields of the card body, no workflow guards, no
dependency edits, no claim. A project passes what is its own (how a title carries an ID, which labels a call
replaces) and applies its own rules before it writes. The snapshot cache file keeps the schema the task CLI
already writes (`tracker.cache/v2`), so both entries can share one file.
"""
from __future__ import annotations

import datetime
import json
import os
import pickle
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .forgejo_transport import Transport, media_type, multipart

CACHE_SCHEMA = "tracker.cache/v2"
NUMBER_RE = re.compile(r"#?(?P<number>[1-9][0-9]*)")


class _Carried(Exception):
    """What the errors of this layer share: they survive pickling (a process boundary, a log) with their type,
    status and `attached`, which a class made at run time could not do on its own."""
    attached: tuple[tuple[str, str], ...] = ()
    case: str | None = None
    params: dict[str, Any]
    kind: type
    base: type

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.params = {}

    def __reduce__(self):
        return _rebuild, (self.kind, self.base, str(self), getattr(self, "status", None), self.attached, self.case,
                          self.params, _carried_cause(self.__cause__))


class Refused(_Carried):
    """Marker: the call was refused before any write was sent (bad input, not an issue, not found)."""


class UploadFailed(_Carried):
    """Marker: an upload stopped after a write was sent and nothing landed. `attached` is empty.

    `status` is the HTTP status of the refusal, or None when the answer was lost and the outcome is unknown."""


class PartialUpload(UploadFailed):
    """Marker: an upload stopped midway. `attached` names the files already on the server (never empty)."""


# Every error of this layer is also an error of the transport it runs over: a `TrackerError` over the harness's
# `tracker.Forgejo`, a `ForgejoError` over a bare `Transport`. One `except` on the transport's own type catches
# transport failures and this layer's alike; the markers above tell the cases apart.
_CLASSES: dict[tuple[type, type], type] = {}


def _carried_cause(cause: BaseException | None) -> bytes | None:
    """The cause as its own pickle, made once: a nested error carries its cause the same way, so the cost grows with
    the chain. A cause that cannot be pickled (or a cycle of causes) is left behind, not fatal."""
    if cause is None:
        return None
    try:
        return pickle.dumps(cause)
    except Exception:
        return None


def _rebuild(kind: type, base: type, text: str, status: int | None, attached: Sequence[tuple[str, str]],
             case: str | None = None, params: Mapping[str, Any] | None = None,
             cause: bytes | None = None) -> Exception:
    key = (kind, base)
    cls = _CLASSES.get(key) or _CLASSES.setdefault(key, type(kind.__name__, (kind, base), {"kind": kind, "base": base}))
    made = cls(text, status)
    made.attached = tuple(attached)
    made.case = case
    made.params = dict(params or {})
    if cause is not None:
        made.__cause__ = pickle.loads(cause)
    return made


def error(transport: Transport, kind: type, text: str, status: int | None = None,
          attached: Sequence[tuple[str, str]] = (), case: str | None = None,
          params: Mapping[str, Any] | None = None) -> Exception:
    """`text` is the default (English) message. `case` and `params` name the case and its values, so a caller that
    has its own wording for the case renders it from them instead of parsing `text`."""
    base = transport.failure(text, status)      # redacts the token and picks the transport's error type
    return _rebuild(kind, type(base), str(base), status, attached, case, params)


@dataclass(frozen=True)
class Upload:
    attached: tuple[tuple[str, str], ...]
    comment_url: str | None = None


def moment(stamp: str) -> datetime.datetime:
    parsed = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"время без пояса: {stamp}")
    return parsed


def valid_moment(stamp: Any) -> bool:
    try:
        return isinstance(stamp, str) and moment(stamp) is not None
    except ValueError:
        return False


def later(first: str | None, second: str | None) -> str | None:
    if first is None or second is None:
        return first or second
    return second if moment(second) > moment(first) else first


def valid_record(key: str, record: Any) -> bool:
    if not isinstance(record, dict) or not isinstance(record.get("number"), int) or str(record["number"]) != key:
        return False
    if not all(isinstance(record.get(field), str) for field in ("title", "body", "state")):
        return False
    labels = record.get("labels")
    if not isinstance(labels, list) or not all(
            isinstance(label, dict) and isinstance(label.get("id"), int) and isinstance(label.get("name"), str)
            for label in labels):
        return False
    deps = record.get("deps")
    if deps is not None and not (isinstance(deps, list) and all(isinstance(n, int) for n in deps)):
        return False
    return all(record.get(field) is None or valid_moment(record[field]) for field in ("updated_at", "created_at"))


def cache_record(issue: Mapping[str, Any]) -> dict[str, Any]:
    return {"number": int(issue["number"]), "title": issue.get("title") or "", "body": issue.get("body") or "",
            "state": issue.get("state", ""), "updated_at": issue.get("updated_at"),
            "created_at": issue.get("created_at"),
            "labels": [{"id": int(label["id"]), "name": label.get("name", "")}
                       for label in issue.get("labels") or []],
            "deps": None}


def read_cache(path: Path, server: str, repo: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA \
            or data.get("server") != server or data.get("repo") != repo \
            or not isinstance(data.get("issues"), dict) or not valid_moment(data.get("watermark")):
        return None
    if not all(valid_record(key, record) for key, record in data["issues"].items()):
        return None
    return data


def write_cache(path: Path, data: dict[str, Any]) -> None:
    target = path.expanduser()
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(temporary, "w", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        print(f"tracker: кэш задач не записан, {target}: {type(exc).__name__}", file=sys.stderr)


def attachment_link(name: str, url: str) -> str:
    text = re.sub(r"([\\\[\]])", r"\\\1", name)
    return f"{'!' if media_type(name).startswith('image/') else ''}[{text}]({url})"


def read_bytes(transport: Transport, source: str) -> bytes:
    name = Path(source).name
    if not name or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise error(transport, Refused, f"{source!r}: имя файла пусто или с управляющими символами",
                    case="file_name", params={"source": source})
    try:
        return Path(source).read_bytes()
    except OSError as exc:
        raise error(transport, Refused, f"{source} не читается ({type(exc).__name__})",
                    case="file_unreadable", params={"source": source, "reason": type(exc).__name__}) from None


def attached_before(attached: Sequence[tuple[str, str]]) -> str:
    return "; вложено до отказа: " + ", ".join(url for _, url in attached) if attached else ""


class Issues:
    """Issue records of one repository over a `Transport` whose base is `<server>/api/v1/repos/<repo>`.

    `identify(title)` returns the project's ID of a title or None; without it `find` takes numbers only.
    `cache` is the snapshot file, None for no file; `full` forces the first snapshot to rebuild from scratch.
    """

    def __init__(self, transport: Transport, server: str, repo: str, *, cache: Path | None = None,
                 identify: Callable[[str], str | None] | None = None, full: bool = False):
        self.transport = transport
        self.server, self.repo = server, repo
        self.cache = cache
        self.identify = identify
        self.full = full
        self.store: dict[str, Any] | None = None
        self.received = 0

    # -- reading -----------------------------------------------------------------------------------------------

    def write(self, method: str, path: str, body: Any, form: tuple[bytes, str] | None = None) -> Any:
        self.store = None
        return self.transport.request(method, path, body, form=form)

    def issue(self, number: int) -> dict[str, Any]:
        """The server's record of one issue, read now (the readback of a write)."""
        issue = self.transport.request("GET", f"/issues/{number}")
        if not isinstance(issue, dict) or issue.get("pull_request"):
            raise error(self.transport, Refused, f"#{number} — не задача", case="not_an_issue", params={"number": number})
        return issue

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Every issue (no pull requests) by number, from the cache refreshed by what changed since its watermark."""
        if self.store is not None:
            return self.store["issues"]
        data = None if self.full or self.cache is None else read_cache(self.cache, self.server, self.repo)
        query: dict[str, Any] = {"state": "all", "type": "issues"}
        if data is None:
            data = {"schema": CACHE_SCHEMA, "server": self.server, "repo": self.repo,
                    "watermark": None, "issues": {}}
        else:
            query["since"] = data["watermark"]
        self.received = 0
        for issue in self.transport.pages("/issues", query):
            if issue.get("pull_request"):
                continue
            record = cache_record(issue)
            self.received += 1
            if record["state"] == "open":
                record["deps"] = [int(item["number"])
                                  for item in self.transport.pages(f"/issues/{record['number']}/dependencies")]
            data["issues"][str(record["number"])] = record      # a changed record always replaces the cached one
            data["watermark"] = later(data["watermark"], record["updated_at"])
        server_now = self.transport.server_time
        if query.get("since") and server_now is not None and server_now < moment(query["since"]):
            self.full = True        # the server clock went back past the watermark: nothing can be trusted
            return self.snapshot()
        if server_now is not None and data["watermark"] and server_now < moment(data["watermark"]):
            data["watermark"] = server_now.isoformat()
        if self.cache is not None:
            write_cache(self.cache, data)
        self.full = False
        self.store = data
        return data["issues"]

    def invalidate(self) -> None:
        self.store = None

    def forget(self, number: int) -> None:
        issues = self.snapshot()
        issues.pop(str(number), None)
        if self.cache is not None and self.store is not None and self.store.get("watermark"):
            write_cache(self.cache, self.store)

    def records(self, state: str = "all") -> list[dict[str, Any]]:
        found = sorted(self.snapshot().values(), key=lambda record: record["number"])
        return [record for record in found if state == "all" or record["state"] == state]

    def find(self, reference: str) -> dict[str, Any]:
        """An issue by `#N`/`N` or by the project's ID; the answer is the server's fresh record."""
        number = NUMBER_RE.fullmatch(reference)
        if number:
            return self.issue(int(number.group("number")))
        found = []
        if self.identify is not None:
            for cached in [record for record in self.records() if self.identify(record["title"]) == reference]:
                try:
                    issue = self.issue(cached["number"])
                except Exception as exc:
                    if getattr(exc, "status", None) == 404:      # deleted on the server: drop it from the cache
                        self.forget(cached["number"])
                        continue
                    raise
                if self.identify(issue.get("title") or "") == reference:
                    found.append(issue)
        if len(found) > 1:
            raise error(self.transport, Refused, f"{reference}: несколько задач — "
                        + ", ".join(f"#{item['number']}" for item in found),
                        case="several_issues", params={"reference": reference, "numbers": [i["number"] for i in found]})
        if not found:
            raise error(self.transport, Refused, f"задачи {reference} нет", case="no_issue", params={"reference": reference})
        return found[0]

    def comments(self, number: int) -> list[dict[str, Any]]:
        """The whole journal in one request: the comments endpoint of a Forgejo issue is not paged."""
        found = self.transport.request("GET", f"/issues/{number}/comments")
        if not isinstance(found, list):
            raise self.transport.failure(f"GET /issues/{number}/comments: ожидался список")
        return found

    def attachments(self, number: int) -> list[dict[str, Any]]:
        own = self.transport.request("GET", f"/issues/{number}/assets")
        if not isinstance(own, list):
            raise self.transport.failure(f"GET /issues/{number}/assets: ожидался список")
        found = [(asset, None) for asset in own]
        for comment in self.comments(number):
            found += [(asset, int(comment["id"])) for asset in comment.get("assets") or []]
        return [{"uuid": asset.get("uuid"), "name": asset.get("name"), "size": asset.get("size"),
                 "url": asset.get("browser_download_url"), "comment": comment} for asset, comment in found]

    def labels(self) -> dict[str, dict[str, Any]]:
        return {label["name"]: label for label in self.transport.pages("/labels")}

    # -- writing: each call sends only what it names; the server's answer is the result -------------------------

    def create(self, title: str, body: str, label_ids: Sequence[int] = ()) -> dict[str, Any]:
        return self.write("POST", "/issues", {"title": title, "labels": list(label_ids), "body": body})

    def set_title(self, number: int, title: str) -> dict[str, Any]:
        return self.write("PATCH", f"/issues/{number}", {"title": title})

    def set_body(self, number: int, body: str) -> dict[str, Any]:
        return self.write("PATCH", f"/issues/{number}", {"body": body})

    def set_state(self, number: int, state: str) -> dict[str, Any]:
        if state not in ("open", "closed"):
            raise error(self.transport, Refused, f"состояние «{state}» неизвестно; есть: open, closed",
                        case="unknown_state", params={"state": state})
        return self.write("PATCH", f"/issues/{number}", {"state": state})

    def replace_labels(self, number: int, replaces: Callable[[Mapping[str, Any]], bool],
                       add_ids: Sequence[int] = ()) -> dict[str, Any]:
        """Replaces the issue's labels that `replaces(label)` selects by `add_ids`; every other label stays.

        The issue's labels are read now, not taken from a caller's earlier copy, so a label put on the issue
        meanwhile is not wiped."""
        current = self.issue(number).get("labels") or []
        keep = [int(label["id"]) for label in current if not replaces(label)]
        wanted = list(dict.fromkeys(keep + [int(label_id) for label_id in add_ids]))
        self.write("PUT", f"/issues/{number}/labels", {"labels": wanted})
        return self.issue(number)

    def ensure_label(self, name: str, color: str, exclusive: bool, description: str) -> str:
        """Creates the label or fixes its exclusivity, colour and description; reports what it did."""
        label = self.labels().get(name)
        if label is None:
            self.write("POST", "/labels", {"name": name, "color": color, "exclusive": exclusive,
                                           "description": description})
            return "создан"
        patch: dict[str, Any] = {}
        fixed = []
        if bool(label.get("exclusive")) != exclusive:
            patch["exclusive"] = exclusive
            fixed.append("исключающий" if exclusive else "не исключающий")
        if str(label.get("color") or "").lstrip("#").lower() != color.lstrip("#").lower():
            patch["color"] = color
            fixed.append("цвет")
        if (label.get("description") or "") != description:
            patch["description"] = description
            fixed.append("описание")
        if patch:
            self.write("PATCH", f"/labels/{label['id']}", patch)
        return ", ".join(fixed) or "есть"

    def delete_label(self, label_id: int) -> None:
        self.write("DELETE", f"/labels/{label_id}", None)

    def comment(self, number: int, text: str) -> Any:
        if not text.strip():
            raise error(self.transport, Refused, "комментарий пуст", case="empty_comment")
        return self.write("POST", f"/issues/{number}/comments", {"body": text})

    def attach(self, number: int, sources: Sequence[str], caption: str | None = None) -> Upload:
        """Uploads files to the issue, then posts one comment with their links when `caption` is given.

        Refusals before any write (empty caption, unreadable file) raise `Refused`. After the first write, a stop
        raises `UploadFailed` when nothing landed and `PartialUpload` when some files did (`attached` names them).
        A lost answer to a write has status None, an unknown outcome, and is never replayed."""
        if caption is not None and not caption.strip():
            raise error(self.transport, Refused, "подпись комментария пуста", case="empty_caption")
        files = [(Path(source).name, read_bytes(self.transport, source)) for source in sources]
        path = f"/issues/{number}/assets"
        attached: list[tuple[str, str]] = []

        def stopped(text: str, status: int | None = None, lost: bool = False, stage: str = "file") -> Exception:
            """`lost`: the answer never came, so what landed is unknown and the message says where to look."""
            shown = text + attached_before(attached) + (f"; что легло на сервер — вложения #{number}" if lost else "")
            return error(self.transport, PartialUpload if attached else UploadFailed, shown, status, attached,
                         "upload_stopped", {"number": number, "reason": text, "lost": lost, "stage": stage})

        for name, data in files:
            try:
                asset = self.write("POST", path, None, form=multipart("attachment", name, data))
            except Exception as failure:
                status = getattr(failure, "status", None)
                raise stopped(str(failure), status, lost=status is None) from None
            url = asset.get("browser_download_url") if isinstance(asset, dict) else None
            if not isinstance(url, str) or not url:
                raise stopped(f"POST {path}: в ответе нет browser_download_url", stage="answer")
            attached.append((name, url))
        if caption is None:
            return Upload(tuple(attached))
        text = caption.strip() + "\n\n" + "\n".join(attachment_link(name, url) for name, url in attached) + "\n"
        try:
            posted = self.comment(number, text)
        except Exception as failure:
            status = getattr(failure, "status", None)
            raise stopped(str(failure), status, lost=status is None, stage="comment") from None
        url = posted.get("html_url") if isinstance(posted, dict) else None
        if not isinstance(url, str) or not url:
            raise stopped(f"POST /issues/{number}/comments: комментарий записан, в ответе нет html_url", stage="answer")
        return Upload(tuple(attached), url)
