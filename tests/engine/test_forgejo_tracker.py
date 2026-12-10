"""The engine's Forgejo tracker. Reads replay `fixtures/forgejo/recorded.json`: answers of the real Forgejo API for
anon/harness-sandbox (an epic #1 with children #4 and #5 and a closed #7, a real blocker #3 of #4, a plain task #2, an orphan
child #6 whose body names the epic but whose edge is missing). The notification list is built (the sandbox token has no
notification scope: its 403 is recorded too) and so is the comment of another account; both are marked `built` in the file.
Writes and the lost responses of `split` run against `Server`, a small stateful Forgejo seeded from the recorded issues.
"""
from vataga import shipped
import json
import re
import urllib.parse
from pathlib import Path

import pytest

from vataga.engine import ports, settings
from vataga.engine.adapters import forgejo
from vataga.ports.tracker import TrackerError

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "recorded.json").read_text())
N = RECORDED["numbers"]
API = "https://forgejo.example/api/v1"
REPO = RECORDED["repository"]
STATUSES = {"queue": "ready", "taken": "taken", "done": "done"}


def rows():
    """The recorded issue rows by number (the scan of all issues has every one)."""
    scan = [c for c in RECORDED["calls"] if c["url"].endswith("state=all&type=issues&limit=50")][0]
    return {row["number"]: row for row in scan["body"]}


class Replay:
    """`fetch(method, url, headers, body)` over the recorded answers; `extra` overrides or adds `(method, url) -> (status, body, headers)`."""

    def __init__(self, extra=None):
        self.answers = {}
        for call in RECORDED["calls"]:
            self.answers[(call["method"], call["url"])] = (call["status"], call["body"], call["headers"])
        self.answers.update(extra or {})
        self.seen, self.writes = [], []

    def __call__(self, method, url, headers, body):
        self.seen.append((method, url))
        if method != "GET":
            self.writes.append((method, url, json.loads(body) if body else None))
        if (method, url) not in self.answers:
            return 404, {}, json.dumps({"message": f"not recorded: {method} {url}"}).encode()
        status, payload, reply = self.answers[(method, url)]
        return status, dict(reply), json.dumps(payload).encode()


def make(extra=None, size=50, parent_line="Part of #{number}"):
    replay = Replay(extra)
    http = forgejo.Transport(lambda: "t0ken", replay, API, size)
    return forgejo.ForgejoTracker(REPO, http, STATUSES, "status/", parent_line), replay


def repo_url(path):
    return f"{API}/repos/{REPO}{path}"


# ---- reads of the recorded answers

def test_task_reads_the_issue_and_its_status_label():
    tracker, _ = make()
    task = tracker.task(N["c1"])
    assert (task.number, task.title, task.state, task.status) == (4, "Child one", "open", "ready")
    assert task.body.startswith("Part of #1") and task.url.endswith("/anon/harness-sandbox/issues/4")


def test_a_missing_issue_is_a_tracker_error():
    tracker, _ = make()
    with pytest.raises(forgejo.TrackerError):
        tracker.task(9999)


def test_queue_across_two_pages_has_the_epic_and_the_task_entries():
    tracker, replay = make(size=1)
    queue = tracker.queue()
    assert [(e.kind, (e.epic or e.task).__class__.__name__) for e in queue] == [("task", "Task"), ("epic", "Epic")]
    assert queue[1].epic.id == "1" and queue[1].epic.title == "Epic: sandbox plan" and queue[0].task.number == 4
    pages = [url for _, url in replay.seen if "labels=status" in url]
    assert len(pages) == 2 and "page=2" in pages[1]       # the second page was asked for by the server's own link


def test_a_failed_second_page_of_the_queue_is_an_incomplete_read():
    second = repo_url("/issues?labels=status%2Fready&limit=1&page=2&state=open&type=issues")
    tracker, _ = make({("GET", second): (500, {"message": "boom"}, {})}, size=1)
    with pytest.raises(ports.IncompleteRead):
        tracker.queue()


