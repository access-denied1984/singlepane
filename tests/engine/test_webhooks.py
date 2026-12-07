"""GitHub webhooks: the signature, the registry event -> the references it concerns, the wake of exactly those, a delivery
seen once, the repository's hook (`engine webhook on|off|status`) and the polling that stays as the safety pass.

The payloads are the deliveries of `fixtures/github/hooks/<event>.json` (headers and payload, as GitHub sends them)."""
import hashlib
import hmac
import json
import stat
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from singlepane import cli
from singlepane.engine import api, daemon, events, settings, webhooks
from singlepane.engine.ports import Facts, Pr
from singlepane.engine.refs import Ref
from tests.engine.test_daemon import REPOSITORY, machine  # noqa: F401  (fixture)

FIXTURES = Path(__file__).parent / "fixtures" / "github" / "hooks"
SECRET = "s3cret"
TASK1, TASK2 = f"{REPOSITORY}#28", f"{REPOSITORY}#31"
OUR_PR, REVIEW, MENTION = f"{REPOSITORY}#pr-30", f"{REPOSITORY}#review-7", f"{REPOSITORY}#mention-issue-9"
BRANCH = "feat/sp-28/sp-287-live-check-webhook-wakes"
HEAD, OLD_HEAD = "f218b362db0420d99eb3c555f378c084e134d604", "0f86e7df82f750ae0ba1f0110ab9f84e2a3fc03b"      # the heads the recorded events name


def delivery(event):
    """A delivery recorded from the sandbox access-denied1984/harness-sandbox (headers as GitHub sent them, the secret and signature
    left out); only the repository's name is the tests' (`acme/demo`). `ping` and `release` are not recordable (GitHub's own test,
    and an event the hook is not asked for): written by hand after GitHub's documentation."""
    found = json.loads((FIXTURES / f"{event}.json").read_text())
    payload = found["payload"]
    if payload["repository"]["full_name"] == "access-denied1984/harness-sandbox":
        payload["repository"]["full_name"] = "acme/demo"
    return found["headers"], payload


