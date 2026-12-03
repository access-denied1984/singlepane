"""`tracker_public`: text bound for a public tracker is checked against the machine's private-name list before any
write. The list is synthetic here; a blocked write reaches the (recording) client zero times."""
from typing import Protocol

import pytest

from singlepane.core import actions, deny_terms, public_guard
from singlepane.ports import tracker
from singlepane.ports.tracker import TrackerError
from singlepane.settings import config

TERMS = ["acme-secret", "/home/someone"]


class Recorder:
    """A tracker client that records every call that would reach the network."""

    def __init__(self):
        self.calls = []
        self.repo = "o/r"

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return 7 if name in ("create", "create_group") else {"id": 1}
        return call

    # signatures as the protocol declares them
    def create(self, title, body, epic=None):
        self.calls.append(("create", (title, body), {"epic": epic}))
        return 7

    def comment(self, number, text):
        self.calls.append(("comment", (number, text), {}))
        return {"id": 1}

    def create_group(self, title, body):
        self.calls.append(("create_group", (title, body), {}))
        return "7"

    def edit(self, number, body):
        self.calls.append(("edit", (number, body), {}))

    def rename(self, number, title):
        self.calls.append(("rename", (number, title), {}))

    def label(self, card_id, name):
        self.calls.append(("label", (card_id, name), {}))

    def set_status(self, number, status):
        self.calls.append(("set_status", (number, status), {}))

    def attach(self, number, sources, caption=None):
        self.calls.append(("attach", (number, sources), {}))

    def workflow(self):
        self.calls.append(("workflow", (), {}))

    stored = {}

    def issue(self, number):
        if number == "unreadable":
            raise OSError("down")
        return {"number": number, **self.stored.get(number, {})}

    def claim(self, number, executor):
        self.calls.append(("claim", (number, executor), {}))

    def close(self, number):
        self.calls.append(("close", (number,), {}))

    def block(self, blocker, blocked):
        self.calls.append(("block", (blocker, blocked), {}))


@pytest.fixture
def listed(tmp_path, monkeypatch):
    path = tmp_path / "terms.txt"
    path.write_text("\n".join(TERMS) + "\n\n", encoding="utf-8")
    monkeypatch.setenv(deny_terms.ENV, str(path))
    return path


def project(**more):
    return config.Project(**{**dict(name="p", repo="/nowhere", key="SP", tracker="rec", delivery="pr"), **more})


@pytest.fixture
def client(monkeypatch):
    recorder = Recorder()
    monkeypatch.setitem(tracker.FACTORIES, "rec", lambda p: recorder)
    return recorder


# ---- the setting

def test_tracker_public_defaults_to_false():
    assert project().tracker_public is False


@pytest.mark.parametrize("value", ["yes", 1, None, "true"])
def test_tracker_public_must_be_a_bool(value):
    with pytest.raises(config.ConfigError, match="project p: tracker_public"):
        config.checked_settings("p", {"tracker_public": value})


def test_tracker_public_true_is_accepted():
    assert config.checked_settings("p", {"tracker_public": True})["tracker_public"] is True


def test_a_private_project_gets_its_own_client(client, listed):
    assert tracker.build(project()) is client


def test_a_public_project_gets_a_guarded_client(client, listed):
    built = tracker.build(project(tracker_public=True))
    assert isinstance(built, public_guard.Guarded) and built is not client


# ---- clean text proceeds

def test_clean_text_reaches_the_client(client, listed):
    built = tracker.build(project(tracker_public=True))
    assert built.create("A title", "A body <!-- harness:k -->") == 7
    built.comment(3, "A comment")
    built.edit(3, "new body")
    built.rename(3, "new title")
    built.label("3", "area/ui")
    assert [c[0] for c in client.calls] == ["create", "comment", "edit", "rename", "label"]


def test_reads_pass_untouched_and_unchecked(client, listed):
    built = tracker.build(project(tracker_public=True))
    assert built.issue(5) == {"number": 5}
    assert built.repo == "o/r"


# ---- every method of the tracker port is classified

def test_a_public_client_answers_read_card(client, listed):
    built = tracker.build(project(tracker_public=True))
    assert built.read_card(5) == {"id": 1}
    assert client.calls == [("read_card", (5,), {})]


def port_methods(protocol):
    return {name for name, member in vars(protocol).items() if callable(member) and not name.startswith("_")}


def check_port_is_classified(protocol):
    unclassified = port_methods(protocol) - public_guard.READS - public_guard.WRITES
    assert not unclassified, f"tracker port methods the guard does not know: {sorted(unclassified)}"


def test_every_port_method_is_a_read_or_a_checked_write():
    check_port_is_classified(tracker.Tracker)