def test_a_list_shorter_than_the_total_count_is_an_incomplete_read():
    url = repo_url("/issues?state=open&labels=status%2Fready&type=issues&limit=50")
    rows_ = [c for c in RECORDED["calls"] if c["url"] == url][0]["body"][:1]
    tracker, _ = make({("GET", url): (200, rows_, {"x-total-count": "2"})})
    with pytest.raises(ports.IncompleteRead):
        tracker.queue()


def test_blockers_of_an_epic_leave_out_its_children():
    tracker, _ = make()
    assert tracker.blockers(N["epic"]) == []        # the edges of #1 are its children #4, #5 and #7


def test_blockers_of_an_epic_keep_a_real_blocker():
    url = repo_url("/issues/1/dependencies?limit=50")
    deps = [c for c in RECORDED["calls"] if c["url"] == url][0]["body"]
    tracker, _ = make({("GET", url): (200, deps + [rows()[N["blocker"]]], {})})
    assert tracker.blockers(N["epic"]) == [N["blocker"]]


def test_blockers_of_a_child_are_its_open_dependencies():
    tracker, _ = make()
    assert tracker.blockers(N["c1"]) == [N["blocker"]]


def test_a_closed_blocker_does_not_block():
    url = repo_url("/issues/4/dependencies?limit=50")
    closed = dict(rows()[N["blocker"]], state="closed")
    tracker, _ = make({("GET", url): (200, [closed], {})})
    assert tracker.blockers(N["c1"]) == []


def test_epic_of_follows_the_body_line_when_the_edge_is_missing():
    tracker, _ = make()
    assert tracker.epic_of(N["orphan"]) == "1"
    assert tracker.epic_of(N["c1"]) == "1"
    assert tracker.epic_of(N["plain"]) is None


def test_the_parent_line_is_a_whole_body_line():
    tracker, _ = make()
    assert forgejo.parent_of("intro\nPart of #12\nrest", "Part of #{number}") == 12
    assert forgejo.parent_of("This is Part of #12 only", "Part of #{number}") is None
    assert forgejo.parent_of("Part of #12 and more", "Part of #{number}") is None
    assert tracker.line == "Part of #{number}"


def test_epic_tasks_are_the_issues_whose_body_has_the_line():
    tracker, _ = make()
    assert sorted(tracker.epic_tasks("1")) == [4, 5, 6, 7]
    assert tracker.epic_tasks("2") == []


def test_epic_reads_the_issue_as_an_epic():
    tracker, _ = make()
    epic = tracker.epic("1")
    assert (epic.id, epic.title, epic.state, epic.status) == ("1", "Epic: sandbox plan", "open", "ready")


def test_epic_of_task_keeps_the_labels():
    task = ports.Task(number=1, title="t", state="open", status="ready", labels=("qa", "status/ready"))
    assert forgejo.epic_of_task(task).labels == ("qa", "status/ready")


def test_closing_reference():
    tracker, _ = make()
    assert tracker.closing_reference(7) == "Closes #7"


def test_mentions_are_the_comments_naming_me_that_are_not_mine():
    tracker, _ = make()
    found = tracker.mentions("anon", "")
    assert [(m.id, m.where, m.number, m.author) for m in found] == [("issue-22222", "issue", 1, "reviewer")]
    assert found[0].body == "@anon please look at this" and found[0].url.endswith("#issuecomment-22222")


def test_mentions_without_the_notification_scope_are_a_tracker_error():
    url = f"{API}/notifications?all=true&limit=50"
    tracker, _ = make({("GET", url): (403, {"message": "token does not have scope"}, {})})
    with pytest.raises(forgejo.TrackerError):
        tracker.mentions("anon", "")


def test_mention_by_id_and_none_on_404():
    tracker, _ = make()
    assert tracker.mention("issue-22222").author == "reviewer"
    assert tracker.mention("issue-999999") is None


# ---- writes against a stateful server

