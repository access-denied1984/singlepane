"""Conditional GitHub reads: every GET carries the ETag of its last answer and a 304 is answered from the cache; the
transport counts what it asked, and the daemon stops reading under `daemon.rate_reserve` while writes go on."""
import json

import pytest

from singlepane.adapters.github.issues_transport import Stats, Transport
from singlepane.engine import api
from singlepane.engine.adapters import github
from tests.engine.test_daemon import REPOSITORY, machine  # noqa: F401  (fixture)

API = "https://api.github.com"


class Host:
    """A fake host: every URL answers its rows with an ETag; a request with the matching `If-None-Match` gets 304."""

    def __init__(self, remaining="4000"):
        self.rows, self.seen, self.remaining = {}, [], remaining

    def __call__(self, method, url, headers, body):
        self.seen.append((method, url, headers.get("If-None-Match")))
        head = {"x-ratelimit-remaining": self.remaining, "x-ratelimit-reset": "5000"}
        if url not in self.rows:
            return 404, head, b'{"message": "no"}'
        etag, rows, link = self.rows[url]
        if headers.get("If-None-Match") == etag:
            return 304, {**head, "etag": etag}, b""
        return 200, {**head, "etag": etag, **({"link": f'<{link}>; rel="next"'} if link else {})}, json.dumps(rows).encode()


def transport(host, **options):
    return Transport(lambda: "t0ken", host, **options)


def test_a_second_get_sends_the_etag_and_a_304_is_answered_from_the_cache():
    host = Host()
    host.rows[f"{API}/x"] = ('"e1"', [{"a": 1}], None)
    http = transport(host)
    assert http.get("/x") == [{"a": 1}]
    assert http.get("/x") == [{"a": 1}]
    assert [seen[2] for seen in host.seen] == [None, '"e1"']
    assert http.stats.counts() == {"200": 1, "304": 1}


def test_the_pages_of_a_list_are_cached_each_by_its_url():
    host = Host()
    host.rows[f"{API}/l?per_page=100"] = ('"p1"', [{"id": 1}], f"{API}/l?page=2")
    host.rows[f"{API}/l?page=2"] = ('"p2"', [{"id": 2}], None)
    http = transport(host)
    assert http.pages("/l") == [{"id": 1}, {"id": 2}]
    host.seen.clear()
    assert http.pages("/l") == [{"id": 1}, {"id": 2}]
    assert [seen[2] for seen in host.seen] == ['"p1"', '"p2"']


def test_the_cache_is_bounded_and_drops_the_least_recently_used():
    host = Host()
    for name in "abc":
        host.rows[f"{API}/{name}"] = (f'"{name}"', [name], None)
    http = transport(host, cache_entries=2)
    http.get("/a")
    http.get("/b")
    http.get("/a")              # a is the most recent now
    http.get("/c")              # b is dropped
    host.seen.clear()
    http.get("/a")
    http.get("/b")
    assert [seen[2] for seen in host.seen] == ['"a"', None]


def test_the_transport_counts_the_outcomes_the_hour_and_the_remaining():
    now = [1000.0]
    host = Host(remaining="321")
    host.rows[f"{API}/x"] = ('"e1"', [], None)
    http = transport(host, stats=Stats(clock=lambda: now[0]))
    http.get("/x")
    http.get("/x")
    with pytest.raises(github.GitHubError):
        http.get("/missing")
    assert http.stats.report() == {"requests_last_hour": 3, "not_modified_last_hour": 1, "remaining": 321}
    assert http.stats.counts() == {"200": 1, "304": 1, "error": 1}
    now[0] += 3601
    assert http.stats.report()["requests_last_hour"] == 0


def test_health_reports_the_github_requests(machine):
    from types import SimpleNamespace
    found = machine.daemon(stats=Stats())
    found.stats.record("200", {"x-ratelimit-remaining": "77"})
    status, _, raw = api.health(SimpleNamespace(daemon=found, loaded=found.loaded))
    body = json.loads(raw)
    assert body["github"] == {"requests_last_hour": 1, "not_modified_last_hour": 0, "remaining": 77}


# ---- the daemon: one list read per source, the reserve

