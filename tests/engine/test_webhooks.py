"""GitHub webhooks: the signature, the registry event -> the references it concerns, the wake of exactly those, a delivery
seen once, the repository's hook (`engine webhook on|off|status`) and the polling that stays as the safety pass.

The payloads are the deliveries of `fixtures/github/hooks/<event>.json` (headers and payload, as GitHub sends them)."""
from vataga import shipped
import hashlib
import hmac
import json
import stat
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import api, daemon, events, settings, webhooks
from vataga.engine.ports import Facts, Pr
from vataga.engine.refs import Ref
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
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[webhooks]\nsecret_file = "{tmp_path / "state" / "hook.secret"}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    first = webhooks.secret(loaded)
    assert first and stat.S_IMODE((tmp_path / "state" / "hook.secret").stat().st_mode) == 0o600
    assert webhooks.secret(loaded) == first


def test_the_webhook_settings_have_their_shipped_values(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[repositories.acme]\ntracker = "github:acme/demo"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    assert loaded.value("daemon.webhook_poll_interval") == 1800
    assert loaded.repository_value("acme", "webhooks.github") is False
    assert loaded.value("webhooks.secret_file")


# ---- the registry: an event -> what it concerns

def test_each_event_names_what_it_concerns():
    names = lambda event: webhooks.concerns(event, delivery(event)[1])
    assert names("issues").tasks == (31,)
    assert names("sub_issues").tasks == (31,) and names("sub_issues").epics == (22,)
    assert names("issue_dependencies").dependencies == (31,) and names("issue_dependencies").tasks == ()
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


def test_hook_events_list_has_issue_dependencies():
    assert "issue_dependencies" in webhooks.HOOK_EVENTS and "issue_dependencies" in webhooks.EVENTS


# ---- the wake: exactly the references it concerns

@pytest.mark.parametrize("event, expected", [
    ("issues", {TASK2}),
    ("sub_issues", {TASK2}),
    ("issue_dependencies", {TASK2}),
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
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "api.token"}"\n[webhooks]\nsecret_file = "{tmp_path / "hook.secret"}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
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
    from vataga.adapters.github.issues_transport import Transport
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
    from vataga.adapters.github.issues_transport import Transport
    monkeypatch.setattr(webhooks, "connect", lambda loaded, repository: Transport(lambda: "t0ken", host))
    machine.hooks = host
    return machine


def run_cli(machine, *args):
    return cli.main(["--config", str(machine.machine), "engine", "webhook", *args])


def test_the_command_on_creates_the_hook_and_sets_the_repository_setting(cli_machine, capsys):
    assert run_cli(cli_machine, "on", REPOSITORY) == 0
    assert len(cli_machine.hooks.rows) == 1 and cli_machine.hooks.rows[0]["config"]["url"] == URL
    assert settings.load(REPOSITORY, cli_machine.machine, shipped=shipped.DIR).repository_value(REPOSITORY, "webhooks.github") is True
    assert run_cli(cli_machine, "on", REPOSITORY) == 0 and len(cli_machine.hooks.rows) == 1
    assert run_cli(cli_machine, "status", REPOSITORY) == 0 and "active" in capsys.readouterr().out
    assert run_cli(cli_machine, "off", REPOSITORY) == 0 and cli_machine.hooks.rows == []
    assert settings.load(REPOSITORY, cli_machine.machine, shipped=shipped.DIR).repository_value(REPOSITORY, "webhooks.github") is False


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


# ---- Forgejo
# The deliveries of tests/engine/fixtures/forgejo/hooks are recorded from a Forgejo 15.0.10 sandbox (repository anon/harness-sandbox, hook secret
# `fixture-secret`; host names replaced, signatures recomputed): the event is named by `X-Forgejo-Event-Type` (`X-Forgejo-Event` is coarser, a PR
# comment is `issue_comment` there), the signature `X-Forgejo-Signature` is the bare hex HMAC-SHA256 of the raw body. The hook's own API is in
# fixtures/forgejo/reviews_recorded.json.
FORGEJO = Path(__file__).parent / "fixtures" / "forgejo" / "hooks"
RECORDED_HOOKS = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "reviews_recorded.json").read_text())["calls"]
FORGEJO_EVENT_NAMES = ("issues", "issue_comment", "pull_request_comment", "pull_request", "pull_request_sync", "pull_request_review_approved",
                       "pull_request_review_rejected", "pull_request_review_comment", "push")