class Server:
    """A Forgejo with the recorded issues, labels and edges. `lose` is a list of `(method, path-regex)`: the first
    matching write is done and its answer is lost (the connection drops)."""

    def __init__(self):
        self.issues = {n: json.loads(json.dumps(r)) for n, r in rows().items()}
        self.labels = {33: "status/ready", 34: "status/taken", 35: "status/done"}
        self.edges = {(1, 4), (1, 5), (1, 7), (4, 3)}
        self.lose, self.writes = [], []

    def __call__(self, method, url, headers, body):
        parts = urllib.parse.urlsplit(url)
        path = parts.path[len("/api/v1/repos/" + REPO):]
        query = urllib.parse.parse_qs(parts.query)
        data = json.loads(body) if body else None
        status, payload = self.handle(method, path, query, data)
        if method != "GET":
            self.writes.append((method, path, data))
            for lost in self.lose:
                if lost[0] == method and re.fullmatch(lost[1], path):
                    self.lose.remove(lost)
                    raise OSError("connection dropped")
        return status, {}, json.dumps(payload).encode()

    def handle(self, method, path, query, data):
        if (found := re.fullmatch(r"/issues/(\d+)", path)) and found.group(1) and int(found.group(1)) in self.issues:
            row = self.issues[int(found.group(1))]
            if method == "PATCH":
                row.update(data)
            return 200, row
        if path == "/issues" and method == "GET":
            wanted = query.get("state", ["open"])[0]
            found = [r for r in self.issues.values() if wanted == "all" or r["state"] == wanted]
            return 200, sorted(found, key=lambda r: -r["number"])
        if path == "/issues" and method == "POST":
            number = max(self.issues) + 1
            self.issues[number] = dict(rows()[N["c1"]], number=number, id=1000 + number, title=data["title"], body=data["body"], state="open", labels=[])
            return 201, self.issues[number]
        if found := re.fullmatch(r"/issues/(\d+)/dependencies", path):
            number = int(found.group(1))
            if method == "POST":
                if (number, data["index"]) in self.edges:
                    return 500, {"message": "dependency already exists"}
                self.edges.add((number, data["index"]))
                return 201, self.issues[number]
            return 200, [self.issues[b] for a, b in sorted(self.edges) if a == number]
        if found := re.fullmatch(r"/issues/(\d+)/blocks", path):
            return 200, [self.issues[a] for a, b in sorted(self.edges) if b == int(found.group(1))]
        if path == "/labels":
            return 200, [{"id": i, "name": n} for i, n in self.labels.items()]
        if found := re.fullmatch(r"/issues/(\d+)/labels(?:/(\d+))?", path):
            row = self.issues[int(found.group(1))]
            if method == "DELETE":
                row["labels"] = [label for label in row["labels"] if label["id"] != int(found.group(2))]
                return 204, None
            if method == "POST":
                row["labels"] += [{"id": i, "name": self.labels[i]} for i in data["labels"]]
            return 200, row["labels"]
        return 404, {"message": f"not served: {method} {path}"}


def served(server=None):
    server = server or Server()
    http = forgejo.Transport(lambda: "t0ken", server, API, 50)
    return forgejo.ForgejoTracker(REPO, http, STATUSES, "status/", "Part of #{number}"), server


def titled(server, title):
    return [n for n, r in server.issues.items() if r["title"] == title]


def test_set_status_swaps_the_status_labels():
    tracker, server = served()
    assert tracker.set_status(N["c1"], "taken") is True
    assert [label["name"] for label in server.issues[N["c1"]]["labels"]] == ["status/taken"]
    assert ("DELETE", f"/issues/{N['c1']}/labels/33", None) in server.writes
    assert ("POST", f"/issues/{N['c1']}/labels", {"labels": [34]}) in server.writes


def test_set_status_is_false_when_the_status_is_there_and_writes_nothing():
    tracker, server = served()
    assert tracker.set_status(N["plain"], "taken") is False
    assert server.writes == []


def test_set_epic_status_acts_on_the_epic_issue():
    tracker, server = served()
    assert tracker.set_epic_status("1", "taken") is True
    assert [label["name"] for label in server.issues[1]["labels"]] == ["status/taken"]


def test_close_patches_the_state_and_is_false_when_closed():
    tracker, server = served()
    assert tracker.close(N["c1"], "completed") is True
    assert server.issues[N["c1"]]["state"] == "closed" and ("PATCH", "/issues/4", {"state": "closed"}) in server.writes
    assert tracker.close(N["c1"], "completed") is False
    assert tracker.close_epic("1", "completed") is True