from singlepane.engine import inbox, works_on  # noqa: E402
from singlepane.engine.journal import Journal  # noqa: E402
from tests.engine.test_daemon import Counting  # noqa: E402

QUIET = "[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nquiet_poll_interval = 300\nsafety_interval = 100000000\n"


def test_a_task_whose_list_entry_did_not_change_is_not_read_even_after_its_facts_changed(machine):
    machine.set(QUIET)
    machine.tracker.add(1)
    found = machine.daemon(stats=Stats())
    found.tick()
    machine.finish(1)
    found.tick()                                    # recorded and waiting for the owner
    machine.git.ahead = 1                           # the base moved: the read at 300 s sees it, so the facts are not quiet
    machine.time += 300
    found.poll()
    assert found.known["demo#1"].quiet is False
    calls = {}
    Counting(calls, "tracker", machine.tracker, ["task"])
    machine.time += 60
    found.poll()
    assert calls == {}                              # its entry in the list did not change: nothing is read for it


def test_a_poll_of_thirty_known_tasks_that_did_not_change_reads_the_queue_list_once(machine):
    machine.set(QUIET)
    for number in range(1, 31):
        machine.tracker.add(number)
    found = machine.daemon(stats=Stats())
    found.tick()
    calls = {}
    Counting(calls, "tracker", machine.tracker, ["task", "queue_candidates"])      # (the blockers and members of each are 304s on GitHub, see below)
    Counting(calls, "host", machine.host, ["open_prs", "pr_for_branch", "checks"])
    machine.time += 60
    found.poll()
    assert calls == {"tracker.queue_candidates": 1, "host.open_prs": 2}     # the queue list once; the open PRs once for each of the two PR sources


def test_a_changed_list_entry_is_read(machine):
    machine.set(QUIET)
    machine.tracker.add(1)
    found = machine.daemon(stats=Stats())
    found.tick()
    machine.finish(1)
    found.tick()
    machine.time += 60
    found.poll()
    from dataclasses import replace
    machine.tracker.tasks[1] = replace(machine.tracker.tasks[1], updated="2026-12-06T10:00:00Z")
    calls = {}
    Counting(calls, "tracker", machine.tracker, ["task"])
    machine.time += 60
    found.poll()
    assert calls.get("tracker.task", 0) >= 1


def test_under_the_reserve_the_poll_reads_nothing_shows_one_notice_and_steps_still_run(machine):
    machine.set(QUIET)
    machine.tracker.add(1)
    stats = Stats(clock=lambda: machine.time)
    found = machine.daemon(stats=stats)
    found.tick()
    machine.finish(1)
    found.tick()                                    # recorded and waiting for the owner
    stepped = len(machine.calls)
    stats.record("200", {"x-ratelimit-remaining": "499", "x-ratelimit-reset": str(int(machine.time) + 1800)})
    machine.tracker.add(2)
    calls = {}
    Counting(calls, "tracker", machine.tracker, ["task", "queue_candidates"])
    machine.time += 60
    found.wake_all("test")
    found.tick()                                    # a poll is due, and a step is woken
    machine.time += 60
    found.tick()
    assert calls == {}                              # nothing was read
    assert len(machine.calls) > stepped             # the woken step still ran
    assert "demo#2" not in found.known
    notices = [item for item in inbox.listing(machine.state, found.engine) if item.id == "0"]
    assert len(notices) == 1 and "rate limit" in notices[0].step
    until = notices[0].step
    machine.time += 60
    found.tick()
    assert len([item for item in inbox.listing(machine.state, found.engine) if item.id == "0"]) == 1   # still the one
    machine.time += 1800                            # GitHub's reset time passed
    found.tick()
    assert "demo#2" in found.known
    assert [item for item in inbox.listing(machine.state, found.engine) if item.id == "0"] == []
    assert until


# ---- the whole way: the daemon over the GitHub adapter and a host that answers 304

import hashlib  # noqa: E402
import re  # noqa: E402