F_TASK, F_PR, F_BRANCH = 18, 19, "rec-hooks"                      # the issue, the PR and the branch of the recorded deliveries
F_TASK_REF, F_PR_REF, F_OTHER_REF = f"{REPOSITORY}#18", f"{REPOSITORY}#pr-19", f"{REPOSITORY}#31"
FORGEJO_URL = "https://box.ts.net:8443/api/hooks/forgejo"


def forgejo_delivery(event):
    found = json.loads((FORGEJO / f"{event}.json").read_text())
    payload = json.loads(found["body"])
    if payload["repository"]["full_name"] == "anon/harness-sandbox":
        payload["repository"]["full_name"] = "acme/demo"          # only the repository's name is the tests'
    return found["headers"], payload


def forgejo_raw(event):
    found = json.loads((FORGEJO / f"{event}.json").read_text())
    return found["headers"], found["body"].encode(), found["secret"]


def forgejo_sign(body, secret=SECRET):
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_the_providers_are_a_registry_with_github_and_forgejo():
    assert set(webhooks.PROVIDERS) == {"github", "forgejo"}
    github, forgejo = webhooks.PROVIDERS["github"], webhooks.PROVIDERS["forgejo"]
    assert (github.signature_header, github.event_header, github.delivery_header) == ("x-hub-signature-256", "x-github-event", "x-github-delivery")
    assert (forgejo.signature_header, forgejo.event_header, forgejo.delivery_header) == ("x-forgejo-signature", "x-forgejo-event-type", "x-forgejo-delivery")


def test_a_forgejo_signature_is_the_bare_hex_hmac_sha256_of_the_body():
    valid, body = webhooks.PROVIDERS["forgejo"].valid, b'{"a": 1}'
    assert valid(SECRET, body, forgejo_sign(body))
    assert not valid(SECRET, body, forgejo_sign(body, "other"))
    assert not valid(SECRET, body, forgejo_sign(b'{"a": 2}'))
    assert not valid(SECRET, body, None) and not valid("", body, forgejo_sign(body, ""))
    assert not valid(SECRET, body, "sha256=" + forgejo_sign(body))      # GitHub's form is not Forgejo's


def test_each_recorded_forgejo_delivery_is_signed_as_the_provider_checks_it():
    for event in FORGEJO_EVENT_NAMES:
        headers, body, secret = forgejo_raw(event)
        assert headers["X-Forgejo-Event-Type"] == event
        assert webhooks.PROVIDERS["forgejo"].valid(secret, body, headers["X-Forgejo-Signature"]), event
        assert not webhooks.PROVIDERS["forgejo"].valid("other", body, headers["X-Forgejo-Signature"]), event


def test_each_forgejo_event_names_what_it_concerns():
    names = lambda event: webhooks.concerns(event, forgejo_delivery(event)[1], "forgejo")
    assert names("issues").tasks == (F_TASK,) and names("issues").discover
    comment = names("issue_comment")
    assert comment.tasks == (F_TASK,) and comment.prs == () and comment.discover
    pr_comment = names("pull_request_comment")
    assert pr_comment.tasks == (F_PR,) and pr_comment.prs == (F_PR,)
    for event in ("pull_request", "pull_request_review_approved", "pull_request_review_rejected", "pull_request_review_comment"):
        assert names(event).prs == (F_PR,) and names(event).branches == (F_BRANCH,), event
    assert names("pull_request").discover is True
    assert names("pull_request_sync").prs == (F_PR,) and names("pull_request_sync").discover is False       # "synchronized", as GitHub's "synchronize"
    assert names("push").targets == (F_BRANCH,)
    assert webhooks.concerns("release", {}, "forgejo").poll is True