def test_close_refuses_a_reason_outside_the_trackers_set_before_any_request():
    tracker, server = served()
    writes = len(server.writes)
    with pytest.raises(TrackerError, match="split into"):
        tracker.close(N["c1"], "split into #1, #2")
    assert len(server.writes) == writes and server.issues[N["c1"]]["state"] != "closed"


def children_of(server, parent):
    return sorted(n for n, r in server.issues.items() if f"Part of #{parent}" in r["body"].splitlines())


def test_split_creates_a_child_with_its_line_and_its_edge():
    tracker, server = served()
    made = tracker.split(N["plain"], [{"title": "New child", "body": "Do it."}])
    assert made == [titled(server, "New child")[0]]
    child = server.issues[made[0]]
    assert child["body"].splitlines()[0] == "Part of #2" and "Do it." in child["body"]
    assert (N["plain"], made[0]) in server.edges


@pytest.mark.parametrize("lost", [("POST", r"/issues"), ("POST", r"/issues/2/dependencies")])
def test_split_after_a_lost_response_is_completed_by_the_second_call(lost):
    tracker, server = served()
    server.lose.append(lost)
    with pytest.raises(forgejo.TrackerError):
        tracker.split(N["plain"], [{"title": "New child", "body": "Do it."}])
    made = tracker.split(N["plain"], [{"title": "New child", "body": "Do it."}])
    assert len(titled(server, "New child")) == 1 and made == titled(server, "New child")
    assert (N["plain"], made[0]) in server.edges and server.issues[made[0]]["body"].splitlines()[0] == "Part of #2"


def test_split_after_a_lost_body_edit_is_completed_by_the_second_call():
    tracker, server = served()
    server.issues[N["orphan"]]["body"] = "No line yet."          # a child that exists with no line and no edge
    server.edges.add((N["plain"], N["orphan"]))                  # but is already one of the plain task's dependencies
    server.issues[N["orphan"]]["title"] = "Orphan child"
    server.lose.append(("PATCH", rf"/issues/{N['orphan']}"))
    with pytest.raises(forgejo.TrackerError):
        tracker.split(N["plain"], [{"title": "Orphan child", "body": ""}])
    assert tracker.split(N["plain"], [{"title": "Orphan child", "body": ""}]) == [N["orphan"]]
    assert server.issues[N["orphan"]]["body"].splitlines()[0] == "Part of #2" and len(titled(server, "Orphan child")) == 1


def test_split_takes_an_existing_child_by_title_and_writes_nothing():
    tracker, server = served()
    assert tracker.split(1, [{"title": "Child one", "body": ""}]) == [N["c1"]]
    assert server.writes == []


def test_split_does_not_report_a_write_it_cannot_read_back():
    tracker, server = served()
    original = server.handle

    def forgetful(method, path, query, data):
        if method == "POST" and path.endswith("/dependencies"):
            return 201, {}
        return original(method, path, query, data)
    server.handle = forgetful
    with pytest.raises(forgejo.TrackerError):
        tracker.split(N["plain"], [{"title": "New child", "body": ""}])


# ---- the registry and the settings

def configured(tmp_path, extra=""):
    machine = tmp_path / "machine.toml"
    machine.write_text("")
    token = tmp_path / "token"
    token.write_text("secret-token\n")
    (tmp_path / "engine.toml").write_text(
        f'[repositories.sandbox]\ntracker = "forgejo:{REPO}"\nhost_url = "https://forgejo.example"\ntoken_file = "{token}"\n'
        f'[repositories.sandbox.statuses]\nqueue = "ready"\ntaken = "taken"\n{extra}')
    return settings.load(None, machine_file=machine, shipped=shipped.DIR)


def test_the_registry_serves_a_forgejo_tracker_with_the_settings(tmp_path, monkeypatch):
    from vataga.engine import trackers
    seen = []

    def fetch(method, url, headers, body):
        seen.append((url, headers))
        return 200, {}, json.dumps(rows()[N["c1"]]).encode()
    monkeypatch.setattr(forgejo, "fetch_of", lambda: fetch)
    loaded = configured(tmp_path)
    tracker = trackers.connect_tracker(loaded, "sandbox")
    assert isinstance(tracker, forgejo.ForgejoTracker) and tracker.line == "Part of #{number}"
    assert tracker.task(4).status == "ready"
    assert seen[0][0] == f"{API.replace('/api/v1', '')}/api/v1/repos/{REPO}/issues/4"
    assert seen[0][1]["Authorization"] == "token secret-token"