class Repo(Host):
    """acme/demo on a fake host: `n` open issues labelled `status/queue`, no PRs, no blockers, no sub-issues; every answer has an ETag."""

    def __init__(self, n):
        super().__init__()
        self.issues = [{"number": i, "title": f"task {i}", "state": "open", "labels": [{"name": "status/queue"}], "body": "",
                        "html_url": f"https://github.com/acme/demo/issues/{i}", "updated_at": "2026-12-06T09:00:00Z"} for i in range(1, n + 1)]
        self.outcomes = []

    def answer(self, url):
        path = url.split(API, 1)[1].split("?")[0]
        if path == "/user":
            return {"login": "me"}
        if path == "/repos/acme/demo/issues":
            return self.issues
        if path == "/repos/acme/demo/pulls" or path.endswith(("/sub_issues", "/blocked_by", "/comments")):
            return []
        if (found := re.fullmatch(r"/repos/acme/demo/issues/(\d+)", path)):
            return self.issues[int(found.group(1)) - 1]
        if path == "/repos/acme/demo":
            return {"default_branch": "main"}
        return None

    def __call__(self, method, url, headers, body):
        data = self.answer(url)
        if data is None:
            self.outcomes.append("404")
            return 404, {}, b'{"message": "no"}'
        raw = json.dumps(data).encode()
        etag = '"' + hashlib.md5(raw).hexdigest() + '"'
        self.seen.append((method, url, headers.get("If-None-Match")))
        if headers.get("If-None-Match") == etag:
            self.outcomes.append("304")
            return 304, {"etag": etag}, b""
        self.outcomes.append("200")
        return 200, {"etag": etag}, raw


def test_a_second_identical_poll_over_github_makes_only_304s_and_a_poll_of_thirty_tasks_reads_each_list_once(machine, monkeypatch):
    repo = Repo(30)
    monkeypatch.setattr(github, "fetch_of", lambda: repo)
    monkeypatch.setattr(github, "token_of", lambda path: "t0ken")
    machine.set(QUIET + '[repositories.demo.statuses]\nqueue = "queue"\n')
    machine.connect = lambda loaded, repository: __import__("singlepane.engine.run", fromlist=["x"]).Engine(
        loaded, repository, *github.connect(loaded, repository), machine.git, machine.agent, state=machine.state)
    found = machine.daemon(stats=Stats())
    found.poll()
    assert len(found.known) == 30, "the first poll found the 30 tasks"
    found.poll()                                    # settle: whatever the first read left to read again
    repo.outcomes.clear()
    machine.time += 60
    found.poll()
    assert repo.outcomes and set(repo.outcomes) == {"304"}, repo.outcomes


def test_a_changed_entry_takes_its_task_and_open_pr_from_the_lists_of_the_poll(machine, monkeypatch):
    repo = Repo(3)
    monkeypatch.setattr(github, "fetch_of", lambda: repo)
    monkeypatch.setattr(github, "token_of", lambda path: "t0ken")
    machine.set(QUIET + '[repositories.demo.statuses]\nqueue = "queue"\n')
    machine.connect = lambda loaded, repository: __import__("singlepane.engine.run", fromlist=["x"]).Engine(
        loaded, repository, *github.connect(loaded, repository), machine.git, machine.agent, state=machine.state)
    found = machine.daemon(stats=Stats())
    found.poll()
    found.poll()
    repo.issues[0] = {**repo.issues[0], "title": "renamed", "updated_at": "2026-12-06T10:00:00Z"}
    repo.seen.clear()
    machine.time += 60
    found.poll()
    assert found.known["demo#1"].facts.task.title == "renamed"      # the change was read
    assert not [url for _, url, _ in repo.seen if url.endswith("/issues/1")]       # ... from the queue list, not by its own request


def test_the_open_pr_of_a_branch_is_taken_from_the_list_read_in_the_poll():
    seen = []
    row = {"number": 7, "state": "open", "head": {"sha": "abc", "ref": "b1", "repo": {"full_name": "acme/demo"}}, "base": {"ref": "main"}}

    class Http:
        def pages(self, path, query=None):
            seen.append((path, query))
            return [row]

    host = github.GitHubCodeHost("acme/demo", Http(), "squash")
    host.open_prs()
    with host.from_lists():
        assert host.pr_for_branch("b1").head == "abc"
        assert len(seen) == 1                       # no request of its own
        host.pr_for_branch("other")                 # not in the list: it may be merged or closed, so it is asked
    assert len(seen) == 2
    host.pr_for_branch("b1")                        # outside the poll: always asked
    assert len(seen) == 3
