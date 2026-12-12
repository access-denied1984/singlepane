"""The runner (H7): the poll thread against a fake hub speaking C5, the commands, the keys and the cut-off rule (C9)."""
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.engine.test_daemon import Held, Machine
from vataga.engine import daemon as daemon_
from vataga.engine.agent import RUNNING
from vataga.engine.fleet import clock, keys, runner as runner_
from vataga.engine.fleet.ports import Here, Hold
from vataga.engine.journal import Journal

REPOSITORY = "owner/app"
TOKEN = "secret-token-value"
BASE = ('skills.adapter = "none"\n' f'repositories."{REPOSITORY}".tracker = "github:owner/app"\n'
        f'repositories."{REPOSITORY}".machines = ["alpha", "beta"]\n')      # what the hub sends; the engine switch of a repository is the runner's own


class FakeHub:
    """`ThreadingHTTPServer` answering C5 polls: `commands` are given out once, `status` other than 200 is answered as it is."""

    def __init__(self):
        self.polls, self.commands, self.status, self.keys, self.term = [], [], 200, {"": BASE}, [3, "alpha"]
        self.times = []
        self.delay = 0.05
        self.delay_all = False
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                hub.polls.append((dict(self.headers), body))
                hub.times.append(time.monotonic())
                if hub.status != 200:
                    self.send_response(hub.status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                commands, hub.commands = hub.commands, []
                if hub.delay_all or (not commands and body.get("wait")):
                    time.sleep(hub.delay)
                found = {"term": hub.term, "hub_url": hub.url, "hub_commit": "c0", "commands": commands, "keys": hub.keys,
                         "keys_sha": keys.sha(hub.keys), "tokens": [], "acks": {"journal": {}, "readings": None}, "ledger": {}}
                data = json.dumps(found).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hub():
    found = FakeHub()
    yield found
    found.close()


class World:
    def __init__(self, root, hub, fleet_text=BASE):
        self.machine = Machine(root)
        self.hub, self.logs, self.started = hub, [], []
        self.machine.engine_file.write_text(f'[machine]\nname = "beta"\n[hub]\nurl = "{hub.url}"\npoll_wait = 1\nretry_wait = 1\n'
                                            '[queue]\nparallel = 1\n'
                                            f'[repositories."{REPOSITORY}"]\nengine = "new"\n')
        (root / "fleet.toml").write_text(fleet_text)
        (root / "hub-token").write_text(TOKEN + "\n")
        self.pool = Held()

    def daemon(self):
        found = daemon_.Daemon(self.machine.machine, state=self.machine.state, connect=self.machine.connect, step=self.machine.step,
                               pool=self.pool, clock=lambda: self.machine.time, now=lambda: self.machine.clock_now, log=self.logs.append)
        self.started.append(found)
        return found

    def stop(self):
        for found in self.started:
            found.fleet.stop()


@pytest.fixture
def world(tmp_path, monkeypatch, hub):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    found = World(tmp_path, hub)
    yield found
    found.stop()


def until(daemon, check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        daemon.tick()
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("not reached in time")


def ref_of(daemon, text=f"{REPOSITORY}#1"):
    return runner_.parse(daemon, text)


def lease(world, daemon, number=1):
    world.machine.tracker.add(number)
    reference = f"{REPOSITORY}#{number}"
    daemon.fleet.lease(reference)
    daemon.add(ref_of(daemon, reference), "leased")
    return reference


class Clock:
    def __init__(self, at=1000.0):
        self.at = at

    def __call__(self):
        return self.at


@pytest.fixture
def ticking(monkeypatch):
    found = Clock()
    monkeypatch.setattr(clock, "elapsed", found)
    return found


def test_runner_discovers_and_notifies_nothing(world):
    daemon = world.daemon()
    fleet = daemon.fleet
    assert isinstance(fleet, runner_.Runner)
    assert not fleet.discovers(REPOSITORY) and not fleet.notifies()
    assert fleet.here(f"{REPOSITORY}#1") and fleet.root_of(f"{REPOSITORY}#1") is None
    assert fleet.place(daemon, f"{REPOSITORY}#1", False) == Hold("no lease")


def test_heartbeat_capabilities(world, hub):
    daemon = world.daemon()
    daemon.fleet.start(daemon)
    until(daemon, lambda: hub.polls)
    headers, body = hub.polls[0]
    assert headers["Authorization"] == f"Machine {TOKEN}"
    assert body["machine"] == "beta" and body["sent_at"] and body["wait"] is False
    assert (body["slots_free"], body["slots_total"], body["leases"], body["begun"]) == (1, 1, [], [])
    assert body["capabilities"]["repositories"] == [REPOSITORY] and "claude" in body["capabilities"]["agents"]
    assert {"version", "commit", "api_url", "listen_url", "running", "results"} <= set(body)


def test_cut_off_from_clock_after_sleep(world, ticking):
    daemon = world.daemon()
    reference = lease(world, daemon)
    fleet = daemon.fleet
    assert fleet.place(daemon, reference, True) == Hold("hub unreachable")      # no poll yet: cut off
    fleet.sent = ticking.at
    assert fleet.place(daemon, reference, True) == Here()
    ticking.at += daemon.value("hub.lease_ttl")
    assert fleet.place(daemon, reference, True) == Here()
    ticking.at += 1                                                             # one sleep, far past the ttl, at once
    assert fleet.place(daemon, reference, True) == Hold("hub unreachable")


def test_wall_clock_jump_changes_nothing(world, ticking, monkeypatch):
    daemon = world.daemon()
    reference = lease(world, daemon)
    daemon.fleet.sent = ticking.at
    monkeypatch.setattr(time, "time", lambda: 10 ** 10)
    world.machine.time += 10 ** 7
    assert daemon.fleet.place(daemon, reference, True) == Here()


def test_shared_finishes_step_then_holds(world, ticking):
    daemon = world.daemon()
    reference = lease(world, daemon)
    daemon.fleet.sent = ticking.at
    daemon.tick()
    assert reference in daemon.busy
    ticking.at += 10 ** 4                                   # cut off while the step runs
    daemon.tick()
    assert reference in daemon.busy and world.machine.agent.stops == []        # a running step is never stopped
    world.pool.release()
    daemon.harvest()
    world.machine.finish(1)
    assert world.machine.calls == [1]
    daemon.wake(reference, "again")
    daemon.tick()
    assert world.machine.calls == [1] and daemon.fleet_waits[reference] == "hub unreachable"


def test_exclusive_goes_on_cut_off(tmp_path, monkeypatch, hub, ticking):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    found = World(tmp_path, hub, BASE.replace('["alpha", "beta"]', '["beta"]'))
    daemon = found.daemon()
    reference = lease(found, daemon)
    assert daemon.fleet.place(daemon, reference, True) == Here()
    daemon.tick()
    found.pool.release()
    assert found.machine.calls == [1]


def test_keys_written_on_new_sha_and_daemon_reloads(world, hub):
    daemon = world.daemon()
    assert daemon.value("queue.mode") == "always"
    hub.keys = {"": BASE + 'queue.mode = "pause"\n'}
    daemon.fleet.start(daemon)
    until(daemon, lambda: daemon.value("queue.mode") == "pause")
    assert (world.machine.root / "fleet.toml").read_text() == hub.keys[""]


def test_repository_key_file_removed_when_not_sent(world, hub):
    daemon = world.daemon()
    fleet = daemon.fleet
    sent = {"": BASE, REPOSITORY: f'repositories."{REPOSITORY}".merge_without_owner = true\n'}
    file = world.machine.root / "fleet" / f"{REPOSITORY}.toml"
    fleet.answers.put(("answer", {"keys": sent, "keys_sha": keys.sha(sent)}))
    daemon.tick()
    assert file.read_text() == sent[REPOSITORY]
    fleet.answers.put(("answer", {"keys": {"": BASE}, "keys_sha": keys.sha({"": BASE})}))
    daemon.tick()
    assert not file.exists()


def command(kind, **args):
    return {"id": f"id-{kind}-{len(args)}-{args.get('reference', '')}", "machine": "beta", "kind": kind, "args": args, "at": ""}


def test_start_adds_and_wakes(world, hub):
    daemon = world.daemon()
    world.machine.tracker.add(1)
    hub.commands = [command("start", reference=f"{REPOSITORY}#1", term=[3, "alpha"])]
    daemon.fleet.start(daemon)
    until(daemon, lambda: len(hub.polls) > 1 and hub.polls[-1][1]["results"])
    sent = hub.polls[-1][1]
    assert sent["results"] == [{"id": hub.polls[-1][1]["results"][0]["id"], "outcome": "ok", "detail": {}}]
    assert f"{REPOSITORY}#1" in daemon.known and f"{REPOSITORY}#1" in daemon.fleet.leases
    assert sent["wait"] is False
    again = world.daemon()          # the lease survives a restart and comes back without a second start
    assert again.fleet.leases == {f"{REPOSITORY}#1"}
    again.fleet.start(again)
    assert f"{REPOSITORY}#1" in again.known


@pytest.mark.parametrize("take", ["order", "status"])
def test_start_dispatches_leased_first_step_after_cutoff_clears(world, ticking, take):
    fleet_text = BASE + f'queue.take = "{take}"\n'
    (world.machine.root / "fleet.toml").write_text(fleet_text)
    daemon = world.daemon()
    reference = f"{REPOSITORY}#1"
    world.machine.tracker.add(1)
    answer = {"commands": [command("start", reference=reference, term=[3, "alpha"])]}
    daemon.fleet.answers.put(("answer", (answer, ticking.at - daemon.value("hub.lease_ttl") - 1)))
    daemon.tick()
    assert reference in daemon.fleet.leases
    assert daemon.fleet.results[0]["outcome"] == "ok"
    assert daemon.fleet_waits[reference] == "hub unreachable"
    assert not world.pool.waiting

    daemon.fleet.answers.put(("answer", ({}, ticking.at)))
    daemon.tick()
    world.pool.release()
    assert world.machine.refs == [reference]
    assert any(entry.get("started") == "worker" for entry in Journal(REPOSITORY, 1, world.machine.state).read())


def test_start_refused_for_a_repository_not_served(world):
    daemon = world.daemon()
    assert daemon.fleet.leases == set()
    daemon.fleet.answers.put(("answer", {"commands": [command("start", reference="other#1", term=[3, "alpha"])]}))
    daemon.tick()
    assert daemon.fleet.results[0]["outcome"] == "refused" and "other#1" not in daemon.fleet.leases


def test_release_ok_after_processes_gone(world, hub):
    daemon = world.daemon()
    reference = lease(world, daemon)
    daemon.fleet.sent = clock.elapsed()
    daemon.tick()
    world.pool.release()
    daemon.harvest()
    journal = Journal(REPOSITORY, 1, world.machine.state)
    assert any(e.get("started") == "worker" for e in journal.read())        # an agent runs
    daemon.fleet.answers.put(("answer", {"commands": [command("release", reference=reference)]}))
    daemon.tick()
    assert daemon.fleet.results == [] and any("stopping" in e for e in journal.read())      # stop asked, not yet confirmed
    for _ in range(10):
        world.pool.release()
        daemon.harvest()
        daemon.tick()
        if daemon.fleet.results:
            break
    assert world.machine.agent.stops and daemon.fleet.results[0]["outcome"] == "ok"
    assert journal.read()[-1] == {"action": "released", "source": "engine"} or any(e.get("action") == "released" for e in journal.read())
    assert reference not in daemon.fleet.leases and reference not in daemon.known


def test_unknown_command_result(world):
    daemon = world.daemon()
    daemon.fleet.answers.put(("answer", {"commands": [command("frobnicate")]}))
    daemon.tick()
    assert daemon.fleet.results == [{"id": "id-frobnicate-0-", "outcome": "unknown command", "detail": {}}]


def test_poll_failure_waits_retry_wait(world, hub, monkeypatch):
    hub.status = 500
    daemon = world.daemon()
    fleet = daemon.fleet
    waits = []

    class Recorder(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            time.sleep(0.01)
            return False
    fleet.stopping = Recorder()
    fleet.start(daemon)
    end = time.monotonic() + 5
    while len(waits) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    fleet.stopping.set()
    assert waits[:2] == [daemon.value("hub.retry_wait")] * 2
    assert any("the hub's answer failed" in text for text in world.logs)


def test_revoked_writes_notice_once(world, hub):
    hub.status = 401
    daemon = world.daemon()
    daemon.fleet.start(daemon)
    notices = Journal(REPOSITORY, 0, world.machine.state)
    until(daemon, lambda: notices.read())
    for _ in range(3):
        daemon.tick()
    asked = [e for e in notices.read() if e.get("asked")]
    assert len(asked) == 1 and asked[0]["asked"] == "this hub refused the machine" and asked[0]["reason"] == hub.url
    assert asked[0]["options"] == {} and asked[0]["head"] is None and asked[0]["source"] == "daemon"
    count = len(hub.polls)
    time.sleep(0.2)
    assert len(hub.polls) == count      # the poll stopped
    assert daemon.fleet.cut_off(daemon.loaded)


def test_handlers_run_in_tick_before_dispatch(world, monkeypatch):
    daemon = world.daemon()
    order = []
    monkeypatch.setitem(runner_.HANDLERS, "wake", lambda found, args: order.append("handler") or ("ok", {}))
    real = daemon.dispatch
    monkeypatch.setattr(daemon, "dispatch", lambda: order.append("dispatch") or real())
    daemon.fleet.answers.put(("answer", {"commands": [command("wake", reference="x#1")]}))
    daemon.tick()
    assert order[:2] == ["handler", "dispatch"]


def test_token_never_logged(world, hub):
    daemon = world.daemon()
    fleet = daemon.fleet
    assert TOKEN not in fleet.clean(RuntimeError(f"refused {TOKEN} at the hub"))
    hub.status = 500
    fleet.start(daemon)
    until(daemon, lambda: any("failed" in text for text in world.logs))
    hub.status = 401
    until(daemon, lambda: fleet.revoked)
    until(daemon, lambda: Journal(REPOSITORY, 0, world.machine.state).read())
    assert not any(TOKEN in text for text in world.logs)
    assert TOKEN not in json.dumps(Journal(REPOSITORY, 0, world.machine.state).read())


def test_poll_answer_does_not_clear_cutoff_before_tick(world, ticking):
    daemon = world.daemon()
    reference = lease(world, daemon)
    fleet = daemon.fleet
    fleet.publish(daemon)
    answer = fleet.exchange()
    assert fleet.place(daemon, reference, True) == Hold("hub unreachable")
    fleet.answers.put(("answer", answer))
    daemon.tick()
    assert fleet.place(daemon, reference, True) == Here()


def test_delayed_poll_answer_uses_send_time(world, ticking, monkeypatch):
    daemon = world.daemon()
    reference = lease(world, daemon)
    fleet = daemon.fleet
    fleet.publish(daemon)
    real = runner_.urllib.request.urlopen

    def delayed(*args, **kwargs):
        response = real(*args, **kwargs)
        ticking.at += daemon.value("hub.lease_ttl") + 1
        return response

    monkeypatch.setattr(runner_.urllib.request, "urlopen", delayed)
    fleet.answers.put(("answer", fleet.exchange()))
    daemon.tick()
    assert fleet.place(daemon, reference, True) == Hold("hub unreachable")


def test_cutoff_uses_repository_fleet_layer(world):
    repository_file = world.machine.root / "fleet" / f"{REPOSITORY}.toml"
    repository_file.parent.mkdir(parents=True, exist_ok=True)
    repository_file.write_text(f'repositories."{REPOSITORY}".machines = ["alpha", "beta"]\n')
    (world.machine.root / "fleet.toml").write_text(BASE.replace(f'repositories."{REPOSITORY}".machines = ["alpha", "beta"]\n', ''))
    daemon = world.daemon()
    reference = lease(world, daemon)
    assert daemon.fleet.place(daemon, reference, True) == Hold("hub unreachable")


def test_release_waits_when_leased_task_is_not_known(world):
    daemon = world.daemon()
    reference = lease(world, daemon)
    daemon.known.pop(reference)
    daemon.woken.pop(reference, None)
    daemon.fleet.answers.put(("answer", {"commands": [command("release", reference=reference)]}))
    daemon.tick()
    assert daemon.fleet.results == []
    assert reference in daemon.fleet.leases


def test_release_records_empty_journal(world):
    daemon = world.daemon()
    reference = lease(world, daemon)
    journal = Journal(REPOSITORY, 1, world.machine.state)
    assert journal.read() == []
    daemon.fleet.answers.put(("answer", {"commands": [command("release", reference=reference)]}))
    daemon.tick()
    assert daemon.fleet.results[0]["outcome"] == "ok"
    assert journal.read()[-1]["action"] == "released"


def test_long_poll_outlasts_runner_wait_settings(world, hub):
    daemon = world.daemon()
    daemon.fleet.publish(daemon)
    hub.delay = 2.2
    answer, _ = daemon.fleet.exchange()
    assert answer["term"] == [3, "alpha"]


def test_large_hub_wait_keeps_shared_lease_alive(world, hub, ticking, monkeypatch):
    daemon = world.daemon()
    reference = lease(world, daemon)
    fleet = daemon.fleet
    original = fleet.loaded.value
    monkeypatch.setattr(fleet.loaded, "value", lambda path: {"hub.request_timeout": 1, "hub.lease_ttl": 10}.get(path, original(path)))
    hub.delay = 30  # The hub's independent poll wait exceeds both timeout and lease TTL.
    fleet.start(daemon)
    until(daemon, lambda: fleet.sent is not None, seconds=3)
    assert fleet.place(daemon, reference, True) == Here()
    first = fleet.sent
    ticking.at += 6
    until(daemon, lambda: fleet.sent != first, seconds=3)
    assert fleet.place(daemon, reference, True) == Here()
    assert hub.times[1] - hub.times[0] >= 0.5


def test_heartbeat_reports_local_checks(world, hub):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from vataga.engine import providers

    with world.machine.engine_file.open("a") as file:
        file.write('\n[providers.p2]\nkind = "local"\nurl = "http://localhost:1234"\n')
    providers.record_check(world.machine.state, "p2", "http://localhost:1234",
                           SimpleNamespace(up=True, reason="ok"), datetime(2026, 1, 1, tzinfo=timezone.utc))
    daemon = world.daemon()
    daemon.fleet.start(daemon)
    until(daemon, lambda: hub.polls)
    assert hub.polls[0][1]["capabilities"]["local"]["p2"] == {"up": True, "at": "2026-01-01T00:00:00+00:00"}


def test_silent_poll_times_out_and_retries(world, hub, monkeypatch):
    daemon = world.daemon()
    fleet = daemon.fleet
    original = fleet.loaded.value
    monkeypatch.setattr(fleet.loaded, "value", lambda path: 1 if path == "hub.request_timeout" else original(path))
    hub.delay = 4
    hub.delay_all = True
    fleet.start(daemon)
    end = time.monotonic() + 3.5
    while len(hub.polls) < 2 and time.monotonic() < end:
        time.sleep(0.02)
    assert len(hub.polls) >= 2
    assert hub.times[1] - hub.times[0] >= 2
    hub.delay = 0
    until(daemon, lambda: fleet.sent is not None)


def test_exchange_sends_journal_and_persists_ack(world, hub, monkeypatch):
    daemon = world.daemon()
    journal = Journal(REPOSITORY, 0, world.machine.state)
    journal.append({'asked': 'help'})
    fleet = daemon.fleet
    fleet.publish(daemon)
    real = runner_.urllib.request.urlopen

    def reply(*args, **kwargs):
        response = real(*args, **kwargs)
        body = json.loads(response.read())
        body['acks']['journal'] = {f'{REPOSITORY}#0': journal.path.stat().st_size}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return json.dumps(body).encode()
        return Response()

    monkeypatch.setattr(runner_.urllib.request, 'urlopen', reply)
    fleet.exchange()
    assert hub.polls[-1][1]['journal'][0]['name'] == '0'
    assert json.loads((world.machine.state / 'fleet/offsets.json').read_text()) == {f'{REPOSITORY}#0': journal.path.stat().st_size}
    fleet.exchange()
    assert hub.polls[-1][1]['journal'] == []
