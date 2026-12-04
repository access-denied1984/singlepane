"""Forgejo issue records against a stateful loopback server that answers like Forgejo."""
import json
import os
import re
import threading
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.adapters.forgejo import forgejo_issues
from singlepane.ports import tracker
from singlepane.adapters.forgejo.forgejo_issues import Issues, PartialUpload, Refused, UploadFailed
from singlepane.adapters.forgejo.forgejo_transport import ForgejoError, Transport

TOKEN = "issues-test-token"
BASE = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
PREFIX = "/api/v1/repos/o/r"


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def date_time_string(self, timestamp=None):
        return format_datetime(self.server.clock, usegmt=True)      # type: ignore[attr-defined]

    def dispatch(self):
        server = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        url = urlsplit(self.path)
        rest = url.path.removeprefix(PREFIX)
        server.log.append((self.command, rest + (f"?{url.query}" if url.query else ""), body))
        fault = server.faults.get((self.command, rest))
        if isinstance(fault, int):                  # drop the Nth request of this route, answer the others
            server.faults[(self.command, rest)] = fault - 1
            fault = "drop" if fault == 1 else None
        if fault == "drop":
            server.faults.pop((self.command, rest), None)
            self.close_connection = True
            return
        refusal = server.refusals.pop((self.command, rest), None)
        status, payload = ((refusal[0], {"message": refusal[1]}) if refusal
                           else server.handle(self.command, rest, parse_qs(url.query), body))
        data = b"" if status == 204 else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = dispatch