def sign(body, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def facts(head, pr=None, base="main", target="main"):
    return Facts(task=None, head=head, base=base, pr=pr, checks="none", closed=False, target=target)


def known_world(found):
    """Five references the daemon knows: task 28 (PR 30, the head after the push, target main), task 31 (no PR, the older head, delivers
    into the PR's branch), our PR 30, a PR to review (7, head ddd4) and a mention."""
    def know(text, ref, read, pr=None):
        found.add(ref, "queued")
        found.known[text].facts, found.known[text].pr = read, pr
    know(TASK1, Ref(REPOSITORY, "task", "28"), facts(HEAD, 30), Pr(30, "open", HEAD, "main", BRANCH))
    know(TASK2, Ref(REPOSITORY, "task", "31"), facts(OLD_HEAD, None, base=BRANCH, target=BRANCH))
    know(OUR_PR, Ref(REPOSITORY, "pr comments", "30", "pr-"), facts(HEAD, 30))
    know(REVIEW, Ref(REPOSITORY, "pr review", "7", "review-"), facts("ddd4", 7))
    know(MENTION, Ref(REPOSITORY, "mention", "issue-9", "mention-"), facts(None))
    found.woken.clear()


@pytest.fixture
def hooked(machine):  # noqa: F811
    machine.set(f'[queue]\nparallel = 1\n[webhooks]\nsecret_file = "{machine.root / "hook.secret"}"\n')
    found = machine.daemon()
    known_world(found)
    found.polled_repositories = []
    found.poll_repository = lambda repository, engine, *rest, **more: found.polled_repositories.append(repository)
    return found


def woken_by(found, event):
    headers, payload = delivery(event)
    assert found.receive(event, headers["X-GitHub-Delivery"], payload)
    found.read_hooks()
    return set(found.woken)


# ---- the signature

def test_a_signature_is_the_hmac_sha256_of_the_body_with_the_secret():
    body = b'{"a": 1}'
    assert webhooks.valid(SECRET, body, sign(body))
    assert not webhooks.valid(SECRET, body, sign(body, "other"))
    assert not webhooks.valid(SECRET, body, sign(b'{"a": 2}'))
    assert not webhooks.valid(SECRET, body, None)
    assert not webhooks.valid(SECRET, body, sign(body).replace("sha256=", "sha1="))


def test_the_secret_file_is_created_0600_at_first_use_and_kept(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[webhooks]\nsecret_file = "{tmp_path / "state" / "hook.secret"}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml")
    first = webhooks.secret(loaded)
    assert first and stat.S_IMODE((tmp_path / "state" / "hook.secret").stat().st_mode) == 0o600
    assert webhooks.secret(loaded) == first


def test_the_webhook_settings_have_their_shipped_values(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[repositories.acme]\ntracker = "github:acme/demo"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml")
    assert loaded.value("daemon.webhook_poll_interval") == 1800
    assert loaded.repository_value("acme", "webhooks.github") is False
    assert loaded.value("webhooks.secret_file")


# ---- the registry: an event -> what it concerns

def test_each_event_names_what_it_concerns():
    names = lambda event: webhooks.concerns(event, delivery(event)[1])
    assert names("issues").tasks == (31,)
    assert names("sub_issues").tasks == (22, 31)
    comment = names("issue_comment")
    assert comment.tasks == (30,) and comment.prs == (30,) and comment.discover
    for event in ("pull_request", "pull_request_review", "pull_request_review_comment", "pull_request_review_thread"):
        assert names(event).prs == (30,) and names(event).branches == (BRANCH,), event
    for event in ("check_run", "check_suite"):
        assert names(event).heads == (HEAD,), event
    assert names("status").heads == (OLD_HEAD,)
    assert names("push").targets == (BRANCH,)
    assert names("release").poll is True                # unknown: one poll of the repository
    assert names("ping").poll is False                  # GitHub's own test of the hook: nothing to read


# ---- the wake: exactly the references it concerns

@pytest.mark.parametrize("event, expected", [
    ("issues", {TASK2}),
    ("sub_issues", {TASK2}),
    ("issue_comment", {TASK1, OUR_PR}),
    ("pull_request", {TASK1, OUR_PR}),
    ("pull_request_review", {TASK1, OUR_PR}),
    ("pull_request_review_comment", {TASK1, OUR_PR}),
    ("pull_request_review_thread", {TASK1, OUR_PR}),
    ("check_run", {TASK1, OUR_PR}),
    ("check_suite", {TASK1, OUR_PR}),
    ("status", {TASK2}),
    ("push", {TASK2}),
])
def test_a_delivery_wakes_exactly_the_references_it_concerns(hooked, event, expected):
    assert woken_by(hooked, event) == expected
    assert hooked.polled_repositories == []


def test_an_unknown_event_is_one_poll_of_that_repository_and_wakes_no_reference(hooked):
    assert woken_by(hooked, "release") == set()
    assert hooked.polled_repositories == [REPOSITORY]


def test_an_ended_reference_is_not_woken(hooked):
    hooked.known[TASK2].ended = True
    assert woken_by(hooked, "issues") == set()


def test_a_delivery_for_another_repository_wakes_nothing(hooked):
    headers, payload = delivery("issues")
    payload["repository"]["full_name"] = "acme/other"
    assert hooked.receive("issues", headers["X-GitHub-Delivery"], payload)
    hooked.read_hooks()
    assert hooked.woken == {} and hooked.polled_repositories == []


def test_every_wake_goes_to_the_event_log(hooked):
    woken_by(hooked, "sub_issues")
    log = events.Log(hooked.state, 100).after(0)
    wakes = [e for e in log if e["kind"] == "webhook"]
    assert sorted(e["ref"] for e in wakes) == [TASK2]
    assert {e["event"] for e in wakes} == {"sub_issues"}
    assert {e["delivery"] for e in wakes} == {delivery("sub_issues")[0]["X-GitHub-Delivery"]}


def test_a_redelivery_wakes_nothing_twice(hooked):
    assert woken_by(hooked, "issues") == {TASK2}
    hooked.woken.clear()
    headers, payload = delivery("issues")
    assert not hooked.receive("issues", headers["X-GitHub-Delivery"], payload)
    hooked.read_hooks()
    assert hooked.woken == {}
    assert len([e for e in events.Log(hooked.state, 100).after(0) if e["kind"] == "webhook"]) == 1


def test_a_delivery_seen_before_a_restart_is_not_handled_again(hooked, machine):  # noqa: F811
    woken_by(hooked, "issues")
    again = machine.daemon()
    headers, payload = delivery("issues")
    assert not again.receive("issues", headers["X-GitHub-Delivery"], payload)


def test_a_new_task_found_by_the_hook_is_known_and_woken(hooked, machine):  # noqa: F811
    hooked.poll_repository = daemon.Daemon.poll_repository.__get__(hooked)
    machine.tracker.add(3)
    headers, payload = delivery("issues")
    payload["issue"]["number"] = 3
    hooked.receive("issues", headers["X-GitHub-Delivery"], payload)
    hooked.read_hooks()
    assert f"{REPOSITORY}#3" in hooked.woken


def test_a_failed_read_of_the_sources_does_not_drop_the_wake_of_the_known_references(hooked):
    def fail(repository, engine):
        raise OSError("GET /issues: HTTP 502")
    hooked.discover = fail
    assert woken_by(hooked, "issue_comment") == {TASK1, OUR_PR}      # the references the comment concerns still wake


# ---- the route

@pytest.fixture
def listener(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "api.token"}"\n[webhooks]\nsecret_file = "{tmp_path / "hook.secret"}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml")
    (tmp_path / "hook.secret").write_text(SECRET + "\n")
    got = []
    daemon_like = SimpleNamespace(machine_file=tmp_path / "machine.toml", receive=lambda *a: got.append(a) or True)
    found = api.Server(daemon_like, loaded, ports=(0, 0), log=events.Log(tmp_path / "events", 100))
    found.start()
    found.got = got
    yield found
    found.stop()


def post(server, event, signature="valid", body=None, delivery_id="d-1", listener_port=None, path="/api/hooks/github"):
    body = json.dumps({"zen": "x", "repository": {"full_name": "acme/demo"}}).encode() if body is None else body
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery_id, "Content-Type": "application/json"}
    if signature == "valid":
        headers["X-Hub-Signature-256"] = sign(body)
    elif signature:
        headers["X-Hub-Signature-256"] = signature
    request = urllib.request.Request(f"http://127.0.0.1:{listener_port or server.public_port}{path}", headers=headers, method="POST", data=body)
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def test_a_signed_delivery_on_the_public_listener_is_204_with_no_session_and_handed_to_the_daemon(listener):
    status, body = post(listener, "issues")
    assert (status, body) == (204, b"")
    assert [(a[0], a[1]) for a in listener.got] == [("issues", "d-1")]
    assert listener.got[0][2]["repository"]["full_name"] == "acme/demo"


@pytest.mark.parametrize("signature", ["sha256=" + "0" * 64, "sha256=abc", None, "junk"])
def test_a_bad_or_missing_signature_is_401_and_nothing_is_done(listener, signature):
    assert post(listener, "issues", signature=signature)[0] == 401
    assert listener.got == []


def test_a_delivery_signed_for_another_body_is_401(listener):
    body = b'{"repository": {"full_name": "acme/demo"}}'
    assert post(listener, "issues", signature=sign(b"something else"), body=body)[0] == 401
    assert listener.got == []


def test_the_local_listener_does_not_take_deliveries(listener):
    assert post(listener, "issues", listener_port=listener.local_port)[0] in (401, 404)
    assert listener.got == []


def test_a_signed_ping_is_204_and_wakes_nothing(listener):
    assert post(listener, "ping")[0] == 204
    assert listener.got == []


def test_the_secret_is_created_when_the_route_first_needs_it(listener, tmp_path):
    (tmp_path / "hook.secret").unlink()
    assert post(listener, "issues")[0] == 401           # the new secret is not the sender's
    assert stat.S_IMODE((tmp_path / "hook.secret").stat().st_mode) == 0o600


# ---- the repository's hook

API = "https://api.github.com"
URL = "https://box.ts.net:8443/api/hooks/github"


class Hooks:
    """GitHub's `/repos/acme/demo/hooks`: a list, a create, an update, a delete."""

    def __init__(self):
        self.rows, self.calls = [], []

    def __call__(self, method, url, headers, body):
        path = url.removeprefix(API).split("?")[0]
        data = json.loads(body) if body else None
        self.calls.append((method, path))
        if path == "/repos/acme/demo/hooks" and method == "GET":
            return 200, {}, json.dumps(self.rows).encode()
        if path == "/repos/acme/demo/hooks" and method == "POST":
            row = {"id": len(self.rows) + 1, "active": True, **data}
            row["config"] = {k: v for k, v in data["config"].items() if k != "secret"}      # GitHub never returns the secret
            self.rows.append(row)
            return 201, {}, json.dumps(row).encode()
        if method in ("PATCH", "DELETE") and path.startswith("/repos/acme/demo/hooks/"):
            row = next(r for r in self.rows if r["id"] == int(path.rsplit("/", 1)[1]))
            if method == "DELETE":
                self.rows.remove(row)
                return 204, {}, b""
            row.update({k: v for k, v in data.items() if k != "config"})
            row["config"] = {**row["config"], **{k: v for k, v in data.get("config", {}).items() if k != "secret"}}
            return 200, {}, json.dumps(row).encode()
        return 404, {}, b'{"message": "no"}'


@pytest.fixture
def host():
    from singlepane.adapters.github.issues_transport import Transport
    fake = Hooks()
    fake.http = Transport(lambda: "t0ken", fake)
    return fake


def test_on_creates_one_hook_and_a_second_on_changes_nothing(host):
    assert webhooks.on(host.http, "acme/demo", URL, SECRET) == "created"
    assert len(host.rows) == 1
    row = host.rows[0]
    assert row["config"]["url"] == URL and row["config"]["content_type"] == "json" and row["events"] == list(webhooks.HOOK_EVENTS)
    host.calls.clear()
    assert webhooks.on(host.http, "acme/demo", URL, SECRET) == "unchanged"
    assert len(host.rows) == 1 and [c for c in host.calls if c[0] != "GET"] == []


def test_on_brings_a_hook_with_other_events_up_to_date(host):
    webhooks.on(host.http, "acme/demo", URL, SECRET)
    host.rows[0]["events"] = ["issues"]
    assert webhooks.on(host.http, "acme/demo", URL, SECRET) == "updated"
    assert host.rows[0]["events"] == list(webhooks.HOOK_EVENTS) and len(host.rows) == 1


def test_off_removes_the_hook_and_status_shows_it(host):
    assert webhooks.status(host.http, "acme/demo", URL) is None
    webhooks.on(host.http, "acme/demo", URL, SECRET)
    shown = webhooks.status(host.http, "acme/demo", URL)
    assert shown["id"] == 1 and shown["events"] == list(webhooks.HOOK_EVENTS) and shown["active"]
    assert webhooks.off(host.http, "acme/demo", URL) == "removed"
    assert host.rows == [] and webhooks.off(host.http, "acme/demo", URL) == "absent"


def test_other_hooks_of_the_repository_are_left_alone(host):
    host.rows.append({"id": 9, "active": True, "events": ["push"], "config": {"url": "https://elsewhere.example/hook"}})
    webhooks.on(host.http, "acme/demo", URL, SECRET)
    webhooks.off(host.http, "acme/demo", URL)
    assert [r["id"] for r in host.rows] == [9]


@pytest.fixture
def cli_machine(machine, monkeypatch, capsys):  # noqa: F811
    machine.set(f'[web]\napi_url = "https://box.ts.net:8443"\n[webhooks]\nsecret_file = "{machine.root / "hook.secret"}"\n'
                f'[api]\ntoken_file = "{machine.root / "api.token"}"\n')
    host = Hooks()
    from singlepane.adapters.github.issues_transport import Transport
    monkeypatch.setattr(webhooks, "connect", lambda loaded, repository: Transport(lambda: "t0ken", host))
    machine.hooks = host
    return machine


def run_cli(machine, *args):
    return cli.main(["--config", str(machine.machine), "engine", "webhook", *args])


def test_the_command_on_creates_the_hook_and_sets_the_repository_setting(cli_machine, capsys):
    assert run_cli(cli_machine, "on", REPOSITORY) == 0
    assert len(cli_machine.hooks.rows) == 1 and cli_machine.hooks.rows[0]["config"]["url"] == URL
    assert settings.load(REPOSITORY, cli_machine.machine).repository_value(REPOSITORY, "webhooks.github") is True
    assert run_cli(cli_machine, "on", REPOSITORY) == 0 and len(cli_machine.hooks.rows) == 1
    assert run_cli(cli_machine, "status", REPOSITORY) == 0 and "active" in capsys.readouterr().out
    assert run_cli(cli_machine, "off", REPOSITORY) == 0 and cli_machine.hooks.rows == []
    assert settings.load(REPOSITORY, cli_machine.machine).repository_value(REPOSITORY, "webhooks.github") is False


def test_on_without_an_api_url_is_refused_and_creates_nothing(cli_machine, capsys):
    cli_machine.set(f'[webhooks]\nsecret_file = "{cli_machine.root / "hook.secret"}"\n')
    assert run_cli(cli_machine, "on", REPOSITORY) == 1
    assert cli_machine.hooks.rows == [] and "web.api_url" in capsys.readouterr().err


# ---- the polling that stays

def poll_counter(found):
    found.polls = []
    found.poll_repository = lambda repository, engine, *rest, **more: found.polls.append(found.clock())


def test_with_a_webhook_on_the_repository_is_polled_at_the_webhook_interval(machine):  # noqa: F811
    machine.set('[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nwebhook_poll_interval = 1800\nsafety_interval = 100000000\n'
                f'[repositories.{REPOSITORY}.webhooks]\ngithub = true\n')
    found = machine.daemon()
    poll_counter(found)
    for _ in range(40):
        found.tick()
        machine.time += 60
    assert len(found.polls) == 2                        # at the start, then once per 1800 s


def test_without_a_webhook_it_is_polled_at_the_poll_interval(machine):  # noqa: F811
    machine.set('[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nwebhook_poll_interval = 1800\nsafety_interval = 100000000\n')
    found = machine.daemon()
    poll_counter(found)
    for _ in range(10):
        found.tick()
        machine.time += 60
    assert len(found.polls) == 10


def test_the_first_tick_is_a_full_poll_and_so_is_the_first_after_the_machine_slept(machine):  # noqa: F811
    machine.set('[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nwebhook_poll_interval = 1800\nsafety_interval = 100000000\n'
                f'[repositories.{REPOSITORY}.webhooks]\ngithub = true\n')
    found = machine.daemon()
    poll_counter(found)
    found.tick()
    assert len(found.polls) == 1
    machine.time += 100                                 # the webhook interval has not passed: no poll
    found.tick()
    assert len(found.polls) == 1
    machine.time += 2 * 1800 + 1                        # the machine slept: more than twice the interval
    found.tick()
    assert len(found.polls) == 2
    machine.time += 100
    found.tick()
    assert len(found.polls) == 2


def test_a_hook_that_github_lists_with_the_events_in_its_own_order_is_current(host):
    webhooks.on(host.http, "acme/demo", URL, SECRET)
    host.rows[0]["events"] = sorted(webhooks.HOOK_EVENTS, reverse=True)      # the order GitHub answers in is not the order sent
    host.calls.clear()
    assert webhooks.on(host.http, "acme/demo", URL, SECRET) == "unchanged"
    assert [c for c in host.calls if c[0] != "GET"] == []
    assert webhooks.status(host.http, "acme/demo", URL)["current"] is True