def test_the_parent_line_is_a_setting(tmp_path):
    tracker = forgejo.connect_tracker(configured(tmp_path, '[repositories.sandbox.forgejo]\nparent_line = "Epic: #{number}"\n'), "sandbox")
    assert tracker.line == "Epic: #{number}" and forgejo.parent_of("Epic: #3", tracker.line) == 3


def test_a_forgejo_repository_without_its_server_is_refused(tmp_path):
    loaded = configured(tmp_path)
    (tmp_path / "engine.toml").write_text(f'[repositories.sandbox]\ntracker = "forgejo:{REPO}"\n')
    with pytest.raises(forgejo.TrackerError):
        forgejo.connect_tracker(settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR), "sandbox")


def test_task_labels_and_created():
    row = {"number": 5, "title": "t", "state": "open", "html_url": "u", "created_at": "2026-11-01T10:00:00Z",
           "labels": [{"name": "status/ready"}, {"name": "bug"}]}
    task = forgejo.task_of(row, "status/")
    assert task.labels == ("status/ready", "bug") and task.created == "2026-11-01T10:00:00Z"
    bare = forgejo.task_of({"number": 5, "state": "open", "labels": []}, "status/")
    assert bare.labels == () and bare.created == ""


def test_forgejo_epic_members_from_all():
    tracker, replay = make()
    tasks = tracker.epic_members("1")
    assert sorted(t.number for t in tasks) == [4, 5, 6, 7]
    assert all((t.open_blockers, t.blockers_total, t.subtasks) == (None, None, None) for t in tasks)
    assert replay.seen == [("GET", repo_url("/issues?state=all&type=issues&limit=50"))]     # `_all()` once, nothing by number
    assert tracker.epic_members("2") == []


# ---- the order of tasks: add_blocker and blocking (the server is the small stateful one above; its `blocks` is built, the
# real one is recorded for #1)

def test_forgejo_add_blocker_posts_and_reads_back():
    tracker, server = served()
    assert tracker.add_blocker(N["plain"], N["blocker"]) is True
    assert (N["plain"], N["blocker"]) in server.edges
    assert server.writes == [("POST", f"/issues/{N['plain']}/dependencies", {"owner": "anon", "repo": "harness-sandbox", "index": N["blocker"]})]


def test_forgejo_add_blocker_existing_is_false():
    tracker, server = served()
    assert tracker.add_blocker(N["c1"], N["blocker"]) is False
    assert server.writes == []


def test_forgejo_add_blocker_not_kept_is_an_error():
    tracker, server = served()
    original = server.handle
    server.handle = lambda method, path, query, data: (201, {}) if method == "POST" else original(method, path, query, data)
    with pytest.raises(forgejo.TrackerError, match="not there"):
        tracker.add_blocker(N["plain"], N["blocker"])


def test_forgejo_blocking():
    tracker, server = served()
    server.edges.add((N["plain"], N["blocker"]))
    assert tracker.blocking(N["blocker"]) == [N["plain"], N["c1"]]
    server.issues[N["plain"]]["state"] = "closed"
    assert tracker.blocking(N["blocker"]) == [N["c1"]]        # a closed one is no longer blocked


def test_forgejo_blocking_of_a_child_leaves_out_its_parent():
    tracker, _ = served()
    assert tracker.blocking(N["c1"]) == []        # the edge (1, 4) is "the epic depends on its child", not a block


# ---- find_marked: recorded in anon/harness-sandbox (fixtures/forgejo/issues_by_creator.json)

LISTED = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "issues_by_creator.json").read_text())
LIST_CALL = LISTED["calls"][0]


def marked(extra=None, size=50):
    """A tracker over the recorded issue list of the creator; `/user` answers the account that recorded it."""
    login = LIST_CALL["body"][0]["user"]["login"]
    answers = {("GET", f"{API}/user"): (200, {"login": login}, {}),
               ("GET", LIST_CALL["url"]): (LIST_CALL["status"], LIST_CALL["body"], LIST_CALL["headers"])}
    return make({**answers, **(extra or {})}, size)


