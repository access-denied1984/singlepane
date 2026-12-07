"""`store.py`: the versioned `facts.json` (references, epic snapshots, listed tasks) and its upgrade from the flat first file."""
import json
import shutil
from pathlib import Path

from singlepane.engine import store

FLAT = Path(__file__).with_name("fixtures") / "facts_v1.json"      # a real facts.json of the first engine, names replaced


def put(state, text):
    path = store.path_of(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def epic(**more):
    members = {11: store.Member("open", "one", "2026-12-04T12:00:00"), 12: store.Member("closed", "two", "2026-12-04T12:00:00")}
    return store.EpicEntry(**{"id": "10", "title": "epic", "members": members, "order": (12, 11), "read_at": 5.5,
                              "first_read": "2026-12-04T12:00:00", **more})


def test_load_flat_v1(tmp_path):
    shutil.copy(FLAT, put(tmp_path, ""))
    flat = json.loads(FLAT.read_text())
    stored = store.load(tmp_path)
    assert set(stored.references) == set(flat) and len(flat) == 6
    assert stored.epics == {} and stored.tasks == {}
    with_facts = [entry for entry in stored.references.values() if entry.facts is not None]
    assert len(with_facts) == 4 and any(entry.pr is not None for entry in stored.references.values())


def test_save_load_v2_round_trip(tmp_path):
    shutil.copy(FLAT, put(tmp_path, ""))
    stored = store.load(tmp_path)
    stored = store.Stored(stored.references, {"acme/app#epic-10": epic()}, {"acme/app#1": store.Listed("kept as read", ("bug",), "", "a", "b")})
    store.save(tmp_path, stored)
    assert json.loads(store.path_of(tmp_path).read_text())["version"] == 2
    assert store.load(tmp_path) == stored


def test_bad_entry_dropped_alone(tmp_path):
    good = {"facts": None, "pr": None, "read_at": 3}
    put(tmp_path, json.dumps({"version": 2, "references": {"a#1": good, "a#2": {"facts": {"task": 5}, "read_at": "x"}},
                              "epics": {"a#e1": store.encode_epic(epic()), "a#e2": {"id": "1"}}, "tasks": {}}))
    lines = []
    stored = store.load(tmp_path, log=lines.append)
    assert list(stored.references) == ["a#1"] and list(stored.epics) == ["a#e1"]
    assert len(lines) == 2 and "a#2" in lines[0] and "a#e2" in lines[1]


def test_progress_counts_closed_and_all(tmp_path):
    assert epic().progress() == "done 1, all 2"


def test_listed_round_trip(tmp_path):
    listed = {"acme/app#1": store.Listed("t", ("bug",), "2026-11-01T10:00:00Z", "2026-12-01T00:00:00", "2026-12-02T00:00:00")}
    store.save(tmp_path, store.Stored({}, {}, listed))
    assert store.load(tmp_path).tasks == listed


def test_a_bad_listed_entry_is_dropped_alone(tmp_path):
    good = {"title": "t", "labels": ["bug"], "created": "", "first_listed": "a", "last_listed": "b"}
    put(tmp_path, json.dumps({"version": 2, "references": {}, "epics": {}, "tasks": {"a#1": good, "a#2": {"labels": 3}}}))
    lines = []
    stored = store.load(tmp_path, log=lines.append)
    assert list(stored.tasks) == ["a#1"] and len(lines) == 1