def forgejo_world(machine, extra=""):  # noqa: F811
    """The daemon of a repository that is on Forgejo, with the references of the recorded deliveries (issue 18, PR 19 on branch `rec-hooks`, a task 31 delivering into it)."""
    machine.engine_file.write_text(f'[skills]\nadapter = "none"\n[queue]\nparallel = 1\n[repositories.{REPOSITORY}]\nengine = "new"\n'
                                   f'tracker = "forgejo:acme/demo"\ncode_host = "forgejo"\nhost_url = "https://forgejo.example"\n{extra}')
    machine.set = lambda text: None
    found = machine.daemon()
    for text, ref, read, pr in ((F_TASK_REF, Ref(REPOSITORY, "task", str(F_TASK)), facts(HEAD, F_PR), Pr(F_PR, "open", HEAD, "main", F_BRANCH)),
                                (F_OTHER_REF, Ref(REPOSITORY, "task", "31"), facts(OLD_HEAD, None, base=F_BRANCH, target=F_BRANCH), None),
                                (F_PR_REF, Ref(REPOSITORY, "pr comments", str(F_PR), "pr-"), facts(HEAD, F_PR), None)):
        found.add(ref, "queued")
        found.known[text].facts, found.known[text].pr = read, pr
    found.woken.clear()
    found.polled_repositories = []
    found.poll_repository = lambda repository, engine, *rest, **more: found.polled_repositories.append(repository)
    return found


def woken_by_forgejo(found, event):
    headers, payload = forgejo_delivery(event)
    assert found.receive(event, headers["X-Forgejo-Delivery"], payload, "forgejo")
    found.read_hooks()
    return set(found.woken)


@pytest.mark.parametrize("event, expected", [
    ("issues", {F_TASK_REF}),
    ("issue_comment", {F_TASK_REF}),
    ("pull_request_comment", {F_TASK_REF, F_PR_REF}),
    ("pull_request", {F_TASK_REF, F_PR_REF}),
    ("pull_request_sync", {F_TASK_REF, F_PR_REF}),
    ("pull_request_review_approved", {F_TASK_REF, F_PR_REF}),
    ("pull_request_review_rejected", {F_TASK_REF, F_PR_REF}),
    ("pull_request_review_comment", {F_TASK_REF, F_PR_REF}),
    ("push", {F_OTHER_REF}),
])
def test_a_forgejo_delivery_wakes_exactly_the_references_it_concerns(machine, event, expected):  # noqa: F811
    found = forgejo_world(machine)
    assert woken_by_forgejo(found, event) == expected
    assert found.polled_repositories == []


def test_a_forgejo_redelivery_wakes_nothing_twice(machine):  # noqa: F811
    found = forgejo_world(machine)
    headers, payload = forgejo_delivery("pull_request")
    assert found.receive("pull_request", headers["X-Forgejo-Delivery"], payload, "forgejo") is True
    found.read_hooks()
    found.woken.clear()
    assert found.receive("pull_request", headers["X-Forgejo-Delivery"], payload, "forgejo") is False
    found.read_hooks()
    assert found.woken == {}


def test_a_forgejo_delivery_for_a_repository_that_is_on_github_wakes_nothing(machine):  # noqa: F811
    found = machine.daemon()          # `demo` is github:acme/demo
    known_world(found)
    found.poll_repository = lambda *a, **k: None
    assert woken_by_forgejo(found, "pull_request") == set()


def test_a_github_delivery_for_a_forgejo_repository_wakes_nothing(machine):  # noqa: F811
    found = forgejo_world(machine)
    headers, payload = delivery("pull_request")
    assert found.receive("pull_request", headers["X-GitHub-Delivery"], payload)
    found.read_hooks()
    assert found.woken == {}


