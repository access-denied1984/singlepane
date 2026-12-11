"""The hub store (C4): `vataga/engine/fleet/store.py`."""
import base64
import hashlib
import multiprocessing
import os
from datetime import datetime, timedelta, timezone

import pytest

from vataga.engine.fleet import store

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def machine(name="beta", token="secret-token"):
    return store.Machine(name, hashlib.sha256(token.encode()).hexdigest(), "2030-01-01T00:00:00+00:00", None)


def test_machine_round_trip(tmp_path):
    row = store.Machine("beta", "ab", "t0", "t1", version="1", slots_free=2, slots_total=3,
                        capabilities={"agents": ["claude"]}, poll_sent_at="t2")
    store.save_machine(tmp_path, row)
    assert store.machines(tmp_path) == {"beta": row}
    assert store.remove_machine(tmp_path, "beta") is True
    assert store.remove_machine(tmp_path, "beta") is False
    assert store.machines(tmp_path) == {}


def test_by_token_matches_hash_only(tmp_path):
    store.save_machine(tmp_path, machine("beta", "secret-token"))
    assert store.by_token(tmp_path, "secret-token").name == "beta"
    assert store.by_token(tmp_path, "other") is None
    assert store.by_token(tmp_path, "") is None
    for path in (tmp_path / "fleet").iterdir():
        assert b"secret-token" not in path.read_bytes()


def test_grant_other_machine_raises(tmp_path):
    store.grant(tmp_path, "owner/app#1", "alpha", (1, "alpha"))
    with pytest.raises(store.LeaseTaken):
        store.grant(tmp_path, "owner/app#1", "beta", (1, "alpha"))
    assert store.leases(tmp_path)["owner/app#1"].machine == "alpha"


def test_grant_same_machine_idempotent(tmp_path):
    first = store.grant(tmp_path, "owner/app#1", "alpha", (1, "alpha"))
    assert store.grant(tmp_path, "owner/app#1", "alpha", (1, "alpha")) == first
    assert first.term == (1, "alpha")
    assert store.leases(tmp_path)["owner/app#1"].term == (1, "alpha")


def test_renew_only_listed(tmp_path):
    store.grant(tmp_path, "owner/app#1", "beta", (1, "alpha"))
    store.grant(tmp_path, "owner/app#2", "beta", (1, "alpha"))
    store.grant(tmp_path, "owner/app#3", "gamma", (1, "alpha"))
    store.renew(tmp_path, "beta", ["owner/app#1", "owner/app#3"], "LATER")
    held = store.leases(tmp_path)
    assert held["owner/app#1"].renewed == "LATER"
    assert held["owner/app#2"].renewed != "LATER"
    assert held["owner/app#3"].renewed != "LATER"      # another machine's lease is not renewed by beta


def test_set_lease_releasing(tmp_path):
    lease = store.grant(tmp_path, "owner/app#1", "alpha", (1, "alpha"))
    store.set_lease(tmp_path, store.Lease(**{**lease.__dict__, "releasing": "alpha"}))
    assert store.leases(tmp_path)["owner/app#1"].releasing == "alpha"
    assert store.drop_lease(tmp_path, "owner/app#1").releasing == "alpha"
    assert store.drop_lease(tmp_path, "owner/app#1") is None
    assert store.leases(tmp_path) == {}


def test_term(tmp_path):
    assert store.term(tmp_path) is None
    store.set_term(tmp_path, 3, "alpha", "https://hub.example")
    assert store.term(tmp_path) == (3, "alpha")


def test_code_single_use_and_expiry(tmp_path):
    code = store.make_code(tmp_path, 600, NOW)
    assert store.use_code(tmp_path, code, NOW + timedelta(seconds=10)) is True
    assert store.use_code(tmp_path, code, NOW + timedelta(seconds=11)) is False
    late = store.make_code(tmp_path, 600, NOW)
    assert store.use_code(tmp_path, late, NOW + timedelta(seconds=601)) is False
    assert store.use_code(tmp_path, late, NOW) is False       # an expired code is gone
    assert store.use_code(tmp_path, "unknown", NOW) is False
    for path in (tmp_path / "fleet").iterdir():
        assert code.encode() not in path.read_bytes()


def test_code_is_128_bits(tmp_path):
    code = store.make_code(tmp_path, 600, NOW)
    assert len(base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))) == 16
    assert store.make_code(tmp_path, 600, NOW) != code


def test_commands_pending_oldest_first_per_machine(tmp_path):
    first = store.enqueue(tmp_path, "beta", "wake", {"reference": "owner/app#1"})
    other = store.enqueue(tmp_path, "gamma", "wake", {})
    second = store.enqueue(tmp_path, "beta", "stop", {})
    assert len(first.id) == 32 and first.id != second.id
    assert [c.id for c in store.pending(tmp_path, "beta")] == [first.id, second.id]
    store.record_result(tmp_path, store.Result(first.id, "ok", {}, "t"), 10)
    assert [c.id for c in store.pending(tmp_path, "beta")] == [second.id]
    assert [c.id for c in store.pending(tmp_path, "gamma")] == [other.id]


def test_result_recorded_once(tmp_path):
    command = store.enqueue(tmp_path, "beta", "wake", {})
    kept = store.record_result(tmp_path, store.Result(command.id, "ok", {"a": 1}, "t1"), 10)
    again = store.record_result(tmp_path, store.Result(command.id, "refused", {}, "t2"), 10)
    assert again == kept
    assert store.result_of(tmp_path, command.id).outcome == "ok"
    assert store.result_of(tmp_path, "missing") is None


def test_results_cut_to_keep(tmp_path):
    for number in range(15):
        store.record_result(tmp_path, store.Result(f"id{number}", "ok", {}, "t"), 10)
    assert store.result_of(tmp_path, "id0") is None
    assert store.result_of(tmp_path, "id4") is None
    assert store.result_of(tmp_path, "id5").id == "id5"
    assert store.result_of(tmp_path, "id14").id == "id14"


def test_atomic_write_keeps_old_on_crash(tmp_path, monkeypatch):
    store.save_machine(tmp_path, machine("beta"))
    before = (tmp_path / "fleet" / "machines.json").read_bytes()

    def crash(*args):
        raise OSError("crash")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        store.save_machine(tmp_path, machine("gamma"))
    monkeypatch.undo()
    assert (tmp_path / "fleet" / "machines.json").read_bytes() == before
    assert sorted(p.name for p in (tmp_path / "fleet").iterdir()) == [".lock", "machines.json"]
    assert list(store.machines(tmp_path)) == ["beta"]


def grab(state, name, queue):
    try:
        store.grant(state, "owner/app#1", name, (1, "alpha"))
        queue.put((name, True))
    except store.LeaseTaken:
        queue.put((name, False))


def test_concurrent_grants_one_wins(tmp_path):
    context = multiprocessing.get_context("fork")
    queue = context.Queue()
    names = [f"m{number}" for number in range(8)]
    workers = [context.Process(target=grab, args=(tmp_path, name, queue)) for name in names]
    for worker in workers:
        worker.start()
    answers = [queue.get(timeout=30) for _ in names]
    for worker in workers:
        worker.join()
    winners = [name for name, won in answers if won]
    assert len(winners) == 1
    assert store.leases(tmp_path)["owner/app#1"].machine == winners[0]
