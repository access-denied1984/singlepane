"""The claims file (C2, C3): `vataga/engine/stands.py`."""
import json
import multiprocessing

import pytest

from vataga.engine import stands

OWNER = ("owner/app", "owner/app#12", 0)
OTHER = ("owner/app", "owner/app#13", 0)
CTX = {"app": {"folder": "/wt/app-12", "head": "abc", "branch": "task/12", "ref": "owner/app#12",
               "checkout": "/app", "down": "scripts/stand.sh down"}}


def take(folder, owner=OWNER, wanted=None, ctx=CTX):
    return stands.take(folder, wanted or {"app": 1}, owner, ctx, 100.0)


def claim_row(stand, slot, ref, state="held"):
    return {"stand": stand, "slot": slot, "repository": "owner/app", "ref": ref, "round": 0, "state": state,
            "up": None, "down": None, "context": {}, "at": 1.0}


def seed(folder, *claims):
    (folder / "stands.json").write_text(json.dumps({"version": 1, "claims": list(claims), "waiters": [], "notices": []}))


def test_take_lowest_free_slot(tmp_path):
    seed(tmp_path, claim_row("app", 1, "owner/app#99"))
    got = take(tmp_path, OWNER, {"app": 2})
    assert [(c.slot, c.state) for c in got] == [(2, "starting")]


def test_take_lowest_slot_skips_only_taken(tmp_path):
    seed(tmp_path, claim_row("app", 2, "owner/app#99"))
    assert [c.slot for c in take(tmp_path, OWNER, {"app": 3})] == [1]


def test_take_full_stand_is_none(tmp_path):
    take(tmp_path, OTHER)
    assert take(tmp_path, OWNER) is None


def test_take_all_or_nothing(tmp_path):
    take(tmp_path, OTHER, {"db": 1}, {})
    assert stands.take(tmp_path, {"app": 1, "db": 1}, OWNER, CTX, 1.0) is None
    assert stands.claims_of(tmp_path, OWNER) == []
    assert [c.stand for c in stands.read(tmp_path)] == ["db"]


def test_take_again_same_owner_returns_existing(tmp_path):
    first = take(tmp_path)
    assert take(tmp_path) == first
    stands.update(tmp_path, "app", 1, state="held")
    held = take(tmp_path)
    assert [(c.slot, c.state) for c in held] == [(1, "held")]
    assert len(stands.read(tmp_path)) == 1


def test_take_with_own_claim_stopping_is_none(tmp_path):
    take(tmp_path)
    stands.update(tmp_path, "app", 1, state="stopping")
    assert take(tmp_path) is None
    stands.update(tmp_path, "app", 1, state="dirty")
    assert take(tmp_path) is None


def test_context_recorded(tmp_path):
    got = take(tmp_path)
    assert got[0].context == CTX["app"]
    assert got[0].at == 100.0
    assert (got[0].repository, got[0].ref, got[0].round) == OWNER
    assert (got[0].up, got[0].down) == (None, None)
    assert stands.holder(tmp_path, "app") == "owner/app#12"
    assert stands.holder(tmp_path, "db") is None


def test_dirty_slot_not_free(tmp_path):
    take(tmp_path)
    stands.update(tmp_path, "app", 1, state="dirty")
    assert take(tmp_path, OTHER) is None


def test_unparsable_file_raises(tmp_path):
    path = tmp_path / "stands.json"
    path.write_text("garbage{")
    for call in (lambda: stands.read(tmp_path), lambda: take(tmp_path),
                 lambda: stands.add_waiter(tmp_path, "app", "r", "x")):
        with pytest.raises(stands.StandsError):
            call()
    assert path.read_text() == "garbage{"


def test_missing_file_is_empty(tmp_path):
    assert stands.read(tmp_path) == []


def test_waiters_taken_once(tmp_path):
    stands.add_waiter(tmp_path, "app", "owner/app", "owner/app#13")
    stands.add_waiter(tmp_path, "app", "owner/app", "owner/app#13")
    stands.add_waiter(tmp_path, "db", "owner/app", "owner/app#14")
    assert stands.take_waiters(tmp_path, "app") == [("owner/app", "owner/app#13")]
    assert stands.take_waiters(tmp_path, "app") == []
    assert stands.take_waiters(tmp_path, "db") == [("owner/app", "owner/app#14")]


def test_release_removes_only_that_claim(tmp_path):
    seed(tmp_path, claim_row("app", 1, "owner/app#1"), claim_row("app", 2, "owner/app#2"))
    stands.release(tmp_path, "app", 1)
    assert [(c.ref, c.slot) for c in stands.read(tmp_path)] == [("owner/app#2", 2)]


def test_launch_checks_state(tmp_path):
    take(tmp_path)
    seen = []
    handle = stands.launch(tmp_path, "app", 1, "up", seen.append)
    assert handle and seen == [handle]
    assert stands.read(tmp_path)[0].up == handle
    assert stands.launch(tmp_path, "app", 1, "down", seen.append) is None
    stands.update(tmp_path, "app", 1, state="stopping")
    assert stands.launch(tmp_path, "app", 1, "up", seen.append) is None
    down = stands.launch(tmp_path, "app", 1, "down", seen.append)
    assert down and stands.read(tmp_path)[0].down == down and len(seen) == 2
    assert stands.launch(tmp_path, "app", 9, "up", seen.append) is None


def test_launch_start_failure_leaves_no_handle(tmp_path):
    take(tmp_path)

    def boom(handle):
        raise OSError("no")

    with pytest.raises(OSError):
        stands.launch(tmp_path, "app", 1, "up", boom)
    assert stands.read(tmp_path)[0].up is None


def _hammer(folder, name, count, errors):
    owner = ("o/x", f"o/x#{name}", 0)
    for _ in range(count):
        got = stands.take(folder, {"app": 1}, owner, {}, 1.0)
        if got is not None:
            claims = [c for c in stands.read(folder) if c.stand == "app" and c.slot == 1]
            if len(claims) != 1 or claims[0].ref != owner[1]:
                errors.append("shared")
            stands.release(folder, "app", 1)


def test_take_is_atomic_across_processes(tmp_path):
    errors = multiprocessing.Manager().list()
    procs = [multiprocessing.Process(target=_hammer, args=(tmp_path, n, 50, errors)) for n in ("1", "2")]
    [p.start() for p in procs]
    [p.join(60) for p in procs]
    assert [p.exitcode for p in procs] == [0, 0]
    assert list(errors) == []
    assert stands.read(tmp_path) == []