class FakeForgejo(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.log, self.faults, self.refusals = [], {}, {}
        self.comment_without_url = False
        self.clock = BASE
        self.issues, self.labels, self.deps, self.comments, self.assets = {}, {}, {}, {}, {}
        self.next_number = 1
        self.next_id = 1

    def tick(self, seconds=1):
        self.clock += timedelta(seconds=seconds)
        return stamp(self.clock)

    def add_issue(self, title, state="open", labels=(), pull=False, body=""):
        number = self.next_number
        self.next_number += 1
        issue = {"number": number, "title": title, "body": body, "state": state,
                 "labels": [self.labels[name] for name in labels], "updated_at": self.tick()}
        if pull:
            issue["pull_request"] = {"merged": False}
        self.issues[number] = issue
        return issue

    def add_label(self, name):
        label = {"id": self.next_id, "name": name, "color": "ffffff", "exclusive": False, "description": ""}
        self.next_id += 1
        self.labels[name] = label
        return label

    def touch(self, issue, **fields):
        issue.update(fields, updated_at=self.tick())

    def handle(self, method, rest, query, raw):
        body = json.loads(raw) if raw and not raw.startswith(b"--") else None
        if (found := re.fullmatch(r"/issues/(\d+)(/.*)?", rest)):
            number, tail = int(found.group(1)), found.group(2) or ""
            issue = self.issues.get(number)
            if issue is None:
                return 404, {"message": "not found"}
            if not tail and method == "GET":
                return 200, issue
            if not tail and method == "PATCH":
                # `assignees` is a list of logins in the edit option and a list of user records in the issue (Forgejo API)
                fields = dict(body, **({"assignees": [{"login": login} for login in body["assignees"]]}
                                       if "assignees" in body else {}))
                self.touch(issue, **fields)
                return 201, issue
            if tail == "/dependencies":
                first = [self.issues[n] for n in self.deps.get(number, [])]
                return 200, first if query["page"][0] == "1" else []
            if tail == "/labels" and method == "PUT":
                by_id = {label["id"]: label for label in self.labels.values()}
                self.touch(issue, labels=[by_id[i] for i in body["labels"]])
                return 200, issue["labels"]
            if tail == "/comments" and method == "GET":
                return 200, self.comments.get(number, [])       # GET /issues/N/comments on Forgejo ignores page and limit
            if tail == "/comments" and method == "POST":
                comment = {"id": len(self.comments.get(number, [])) + 1, "body": body["body"],
                           "html_url": f"http://x/o/r/issues/{number}#c", "assets": []}
                self.comments.setdefault(number, []).append(comment)
                if self.comment_without_url:
                    comment.pop("html_url")
                return 201, comment
            if tail == "/assets" and method == "GET":
                return 200, self.assets.get(number, [])
            if tail == "/assets" and method == "POST":
                name = re.search(rb'filename="([^"]*)"', raw).group(1).decode()
                asset = {"uuid": f"u-{name}", "name": name, "size": len(raw),
                         "browser_download_url": f"http://x/attachments/u-{name}"}
                self.assets.setdefault(number, []).append(asset)
                return 201, asset
        if rest == "/issues" and method == "GET":
            found = list(self.issues.values())
            if "state" in query and query["state"][0] != "all":
                found = [i for i in found if i["state"] == query["state"][0]]
            if "since" in query:
                found = [i for i in found if i["updated_at"] >= query["since"][0]]
            page, limit = int(query["page"][0]), int(query["limit"][0])
            return 200, found[(page - 1) * limit:page * limit]
        if rest == "/issues" and method == "POST":
            issue = self.add_issue(body["title"], body=body["body"])
            by_id = {label["id"]: label for label in self.labels.values()}
            issue["labels"] = [by_id[i] for i in body.get("labels", [])]
            issue["assignees"] = [{"login": login} for login in body.get("assignees", [])]
            return 201, issue
        if rest == "/labels" and method == "GET":
            return 200, list(self.labels.values()) if query["page"][0] == "1" else []
        if rest == "/labels" and method == "POST":
            label = self.add_label(body["name"])
            label.update(body)
            return 201, label
        if (found := re.fullmatch(r"/labels/(\d+)", rest)) and method == "DELETE":
            self.labels = {n: l for n, l in self.labels.items() if l["id"] != int(found.group(1))}
            return 204, None
        if (found := re.fullmatch(r"/labels/(\d+)", rest)) and method == "PATCH":
            label = next(l for l in self.labels.values() if l["id"] == int(found.group(1)))
            label.update(body)
            return 200, label
        return 404, {"message": f"no route {method} {rest}"}


class IssuesCase(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)
        env = patch.dict(os.environ, {"HOME": work.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.server = FakeForgejo()
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.api = f"http://127.0.0.1:{self.server.server_port}{PREFIX}"
        self.cache = self.dir / "cache.json"

    def issues(self, **kwargs):
        transport = forgejo_client.Forgejo(self.api, TOKEN)
        self.addCleanup(transport.disconnect)
        kwargs.setdefault("cache", self.cache)
        kwargs.setdefault("identify", lambda title: title.partition(" — ")[0] or None)
        return Issues(transport, "http://127.0.0.1", "o/r", **kwargs)

    def requests(self, method, prefix):
        return [r for r in self.server.log if r[0] == method and r[1].startswith(prefix)]


class Snapshot(IssuesCase):
    def test_update_with_the_same_updated_at_is_not_lost(self):
        issue = self.server.add_issue("A-1 — one")
        self.assertEqual(self.issues().snapshot()["1"]["title"], "A-1 — one")
        issue.update(title="A-1 — renamed")           # edited within the same second: updated_at is unchanged
        self.assertEqual(self.issues().snapshot()["1"]["title"], "A-1 — renamed")

    def test_second_read_sees_a_changed_blocker_and_keeps_labels_without_pull_requests(self):
        label = self.server.add_label("status/ready")
        self.server.add_issue("A-1 — blocker", labels=["status/ready"])
        self.server.add_issue("A-2 — blocked")
        self.server.add_issue("pr", pull=True)
        self.server.deps[2] = [1]
        first = self.issues().snapshot()
        self.assertEqual(sorted(first), ["1", "2"])
        self.assertEqual(first["2"]["deps"], [1])
        self.assertEqual(first["1"]["labels"], [{"id": label["id"], "name": "status/ready"}])
        self.server.deps[2] = []
        self.server.touch(self.server.issues[2])
        self.server.touch(self.server.issues[1], state="closed")
        second = self.issues().snapshot()
        self.assertEqual(second["2"]["deps"], [])
        self.assertEqual(second["1"]["state"], "closed")
        self.assertEqual(second["1"]["labels"], first["1"]["labels"])
        self.assertEqual(second["1"]["number"], 1)
        self.assertNotIn("3", second)

    def test_blocker_changed_alone_shows_its_new_state_and_the_dependent_keeps_its_edge(self):
        self.server.add_issue("A-1 — blocker")
        self.server.add_issue("A-2 — blocked")
        self.server.add_issue("A-3 — unrelated, updated last: the watermark moves past the dependent")
        self.server.deps[2] = [1]
        first = self.issues().snapshot()
        self.assertEqual((first["1"]["state"], first["2"]["deps"]), ("open", [1]))
        dependent_stamp = self.server.issues[2]["updated_at"]
        self.server.touch(self.server.issues[1], state="closed")       # only the blocker is updated
        self.assertEqual(self.server.issues[2]["updated_at"], dependent_stamp)
        self.server.log.clear()
        store = self.issues()
        second = store.snapshot()
        self.assertEqual(store.received, 2)                             # the blocker and the watermark's own issue
        self.assertEqual(self.requests("GET", "/issues/2"), [])         # the dependent was not read again
        self.assertEqual(second["1"]["state"], "closed")
        self.assertEqual(second["2"]["deps"], [1])                      # the cached edge, the blocker's new state
        self.assertEqual([n for n in second["2"]["deps"] if second[str(n)]["state"] != "closed"], [])

    def test_delta_read_sends_the_watermark_and_asks_only_for_what_changed(self):
        self.server.add_issue("A-1 — one")
        self.issues().snapshot()
        self.server.log.clear()
        store = self.issues()
        store.snapshot()
        self.assertIn("since=", self.requests("GET", "/issues?")[0][1])
        self.assertEqual(store.received, 1)             # the watermark's own issue comes back, inclusive

    def test_deleted_issue_found_by_id_is_dropped_from_the_cache(self):
        self.server.add_issue("A-1 — gone")
        self.issues().snapshot()
        del self.server.issues[1]
        store = self.issues()
        with self.assertRaisesRegex(Refused, "A-1 нет"):
            store.find("A-1")
        self.assertNotIn("1", json.loads(self.cache.read_text())["issues"])

    def test_find_by_number_uses_the_server_not_the_cache_and_refuses_a_pull_request(self):
        self.server.add_issue("A-1 — one")
        self.server.add_issue("pr", pull=True)
        store = self.issues()
        self.assertEqual(store.find("#1")["title"], "A-1 — one")
        with self.assertRaisesRegex(Refused, "#2 — не задача"):
            store.find("2")
        with self.assertRaises(tracker.TrackerError) as caught:
            store.find("9")
        self.assertEqual(caught.exception.status, 404)

    def test_find_by_id_refuses_two_issues_with_one_id(self):
        self.server.add_issue("A-1 — one")
        self.server.add_issue("A-1 — twin")
        with self.assertRaisesRegex(Refused, r"A-1: несколько задач — #1, #2"):
            self.issues().find("A-1")

    def test_find_without_identify_takes_numbers_only(self):
        self.server.add_issue("A-1 — one")
        with self.assertRaisesRegex(Refused, "A-1 нет"):
            self.issues(identify=None).find("A-1")

    def test_server_clock_rolled_back_rebuilds_instead_of_trusting_the_watermark(self):
        self.server.add_issue("A-1 — one")
        self.issues().snapshot()
        self.server.clock = BASE - timedelta(days=1)        # `Date` is now older than the watermark
        self.server.log.clear()
        store = self.issues()
        self.assertEqual(sorted(store.snapshot()), ["1"])
        listings = [r[1] for r in self.requests("GET", "/issues?") if "page=1" in r[1]]
        self.assertIn("since=", listings[0])
        self.assertNotIn("since=", listings[1])
        self.assertTrue(store.snapshot()["1"]["updated_at"])
        self.assertLessEqual(forgejo_issues.moment(json.loads(self.cache.read_text())["watermark"]),
                             self.server.clock)

    def test_empty_repository_rebuilds_to_nothing_every_time(self):
        self.assertEqual(self.issues().snapshot(), {})
        self.server.log.clear()
        self.assertEqual(self.issues().snapshot(), {})
        self.assertNotIn("since=", self.requests("GET", "/issues?")[0][1])

    def test_a_write_drops_the_memoised_snapshot(self):
        self.server.add_issue("A-1 — one")
        store = self.issues()
        self.assertEqual(sorted(store.snapshot()), ["1"])
        store.create("A-2 — two", "")
        self.assertEqual(sorted(store.snapshot()), ["1", "2"])

    def test_cache_of_another_repository_is_not_used(self):
        self.server.add_issue("A-1 — one")
        self.issues().snapshot()
        other = Issues(forgejo_client.Forgejo(self.api, TOKEN), "http://127.0.0.1", "o/other", cache=self.cache)
        self.addCleanup(other.transport.disconnect)
        self.server.log.clear()
        other.snapshot()
        self.assertNotIn("since=", self.requests("GET", "/issues?")[0][1])

    def test_records_filter_by_state_in_number_order(self):
        self.server.add_issue("A-1 — a")
        self.server.add_issue("A-2 — b", state="closed")
        store = self.issues()
        self.assertEqual([r["number"] for r in store.records()], [1, 2])
        self.assertEqual([r["number"] for r in store.records("open")], [1])


class Writes(IssuesCase):
    def test_create_title_body_state_and_readback(self):
        store = self.issues()
        label = self.server.add_label("area/x")
        made = store.create("A-1 — one", "text", [label["id"]])
        self.assertEqual(made["number"], 1)
        store.set_title(1, "A-1 — new")
        store.set_body(1, "body")
        store.set_state(1, "closed")
        seen = store.issue(1)
        self.assertEqual((seen["title"], seen["body"], seen["state"]), ("A-1 — new", "body", "closed"))
        self.assertEqual([l["name"] for l in seen["labels"]], ["area/x"])
        with self.assertRaises(Refused):
            store.set_state(1, "merged")

    def test_replace_labels_keeps_labels_put_by_someone_else(self):
        ours, other, theirs = (self.server.add_label(n) for n in ("status/a", "status/b", "team/y"))
        self.server.add_issue("A-1 — one", labels=["status/a"])
        store = self.issues()
        self.server.touch(self.server.issues[1], labels=[ours, theirs])      # added after the caller last looked
        result = store.replace_labels(1, lambda label: label["name"].startswith("status/"), [other["id"]])
        self.assertEqual(sorted(l["name"] for l in result["labels"]), ["status/b", "team/y"])

    def test_empty_comment_is_refused_without_a_request(self):
        self.server.add_issue("A-1 — one")
        with self.assertRaisesRegex(Refused, "комментарий пуст"):
            self.issues().comment(1, "  ")
        self.assertEqual(self.server.log, [])

    def test_ensure_label_creates_then_reports_what_it_fixed(self):
        store = self.issues()
        self.assertEqual(store.ensure_label("status/a", "ff0000", True, "d"), "создан")
        self.assertEqual(store.ensure_label("status/a", "ff0000", True, "d"), "есть")
        self.server.labels["status/a"]["color"] = "00ff00"
        self.assertEqual(store.ensure_label("status/a", "ff0000", True, "d"), "цвет")

    def test_comment_and_attachments_listing_includes_comment_assets(self):
        self.server.add_issue("A-1 — one")
        store = self.issues()
        file = self.dir / "shot.png"
        file.write_bytes(b"png")
        upload = store.attach(1, [str(file)], "caption")
        self.assertEqual(upload.attached, (("shot.png", "http://x/attachments/u-shot.png"),))
        self.assertEqual(upload.comment_url, "http://x/o/r/issues/1#c")
        self.assertEqual(store.comments(1)[0]["body"],
                         "caption\n\n![shot.png](http://x/attachments/u-shot.png)\n")
        self.server.comments[1][0]["assets"] = [{"uuid": "c", "name": "c.txt", "size": 1,
                                                 "browser_download_url": "http://x/c"}]
        found = store.attachments(1)
        self.assertEqual([(a["name"], a["comment"]) for a in found], [("shot.png", None), ("c.txt", 1)])

    def test_dropped_upload_reports_what_landed_and_is_not_replayed(self):
        self.server.add_issue("A-1 — one")
        first, second = self.dir / "a.txt", self.dir / "b.txt"
        first.write_bytes(b"a")
        second.write_bytes(b"b")
        store = self.issues()
        self.server.faults[("POST", "/issues/1/assets")] = 2        # the connection drops on the second file
        with self.assertRaises(PartialUpload) as caught:
            store.attach(1, [str(first), str(second)], None)
        self.assertEqual(caught.exception.attached, (("a.txt", "http://x/attachments/u-a.txt"),))
        self.assertIsNone(caught.exception.status)
        text = str(caught.exception)
        self.assertIn("исход записи неизвестен", text)
        self.assertIn("вложено до отказа: http://x/attachments/u-a.txt", text)
        self.assertIn("что легло на сервер", text)
        self.assertEqual(len(self.requests("POST", "/issues/1/assets")), 2)      # no replay of the lost one

    def test_comment_failure_after_upload_names_the_attachment(self):
        self.server.add_issue("A-1 — one")
        file = self.dir / "a.txt"
        file.write_bytes(b"a")
        self.server.faults[("POST", "/issues/1/comments")] = "drop"
        with self.assertRaises(PartialUpload) as caught:
            self.issues().attach(1, [str(file)], "caption")
        self.assertEqual(caught.exception.attached, (("a.txt", "http://x/attachments/u-a.txt"),))
        self.assertIn("исход записи неизвестен", str(caught.exception))
        self.assertIn("вложено до отказа", str(caught.exception))
        self.assertEqual(len(self.requests("POST", "/issues/1/comments")), 1)

    def test_attach_refuses_an_empty_caption_and_a_missing_file_before_any_request(self):
        self.server.add_issue("A-1 — one")
        store = self.issues()
        with self.assertRaisesRegex(Refused, "подпись комментария пуста"):
            store.attach(1, [], " ")
        with self.assertRaisesRegex(Refused, "не читается"):
            store.attach(1, [str(self.dir / "missing")], None)
        self.assertEqual(self.server.log, [])

    def test_token_is_masked_in_an_upload_failure_message(self):
        self.server.add_issue("A-1 — one")
        file = self.dir / "a.txt"
        file.write_bytes(b"a")
        store = self.issues()
        original = Transport.exchange

        def leak(transport, method, path, *args, **kwargs):
            raise transport.failure(f"{method} {path}: HTTP 500: {TOKEN}", 500)

        with patch.object(Transport, "exchange", leak), self.assertRaises(UploadFailed) as caught:
            store.attach(1, [str(file)], None)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual(caught.exception.status, 500)
        self.assertIs(Transport.exchange, original)


class Cache(IssuesCase):
    def test_corrupt_or_foreign_cache_falls_back_to_a_full_rebuild(self):
        self.server.add_issue("A-1 — one")
        self.issues().snapshot()
        good = json.loads(self.cache.read_text())
        for name, text in (("not json", "{"), ("foreign schema", json.dumps({**good, "schema": "other/v9"})),
                           ("bad record", json.dumps({**good, "issues": {"1": {"number": "1"}}})),
                           ("bad watermark", json.dumps({**good, "watermark": "yesterday"}))):
            with self.subTest(name):
                self.cache.write_text(text)
                self.server.log.clear()
                self.assertEqual(self.issues().snapshot()["1"]["title"], "A-1 — one")
                self.assertNotIn("since=", self.requests("GET", "/issues?")[0][1])
                self.assertEqual(json.loads(self.cache.read_text())["schema"], good["schema"])

    def test_first_read_with_a_clock_behind_the_issues_clamps_the_watermark_to_the_server_time(self):
        self.server.add_issue("A-1 — one")
        self.server.clock = BASE - timedelta(days=1)
        self.issues().snapshot()
        self.assertEqual(forgejo_issues.moment(json.loads(self.cache.read_text())["watermark"]), self.server.clock)


class Errors(IssuesCase):
    def bare(self):
        transport = Transport(self.api, TOKEN)
        self.addCleanup(transport.disconnect)
        return Issues(transport, "http://127.0.0.1", "o/r", cache=self.cache)

    def upload(self, *names):
        paths = []
        for name in names:
            path = self.dir / name
            path.write_bytes(name.encode())
            paths.append(str(path))
        return paths

    def test_over_the_harness_transport_every_error_is_a_tracker_error(self):
        self.server.add_issue("A-1 — one")
        store = self.issues()
        first, = self.upload("a.txt")
        self.server.refusals[("POST", "/issues/1/assets")] = (422, "refused")
        cases = [("refused", Refused, lambda: store.comment(1, " ")),
                 ("zero landed", UploadFailed, lambda: store.attach(1, [first], None)),
                 ("transport", None, lambda: store.issue(7))]
        for name, kind, call in cases:
            with self.subTest(name), self.assertRaises(tracker.TrackerError) as caught:
                call()
            if kind is not None:
                self.assertIsInstance(caught.exception, kind)

    def test_over_a_bare_transport_every_error_is_a_forgejo_error(self):
        self.server.add_issue("A-1 — one")
        store = self.bare()
        first, = self.upload("a.txt")
        self.server.refusals[("POST", "/issues/1/assets")] = (422, "refused")
        for call in (lambda: store.comment(1, " "), lambda: store.attach(1, [first], None)):
            with self.assertRaises(ForgejoError) as caught:
                call()
            self.assertNotIsInstance(caught.exception, tracker.TrackerError)

    def test_refusal_zero_landed_and_partial_landed_are_three_different_types(self):
        self.server.add_issue("A-1 — one")
        store = self.issues()
        first, second = self.upload("a.txt", "b.txt")
        with self.assertRaises(Refused) as refused:
            store.attach(1, [str(self.dir / "missing")], None)
        self.assertEqual(self.server.log, [])
        self.assertNotIsInstance(refused.exception, UploadFailed)

        self.server.refusals[("POST", "/issues/1/assets")] = (422, "too big")
        with self.assertRaises(UploadFailed) as zero:
            store.attach(1, [first, second], None)
        self.assertNotIsInstance(zero.exception, (Refused, PartialUpload))
        self.assertEqual((zero.exception.attached, zero.exception.status), ((), 422))
        self.assertNotIn("вложено до отказа", str(zero.exception))
        self.assertNotIn("что легло на сервер", str(zero.exception))       # a refusal: nothing is unknown

        self.server.faults[("POST", "/issues/1/assets")] = 2
        with self.assertRaises(PartialUpload) as partial:
            store.attach(1, [first, second], None)
        self.assertIsInstance(partial.exception, UploadFailed)
        self.assertNotIsInstance(partial.exception, Refused)
        self.assertEqual(len(partial.exception.attached), 1)
        self.assertIsNone(partial.exception.status)

    def test_a_dropped_first_upload_is_an_unknown_outcome_with_nothing_landed(self):
        self.server.add_issue("A-1 — one")
        first, = self.upload("a.txt")
        self.server.faults[("POST", "/issues/1/assets")] = "drop"
        with self.assertRaises(UploadFailed) as caught:
            self.issues().attach(1, [first], None)
        self.assertNotIsInstance(caught.exception, PartialUpload)
        self.assertIsNone(caught.exception.status)
        self.assertIn("что легло на сервер", str(caught.exception))
        self.assertEqual(len(self.requests("POST", "/issues/1/assets")), 1)

    def test_comment_without_html_url_is_a_partial_upload_that_names_the_files(self):
        self.server.add_issue("A-1 — one")
        first, = self.upload("a.txt")
        self.server.comment_without_url = True
        with self.assertRaisesRegex(PartialUpload, "в ответе нет html_url") as caught:
            self.issues().attach(1, [first], "caption")
        self.assertEqual(caught.exception.attached, (("a.txt", "http://x/attachments/u-a.txt"),))
        self.assertIsNone(getattr(caught.exception, "status"))

    def test_a_refused_caption_only_comment_is_an_upload_that_landed_nothing(self):
        self.server.add_issue("A-1 — one")
        self.server.refusals[("POST", "/issues/1/comments")] = (403, "no")
        with self.assertRaises(UploadFailed) as caught:
            self.issues().attach(1, [], "caption")
        self.assertEqual((caught.exception.attached, caught.exception.status), ((), 403))

    def test_errors_survive_pickling_with_type_status_and_attached(self):
        import pickle
        self.server.add_issue("A-1 — one")
        first, second = self.upload("a.txt", "b.txt")
        self.server.faults[("POST", "/issues/1/assets")] = 2
        for store, family in ((self.issues(), tracker.TrackerError), (self.bare(), ForgejoError)):
            self.server.faults[("POST", "/issues/1/assets")] = 2
            with self.assertRaises(PartialUpload) as caught:
                store.attach(1, [first, second], None)
            copy = pickle.loads(pickle.dumps(caught.exception))
            self.assertIs(type(copy), type(caught.exception))
            self.assertIsInstance(copy, family)
            self.assertEqual((str(copy), copy.status, copy.attached),
                             (str(caught.exception), None, caught.exception.attached))
        with self.assertRaises(Refused) as refused:
            self.issues().comment(1, " ")
        self.assertIs(type(pickle.loads(pickle.dumps(refused.exception))), type(refused.exception))

    def test_delete_label_sends_the_delete_and_drops_the_snapshot(self):
        label = self.server.add_label("old")
        store = self.issues()
        store.snapshot()
        store.delete_label(label["id"])
        self.assertEqual([r[:2] for r in self.requests("DELETE", "/labels/")], [("DELETE", f"/labels/{label['id']}")])
        self.assertIsNone(store.store)
        self.assertEqual(store.labels(), {})


if __name__ == "__main__":
    unittest.main()