def forgejo_post(server, event, signature="valid", body=None, delivery_id="d-1", path="/api/hooks/forgejo"):
    body = json.dumps({"repository": {"full_name": "acme/demo"}}).encode() if body is None else body
    headers = {"X-Forgejo-Event-Type": event, "X-Forgejo-Delivery": delivery_id, "Content-Type": "application/json"}
    if signature == "valid":
        headers["X-Forgejo-Signature"] = forgejo_sign(body)
    elif signature:
        headers["X-Forgejo-Signature"] = signature
    request = urllib.request.Request(f"http://127.0.0.1:{server.public_port}{path}", headers=headers, method="POST", data=body)
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def test_a_signed_forgejo_delivery_on_the_public_listener_is_204_and_handed_to_the_daemon_as_forgejo(listener):
    assert forgejo_post(listener, "pull_request") == (204, b"")
    [(event, delivery_id, payload, provider)] = listener.got
    assert (event, delivery_id, provider, payload["repository"]["full_name"]) == ("pull_request", "d-1", "forgejo", "acme/demo")


@pytest.mark.parametrize("signature", [None, "", "0" * 64, "sha256=" + "0" * 64])
def test_a_forgejo_delivery_with_a_bad_signature_does_nothing(listener, signature):
    assert forgejo_post(listener, "pull_request", signature=signature)[0] == 401
    assert listener.got == []


def test_a_forgejo_delivery_signed_for_another_body_is_401(listener):
    other = json.dumps({"repository": {"full_name": "acme/other"}}).encode()
    assert forgejo_post(listener, "pull_request", signature=forgejo_sign(other))[0] == 401 and listener.got == []


def test_a_github_signature_on_the_forgejo_route_and_the_reverse_do_nothing(listener):
    body = json.dumps({"repository": {"full_name": "acme/demo"}}).encode()
    assert forgejo_post(listener, "pull_request", signature=sign(body))[0] == 401
    assert post(listener, "pull_request", signature=forgejo_sign(body))[0] == 401
    assert listener.got == []


def test_a_forgejo_delivery_without_an_event_or_not_json_is_400(listener):
    assert forgejo_post(listener, "", body=b'{"repository": {}}')[0] == 400
    assert forgejo_post(listener, "push", body=b"not json", signature=forgejo_sign(b"not json"))[0] == 400
    assert listener.got == []


def test_an_unknown_provider_has_no_route(listener):
    assert forgejo_post(listener, "push", path="/api/hooks/gitea")[0] == 404 and listener.got == []


# ---- the hook of a Forgejo repository
class ForgejoHooks:
    """Forgejo's `/repos/acme/demo/hooks` as the sandbox answered: the secret is never returned, the events asked for come back widened
    (`issues` brings `issue_assign`, ...), `push` is always among them."""

    def __init__(self):
        self.rows, self.calls = [], []

    def __call__(self, method, url, headers, body):
        path = url.removeprefix(API).split("?")[0]
        data = json.loads(body) if body else None
        self.calls.append((method, path, data))
        if path == "/repos/acme/demo/hooks" and method == "GET":
            return 200, {}, json.dumps(self.rows).encode()
        if path == "/repos/acme/demo/hooks" and method == "POST":
            row = {**RECORDED_HOOKS[1]["body"], "id": len(self.rows) + 1, "url": data["config"]["url"], "branch_filter": data.get("branch_filter", ""),
                   "config": {k: v for k, v in data["config"].items() if k != "secret"}, "active": data["active"], "events": self.widen(data["events"])}
            self.rows.append(row)
            return 201, {}, json.dumps(row).encode()
        if method in ("PATCH", "DELETE") and path.startswith("/repos/acme/demo/hooks/"):
            row = next(r for r in self.rows if r["id"] == int(path.rsplit("/", 1)[1]))
            if method == "DELETE":
                self.rows.remove(row)
                return 204, {}, b""
            row.update({"active": data["active"], "events": self.widen(data["events"]), "branch_filter": data.get("branch_filter", ""),
                        "config": {k: v for k, v in data["config"].items() if k != "secret"}, "url": data["config"]["url"]})
            return 200, {}, json.dumps(row).encode()
        return 404, {}, b'{"message": "no"}'

    @staticmethod
    def widen(events):
        every = RECORDED_HOOKS[1]["body"]["events"]
        wanted = set(events) | {"push"}
        for one in events:
            wanted |= {name for name in every if name.startswith(one.split("_")[0] + "_") and name.rsplit("_", 1)[-1] in ("assign", "label", "milestone")}
        return [name for name in every if name in wanted]