def test_the_port_walk_catches_a_new_method():
    class Grown(tracker.Tracker, Protocol):
        def brand_new(self, number: int) -> None: ...

    with pytest.raises(AssertionError, match="brand_new"):
        check_port_is_classified(Grown)


# ---- blocked text: zero calls

@pytest.mark.parametrize("call, field", [
    (lambda c: c.create("About ACME-Secret", "clean"), "title"),
    (lambda c: c.create("clean", "see /home/someone/x"), "body"),
    (lambda c: c.create_group("clean", "acme-secret"), "body"),
    (lambda c: c.comment(3, "the Acme-SECRET one"), "text"),
    (lambda c: c.edit(3, "acme-secret"), "body"),
    (lambda c: c.rename(3, "acme-secret"), "title"),
    (lambda c: c.label("3", "acme-secret"), "name"),
    (lambda c: c.set_status(3, "acme-secret"), "status"),
])
def test_a_blocked_field_makes_no_call(client, listed, call, field):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked) as stopped:
        call(built)
    assert client.calls == []
    assert field in str(stopped.value)
    assert not any(t in str(stopped.value).lower() for t in TERMS)


def test_embedded_metadata_is_checked(client, listed):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked):
        built.create("clean", "text\n\n<!-- migrated-from: acme-secret-12 -->")
    assert client.calls == []


def test_message_has_neither_input_nor_terms(client, listed):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked) as stopped:
        built.comment(3, "UNIQUE-INPUT-MARKER acme-secret")
    text = str(stopped.value)
    assert "UNIQUE-INPUT-MARKER" not in text and "acme-secret" not in text.lower()
    assert isinstance(stopped.value, TrackerError)


def test_invisible_characters_do_not_hide_a_term(client, listed):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked):
        built.comment(3, "acme\u200b-secret")
    with pytest.raises(public_guard.Blocked):
        built.comment(3, "ＡＣＭＥ-secret")
    assert client.calls == []


# ---- fail closed

def test_missing_list_blocks_even_clean_text(client, tmp_path, monkeypatch):
    monkeypatch.setenv(deny_terms.ENV, str(tmp_path / "absent.txt"))
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked, match="private-name list"):
        built.comment(3, "clean")
    assert client.calls == []


def test_unreadable_list_blocks(client, tmp_path, monkeypatch):
    monkeypatch.setenv(deny_terms.ENV, str(tmp_path))       # a directory cannot be read as a file
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked, match="private-name list"):
        built.comment(3, "clean")
    assert client.calls == []


@pytest.mark.parametrize("content", ["", "\n\n  \n"])
def test_empty_list_blocks(client, tmp_path, monkeypatch, content):
    path = tmp_path / "t.txt"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv(deny_terms.ENV, str(path))
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked, match="empty"):
        built.create("clean", "clean")
    assert client.calls == []


def test_a_private_project_needs_no_list(client, tmp_path, monkeypatch):
    monkeypatch.setenv(deny_terms.ENV, str(tmp_path / "absent.txt"))
    tracker.build(project()).comment(3, "acme-secret")
    assert [c[0] for c in client.calls] == ["comment"]


# ---- paths the check does not cover are refused

@pytest.mark.parametrize("name, args", [("attach", (3, ["/tmp/x.png"])), ("workflow", ()), ("handoff_port", ()),
                                        ("anything_else", ())])
def test_uncovered_methods_are_refused(client, listed, name, args):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked, match="not covered"):
        getattr(built, name)(*args)
    assert client.calls == []


def test_non_text_payload_is_refused(client, listed):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked, match="not covered"):
        built.comment(3, b"raw bytes")
    assert client.calls == []


def test_nested_text_is_checked(client, listed):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked):
        built.create("clean", "clean", epic=["x", {"k": "acme-secret"}])
    assert client.calls == []


# ---- the bulk entry point

def test_bulk_publish_checks_everything_before_the_first_write(client, listed):
    writes = [("create", ("one", "clean")), ("create", ("two", "clean")), ("comment", (1, "acme-secret"))]
    with pytest.raises(public_guard.Blocked) as stopped:
        public_guard.publish_all(project(tracker_public=True), writes)
    assert client.calls == []
    assert "write 3" in str(stopped.value) and "text" in str(stopped.value)


def test_bulk_publish_sends_clean_writes_in_order(client, listed):
    writes = [("create", ("one", "clean")), ("comment", (1, "fine"))]
    result = public_guard.publish_all(project(tracker_public=True), writes)
    assert [c[0] for c in client.calls] == ["create", "comment"] and result == [7, {"id": 1}]