def test_find_marked_matches_body():
    tracker, replay = marked()
    assert tracker.find_marked(LISTED["marker"]) == [LISTED["marker_issue"]]
    assert ("GET", LIST_CALL["url"]) in replay.seen


def test_all_pages_read():
    rows = LIST_CALL["body"]
    second = {**rows[2], "number": 900, "body": f"again {LISTED['marker']}"}
    nxt = LIST_CALL["url"] + "&page=2"
    tracker, replay = marked({("GET", LIST_CALL["url"]): (200, rows[:2], {"link": f'<{nxt}>; rel="next"'}),
                              ("GET", nxt): (200, [second], {})})
    assert tracker.find_marked(LISTED["marker"]) == [LISTED["marker_issue"], 900]
    assert ("GET", nxt) in replay.seen


def test_failed_page_raises():
    from vataga.ports.tracker import TrackerError
    rows = LIST_CALL["body"]
    first_url = LIST_CALL["url"]
    nxt = first_url + "&page=2"
    tracker, _ = marked({("GET", first_url): (200, rows[:2], {"link": f'<{nxt}>; rel="next"'}),
                         ("GET", nxt): (502, {"message": "Bad Gateway"}, {})})
    with pytest.raises(TrackerError):
        tracker.find_marked(LISTED["marker"])


# ---- create_task and attach (the writes `split` makes, on the stateful Forgejo)

def test_create_task_same_title_makes_new():
    tracker, server = served()
    title = server.issues[N["c1"]]["title"]
    assert (1, N["c1"]) in server.edges
    number = tracker.create_task(title, "again")
    assert number != N["c1"] and titled(server, title) == [N["c1"], number]
    assert server.writes == [("POST", "/issues", {"title": title, "body": "again"})]


def test_create_task_sends_the_label_ids():
    tracker, server = served()
    tracker.create_task("labelled", "text", ("status/done",))
    assert server.writes == [("POST", "/issues", {"title": "labelled", "body": "text", "labels": [35]})]


def test_create_task_with_an_unknown_label_writes_nothing():
    tracker, server = served()
    with pytest.raises(Exception, match="does not exist"):
        tracker.create_task("labelled", "text", ("nope",))
    assert server.writes == []


def test_attach_existing():
    tracker, server = served()
    number = tracker.create_task("new part", "text")
    assert tracker.attach(N["epic"], number) is True
    assert server.issues[number]["body"] == "Part of #1\n\ntext" and (1, number) in server.edges
    assert tracker.epic_of(number) == "1"


def test_attach_twice_false():
    tracker, server = served()
    number = tracker.create_task("new part", "")
    tracker.attach(N["epic"], number)
    server.writes.clear()
    assert tracker.attach(N["epic"], number) is False
    assert server.writes == []


@pytest.mark.parametrize("lost", [("PATCH", r"/issues/\d+"), ("POST", r"/issues/1/dependencies")])
def test_attach_cut_off_is_completed_by_the_next_call(lost):
    tracker, server = served()
    number = tracker.create_task("new part", "text")
    server.lose.append(lost)
    with pytest.raises(forgejo.TrackerError):
        tracker.attach(N["epic"], number)
    tracker.attach(N["epic"], number)
    assert server.issues[number]["body"] == "Part of #1\n\ntext" and (1, number) in server.edges


@pytest.mark.parametrize("parent, child", [(9999, N["plain"]), (N["epic"], 9999), (N["plain"], N["c1"]), (N["plain"], N["plain"])],
                         ids=["no parent", "no child", "another parent", "itself"])
def test_attach_failure_raises(parent, child):
    tracker, server = served()
    with pytest.raises(forgejo.TrackerError):
        tracker.attach(parent, child)
    assert server.writes == []


# ---- create_task and attach: recorded in anon/harness-sandbox (fixtures/forgejo/create_attach.json)

ATTACH = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "create_attach.json").read_text())