@pytest.fixture
def forgejo_host():
    from vataga.adapters.github.issues_transport import Transport
    fake = ForgejoHooks()
    fake.http = Transport(lambda: "t0ken", fake)
    return fake


def test_the_forgejo_hook_body_is_a_forgejo_hook_to_the_url_with_the_secret_and_every_branch():
    body = webhooks.PROVIDERS["forgejo"].hook_body(FORGEJO_URL, SECRET, ("push", "issues"))
    assert body == {"type": "forgejo", "active": True, "events": ["push", "issues"], "branch_filter": "*",
                    "config": {"url": FORGEJO_URL, "content_type": "json", "secret": SECRET}}
    assert webhooks.PROVIDERS["forgejo"].hooks_path("acme/demo") == "/repos/acme/demo/hooks"


def test_forgejo_on_creates_one_hook_and_a_second_on_changes_nothing(forgejo_host):
    assert webhooks.on(forgejo_host.http, "acme/demo", FORGEJO_URL, SECRET, "forgejo") == "created"
    assert len(forgejo_host.rows) == 1
    forgejo_host.calls.clear()
    assert webhooks.on(forgejo_host.http, "acme/demo", FORGEJO_URL, SECRET, "forgejo") == "unchanged"
    assert [c for c in forgejo_host.calls if c[0] != "GET"] == []      # Forgejo widened the events: that is no difference


def test_forgejo_on_brings_a_hook_that_lacks_an_event_up_to_date_without_dropping_its_branch_filter(forgejo_host):
    webhooks.on(forgejo_host.http, "acme/demo", FORGEJO_URL, SECRET, "forgejo")
    forgejo_host.rows[0]["events"] = ["issues"]
    assert webhooks.on(forgejo_host.http, "acme/demo", FORGEJO_URL, SECRET, "forgejo") == "updated"
    assert "pull_request_sync" in forgejo_host.rows[0]["events"] and forgejo_host.rows[0]["branch_filter"] == "*" and len(forgejo_host.rows) == 1


def test_forgejo_off_and_status(forgejo_host):
    assert webhooks.status(forgejo_host.http, "acme/demo", FORGEJO_URL, "forgejo") is None
    webhooks.on(forgejo_host.http, "acme/demo", FORGEJO_URL, SECRET, "forgejo")
    shown = webhooks.status(forgejo_host.http, "acme/demo", FORGEJO_URL, "forgejo")
    assert shown["id"] == 1 and shown["active"] and shown["current"] and shown["url"] == FORGEJO_URL
    assert webhooks.off(forgejo_host.http, "acme/demo", FORGEJO_URL, "forgejo") == "removed"
    assert forgejo_host.rows == [] and webhooks.off(forgejo_host.http, "acme/demo", FORGEJO_URL, "forgejo") == "absent"


def test_other_hooks_of_a_forgejo_repository_are_left_alone(forgejo_host):
    forgejo_host.rows = [{"id": n, "active": True, "events": ["push"], "config": {"url": f"https://x.example/{n}"}} for n in range(1, 4)]
    webhooks.on(forgejo_host.http, "acme/demo", FORGEJO_URL, SECRET, "forgejo")
    assert len(forgejo_host.rows) == 4