def test_bulk_publish_refuses_an_uncovered_method_before_any_write(client, listed):
    writes = [("create", ("one", "clean")), ("attach", (1, ["/tmp/x"]))]
    with pytest.raises(public_guard.Blocked, match="not covered"):
        public_guard.publish_all(project(tracker_public=True), writes)
    assert client.calls == []


def test_bulk_publish_of_a_private_project_is_unchecked(client, tmp_path, monkeypatch):
    monkeypatch.setenv(deny_terms.ENV, str(tmp_path / "absent.txt"))
    public_guard.publish_all(project(), [("comment", (1, "acme-secret"))])
    assert [c[0] for c in client.calls] == ["comment"]


# ---- the other text path of the same project: a reply on a pull request

def test_pr_reply_is_checked_before_gh(client, listed, monkeypatch):
    sent = []
    monkeypatch.setattr(actions, "gh", lambda *a, **k: sent.append(a) or "{}")
    params = {"text": "about acme-secret", "source": "pr_comment", "pr": 4, "slug": "o/r", "ref": "https://x/c"}
    with pytest.raises(public_guard.Blocked):
        actions.perform_reply(project(tracker_public=True), params, "k")
    assert sent == []


def test_pr_reply_on_a_private_project_is_unchecked(client, tmp_path, monkeypatch):
    monkeypatch.setenv(deny_terms.ENV, str(tmp_path / "absent.txt"))
    sent = []
    monkeypatch.setattr(actions, "gh", lambda *a, **k: sent.append(a) or '{"html_url": "https://x/1"}')
    params = {"text": "about acme-secret", "source": "pr_comment", "pr": 4, "slug": "o/r", "ref": "https://x/c"}
    try:
        actions.perform_reply(project(), params, "k")
    except Exception:
        pass
    assert sent


# ---- the shipped adapters behind the guard

def test_forgejo_client_sends_no_request_for_a_blocked_write(listed, monkeypatch):
    from singlepane.adapters.forgejo.client import Forgejo
    sent = []
    forgejo = Forgejo("https://forge.test/api/v1/repos/o/r", "t")
    monkeypatch.setattr(forgejo, "call", lambda *a, **k: sent.append(a) or {"number": 1})
    built = public_guard.Guarded(forgejo, project(tracker_public=True))
    with pytest.raises(public_guard.Blocked):
        built.create("clean", "about acme-secret")
    assert sent == []
    assert built.create("clean", "fine") == 1 and len(sent) == 1


def test_github_client_sends_no_request_for_a_blocked_write(listed):
    from singlepane.adapters.github import issues_client
    requests = []
    github = issues_client.GitHubIssues(project(tracker="github", tracker_public=True), "o/r", lambda: "t",
                                        lambda *a: requests.append(a))
    built = public_guard.Guarded(github, github.project)
    with pytest.raises(public_guard.Blocked):
        built.comment(3, "acme-secret")
    assert requests == []


# ---- text the adapter renders itself

RENDERING = [
    lambda c: c.set_status(5, "Done"), lambda c: c.claim(5, "me"), lambda c: c.close(5),
    lambda c: c.block(5, 6), lambda c: c.release(5, "me"), lambda c: c.finish(5, "me")]


@pytest.mark.parametrize("call", RENDERING)
def test_a_rendering_write_of_a_client_that_cannot_check_its_text_is_refused(client, listed, call):
    built = tracker.build(project(tracker_public=True))
    with pytest.raises(public_guard.Blocked, match="cannot be checked"):
        call(built)
    assert client.calls == []


def test_bulk_publish_refuses_a_rendering_write_before_the_first_write(client, listed):
    with pytest.raises(public_guard.Blocked, match="cannot be checked"):
        public_guard.publish_all(project(tracker_public=True), [("create", ("a", "clean")), ("set_status", (5, "Done"))])
    assert client.calls == []


def test_a_client_that_checks_its_rendered_text_is_given_the_check_and_proceeds(listed):
    class Checking(Recorder):
        vets_rendered_text = True
        vet = None

    inner = Checking()
    built = public_guard.Guarded(inner, project(tracker_public=True))
    assert callable(inner.vet)
    with pytest.raises(public_guard.Blocked):
        inner.vet({"body": "ACME-secret"})
    inner.vet({"body": "fine"})
    built.set_status(5, "Done")
    assert [c[0] for c in inner.calls] == ["set_status"]


def test_nested_key_is_not_echoed(client, listed):
    built = tracker.build(project(tracker_public=True))
    for payload in ({"PRIVATE-INPUT": "acme-secret"}, {"acme-secret": "x"}):
        with pytest.raises(public_guard.Blocked) as stopped:
            built.create("clean", "clean", epic=payload)
        text = str(stopped.value).lower() + repr(stopped.value.fields).lower()
        assert "private-input" not in text and "acme-secret" not in text
    assert client.calls == []