def test_create_task_and_attach_on_the_recorded_answers():
    """Each call is the next recorded one, with its body: create, attach, attach again, a same-title create, the read-back."""
    left = list(ATTACH["calls"])

    def fetch(method, url, headers, body):
        call = left.pop(0)
        assert (method, url, json.loads(body) if body else None) == (call["method"], call["url"], call["request"])
        return call["status"], dict(call["headers"]), json.dumps(call["body"]).encode()

    tracker = forgejo.ForgejoTracker(ATTACH["repository"], forgejo.Transport(lambda: "t0ken", fetch, API), STATUSES, "status/",
                                     "Part of #{number}")
    parent, child, twin = (ATTACH["numbers"][key] for key in ("parent", "child", "twin"))
    assert tracker.create_task("q7b recorded parent", "The parent of the recording.") == parent
    assert tracker.create_task("q7b recorded child", "The child of the recording.") == child
    assert tracker.attach(parent, child) is True
    assert tracker.attach(parent, child) is False
    assert tracker.create_task("q7b recorded child", "The child of the recording.") == twin != child
    assert tracker.epic_of(child) == str(parent) and tracker.epic_tasks(parent) == [child]
    with pytest.raises(forgejo.TrackerError):
        tracker.attach(parent, 999999)


# ---- the calls of the source `tracker label`: recorded in anon/harness-sandbox (fixtures/forgejo/labelled.json)

LABELLED = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "labelled.json").read_text())
FOUND = LABELLED["issues"]["labelled"]


def labelled_call(name):
    """The answer the real Forgejo gave to the call `name` of the recording."""
    return next(call for call in LABELLED["calls"] if call["name"] == name)


def labelled_tracker(*names, extra=None):
    routes = {(call["method"], call["url"]): (call["status"], call["body"], call["headers"]) for call in map(labelled_call, names)}
    return make({**routes, **(extra or {})})


def test_open_labelled_lists_the_open_issues_with_the_label():
    tracker, replay = labelled_tracker("open_labelled")
    found = tracker.open_labelled(LABELLED["label"])
    assert [(task.number, task.state) for task in found] == [(FOUND, "open")] and LABELLED["label"] in found[0].labels
    assert replay.seen == [("GET", labelled_call("open_labelled")["url"])] and "state=open" in replay.seen[0][1] and f"labels={LABELLED['label']}" in replay.seen[0][1]


def test_open_labelled_leaves_out_a_pull_request():
    call = labelled_call("open_labelled")
    pull = {**call["body"][0], "number": 999, "pull_request": {"merged": False}}
    tracker, _ = labelled_tracker(extra={("GET", call["url"]): (200, [pull, *call["body"]], call["headers"])})
    assert [task.number for task in tracker.open_labelled(LABELLED["label"])] == [FOUND]


def test_comment_posts_the_text_and_returns_the_id_it_reads_back():
    tracker, replay = labelled_tracker("comment")
    call = labelled_call("comment")
    assert tracker.comment(FOUND, call["text"]) == call["body"]["id"]
    assert replay.writes == [("POST", call["url"], {"body": call["text"]})]


def test_a_comment_the_answer_does_not_hold_is_an_error():
    call = labelled_call("comment")
    tracker, _ = labelled_tracker(extra={("POST", call["url"]): (201, {**call["body"], "body": "other"}, {})})
    with pytest.raises(TrackerError, match="not there"):
        tracker.comment(FOUND, call["text"])


def test_close_with_a_reason_is_read_back():
    tracker, replay = labelled_tracker("read", "close")
    assert tracker.close(FOUND, labelled_call("close")["reason"]) is True
    assert replay.writes == [("PATCH", labelled_call("close")["url"], {"state": "closed"})]


def test_a_close_the_answer_does_not_show_is_an_error():
    call = labelled_call("close")
    tracker, _ = labelled_tracker("read", extra={("PATCH", call["url"]): (200, {**call["body"], "state": "open"}, {})})
    with pytest.raises(TrackerError, match="not closed"):
        tracker.close(FOUND, call["reason"])


def test_the_closed_issue_is_read_back_as_closed():
    tracker, replay = labelled_tracker("read after close")
    assert tracker.task(FOUND).state == "closed"
    assert tracker.close(FOUND, "completed") is False and replay.writes == []