@pytest.fixture
def forgejo_cli(machine, monkeypatch, capsys):  # noqa: F811
    machine.engine_file.write_text(f'[skills]\nadapter = "none"\n[web]\napi_url = "https://box.ts.net:8443"\n[webhooks]\nsecret_file = "{machine.root / "hook.secret"}"\n'
                                   f'[api]\ntoken_file = "{machine.root / "api.token"}"\n[repositories.{REPOSITORY}]\nengine = "new"\n'
                                   f'tracker = "forgejo:acme/demo"\ncode_host = "forgejo"\nhost_url = "https://forgejo.example"\n')
    host = ForgejoHooks()
    from vataga.adapters.github.issues_transport import Transport
    monkeypatch.setattr(webhooks, "connect", lambda loaded, repository: Transport(lambda: "t0ken", host))
    machine.hooks = host
    return machine


def test_the_command_on_for_a_forgejo_repository_creates_one_forgejo_hook_and_sets_its_setting(forgejo_cli, capsys):
    assert run_cli(forgejo_cli, "on", REPOSITORY) == 0
    [row] = forgejo_cli.hooks.rows
    assert row["url"] == FORGEJO_URL and row["type"] == "forgejo"
    assert settings.load(REPOSITORY, forgejo_cli.machine, shipped=shipped.DIR).repository_value(REPOSITORY, "webhooks.forgejo") is True
    assert settings.load(REPOSITORY, forgejo_cli.machine, shipped=shipped.DIR).repository_value(REPOSITORY, "webhooks.github") is False
    writes = len([c for c in forgejo_cli.hooks.calls if c[0] != "GET"])
    assert run_cli(forgejo_cli, "on", REPOSITORY) == 0
    assert len(forgejo_cli.hooks.rows) == 1 and len([c for c in forgejo_cli.hooks.calls if c[0] != "GET"]) == writes      # a second `on` changes nothing
    assert run_cli(forgejo_cli, "status", REPOSITORY) == 0 and "active" in capsys.readouterr().out
    assert run_cli(forgejo_cli, "off", REPOSITORY) == 0 and forgejo_cli.hooks.rows == []
    assert settings.load(REPOSITORY, forgejo_cli.machine, shipped=shipped.DIR).repository_value(REPOSITORY, "webhooks.forgejo") is False


def test_the_command_for_a_repository_whose_host_has_no_webhooks_is_refused(forgejo_cli, capsys):
    forgejo_cli.engine_file.write_text(forgejo_cli.engine_file.read_text().replace('code_host = "forgejo"', 'code_host = "process:thing"'))
    forgejo_cli.engine_file.write_text(forgejo_cli.engine_file.read_text() + "[adapters.thing]\ncommand = [\"thing\"]\n")
    assert run_cli(forgejo_cli, "on", REPOSITORY) == 1
    assert forgejo_cli.hooks.rows == [] and "webhook" in capsys.readouterr().err


def test_the_webhook_settings_of_forgejo_have_their_shipped_value(machine):  # noqa: F811
    loaded = settings.load(REPOSITORY, machine.machine, shipped=shipped.DIR)
    assert loaded.repository_value(REPOSITORY, "webhooks.forgejo") is False


def test_with_a_forgejo_webhook_on_the_repository_is_polled_at_the_webhook_interval(machine):  # noqa: F811
    found = forgejo_world(machine, f'[repositories.{REPOSITORY}.webhooks]\nforgejo = true\n[daemon]\npoll_interval = 60\nwebhook_poll_interval = 1800\nsafety_interval = 100000000\n')
    poll_counter(found)
    for _ in range(40):
        found.tick()
        machine.time += 60
    assert len(found.polls) == 2


def test_the_github_setting_does_not_slow_the_polls_of_a_forgejo_repository(machine):  # noqa: F811
    found = forgejo_world(machine, f'[repositories.{REPOSITORY}.webhooks]\ngithub = true\n[daemon]\npoll_interval = 60\nwebhook_poll_interval = 1800\nsafety_interval = 100000000\n')
    poll_counter(found)
    for _ in range(40):
        found.tick()
        machine.time += 60
    assert len(found.polls) > 10
