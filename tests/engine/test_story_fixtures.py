"""The story fixtures (C7) against the API schema (C5): they validate, every listed state has its story and fixture, every
schema property is shown by some fixture, and a fixture carries the hash of the schema it was written for (C5b)."""
import copy
import hashlib
import json
import re
from pathlib import Path

import jsonschema

from tests.engine.conftest import problems, schema

STORIES = Path(__file__).resolve().parents[2] / "stories"
FIXTURES = STORIES / "fixtures"


def fixtures():
    return {path: json.loads(path.read_text()) for path in sorted(FIXTURES.rglob("*.json"))}


def used_defs(node, defs):
    """The definitions the node reaches through $ref, transitively."""
    names, todo = set(), [node]
    while todo:
        one = todo.pop()
        if isinstance(one, dict):
            ref = one.get("$ref")
            if ref and ref.rsplit("/", 1)[1] not in names:
                names.add(ref.rsplit("/", 1)[1])
                todo.append(defs[ref.rsplit("/", 1)[1]])
            todo.extend(one.values())
        elif isinstance(one, list):
            todo.extend(one)
    return {name: defs[name] for name in sorted(names)}


def schema_hash(route, status, document):
    """The sha256 of the route's answer schema with the shared definitions, as canonical JSON."""
    found = {**document["routes"][route][str(status)], "$defs": used_defs(document["routes"][route][str(status)], document["$defs"])}
    return hashlib.sha256(json.dumps(found, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_story_fixtures_validate():
    assert fixtures()
    for path, fixture in fixtures().items():
        assert set(fixture) == {"route", "status", "schema", "body"}, path
        assert problems(fixture["route"], fixture["status"], fixture["body"]) == [], path


def states():
    return json.loads((STORIES / "states.json").read_text())


def test_every_state_has_story_and_fixture():
    assert set(states()["tasks"]) == {"Empty", "Running", "AgentQuestion", "NowWithoutEnded", "DoneThisWeek", "GroupedByEpic"}
    for screen, listed in states().items():
        exported = set(re.findall(r"^export const (\w+)", (STORIES / f"{screen}.stories.js").read_text(), re.M))
        for state, files in listed.items():
            assert files and state in exported, (screen, state)
            for name in files:
                assert (FIXTURES / name).is_file(), name
    assert "UnhandledRoute" in re.findall(r"^export const (\w+)", (STORIES / "tasks.stories.js").read_text(), re.M)


SPEC_STATES = {
    "tasks": {"Empty", "Running", "AgentQuestion", "NowWithoutEnded", "DoneThisWeek", "GroupedByEpic"},
    "inbox": {"QuestionWithOptions", "Empty"},
    "report": {"Week"},
    "settings": {"Groups", "RefusedValue"},
}


def test_manifest_holds_spec_states():
    for screen, wanted in SPEC_STATES.items():
        assert wanted - set(states().get(screen, {})) == set(), screen


def test_story_loads_the_fixtures_states_lists():
    for screen, listed in states().items():
        text = (STORIES / f"{screen}.stories.js").read_text()
        for state, files in listed.items():
            loaded = re.search(rf'^export const {state} = story\(("[^"]+"|\[[^\]]*\])', text, re.M)
            assert loaded, (screen, state)
            named = json.loads(loaded.group(1))     # one fixture, or the list of those a screen with several reads needs
            assert ([named] if isinstance(named, str) else named) == files, (screen, state)


def properties(node, defs, seen=()):
    """Every property path the schema defines, nested included; branches of anyOf are all taken."""
    if "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[1]
        return properties(defs[name], defs, seen + (name,)) if name not in seen else set()
    found = set()
    for branch in node.get("anyOf", []):
        found |= properties(branch, defs, seen)
    for name, one in node.get("properties", {}).items():
        found |= {name} | {f"{name}.{rest}" for rest in properties(one, defs, seen)}
    if "items" in node:
        found |= properties(node["items"], defs, seen)
    return found


def present(body):
    if isinstance(body, list):
        return set().union(*map(present, body)) if body else set()
    if isinstance(body, dict):
        return set().union(*({key} | {f"{key}.{rest}" for rest in present(value)} for key, value in body.items())) if body else set()
    return set()


def test_every_schema_property_exemplified():
    routes = {(one["route"], one["status"]) for one in fixtures().values()}
    for route, status in routes:
        defined = properties(schema()["routes"][route][str(status)], schema()["$defs"])
        shown = set().union(*(present(one["body"]) for one in fixtures().values() if (one["route"], one["status"]) == (route, status)))
        assert defined - shown == set(), route


def test_fixture_schema_hash_current():
    for path, fixture in fixtures().items():
        assert fixture["schema"] == schema_hash(fixture["route"], fixture["status"], schema()), path
    changed = copy.deepcopy(schema())
    changed["$defs"]["task"]["properties"]["number"]["type"] = ["string", "null"]
    used = [one for one in fixtures().values() if one["route"] == "GET /api/tasks"]
    assert used and all(one["schema"] != schema_hash(one["route"], one["status"], changed) for one in used)
