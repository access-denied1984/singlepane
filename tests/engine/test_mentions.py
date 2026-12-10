"""The `mention` workflow (C11, C13): a comment that names me becomes one inbox entry, ended by `seen`, by a deletion or by the comment going away.

The fakes are those of test_run.py; the tracker holds the mentions.
"""
from vataga import shipped
import subprocess
from pathlib import Path

import pytest

from vataga.engine import inbox, refs, run, settings
from vataga.engine.decisions import End, Wait
from vataga.engine.journal import Journal
from vataga.engine.ports import Mention
from vataga.engine.works_on import SOURCES, WORKS_ON
from tests.engine import test_run as base
from tests.engine.test_run import REPOSITORY, label

ID = "issue-55"
URL = "https://github.com/demo/issues/3#issuecomment-55"
START = "2026-01-01T00:00:00Z"


def mention(text="@me please look", updated="2026-01-02T00:00:00Z", id=ID, author="ann"):
    return Mention(id, id.partition("-")[0], 3, author, text, URL, updated)


class Tracker(base.Tracker):
    def __init__(self, world):
        super().__init__(world)
        self.found, self.failing = {}, False

    def mentions(self, me, since):
        self.since = since
        return [m for m in self.found.values() if m.updated > since]

    def mention(self, id):
        if self.failing:
            raise RuntimeError("read failed")
        return self.found.get(id)


class Git(base.Git):
    def worktree(self, branch, folder, start, **_):
        Path(self.w.tmp / "probe").mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.w.tmp / "probe")], check=True)
        return str(self.w.tmp / "probe")

    def remove(self, branch, folder):
        self.w.removed.append((branch, folder))


def world_of(tmp_path, extra=""):
    folder = tmp_path / "machine"
    folder.mkdir()
    (folder / "engine.toml").write_text(f'[repository_defaults]\nworkflows = ["task", "mention"]\n[skills]\nadapter = "none"\n{extra}')
    loaded = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    world = base.World(tmp_path)
    world.removed = []
    agent = base.Agent(world, {"worker": [("done", {})]})
    engine = run.Engine(loaded, REPOSITORY, Tracker(world), base.Host(world), Git(world), agent, state=tmp_path / "state", choose=base.PICK)
    return world, agent, engine, refs.parse(loaded, f"{REPOSITORY}#mention-{ID}")


def journal_of(engine, ref):
    return Journal(REPOSITORY, ref.name(), engine.state)


def test_a_mention_makes_one_inbox_entry_with_author_text_and_url(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found[ID] = mention()
    assert run.step(engine, ref).decision == Wait("inbox entry")
    [item] = inbox.listing(engine.state, lambda repository: engine)
    assert (item.reference, item.step, item.options, item.workflow) == (f"{REPOSITORY}#mention-{ID}", "inbox entry", ["seen", "retry", "stop"], "mention")
    assert (item.author, item.text, item.url, item.number) == ("ann", "@me please look", URL, None)


def test_an_edited_mention_makes_no_second_entry(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found[ID] = mention()
    run.step(engine, ref)
    engine.tracker.found[ID] = mention("@me please look again", "2026-01-03T00:00:00Z")
    assert run.step(engine, ref).decision == Wait("inbox entry")
    assert len([e for e in journal_of(engine, ref).read() if "asked" in e]) == 1
    [item] = inbox.listing(engine.state, lambda repository: engine)
    assert item.text == "@me please look again"


def test_a_deleted_mention_ends_its_entry(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found[ID] = mention()
    run.step(engine, ref)
    del engine.tracker.found[ID]
    assert inbox.listing(engine.state, lambda repository: engine) == []
    assert run.step(engine, ref).decision == End("task closed")


def test_a_failed_read_changes_nothing(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found[ID] = mention()
    run.step(engine, ref)
    before = journal_of(engine, ref).read()
    engine.tracker.failing = True
    with pytest.raises(Exception, match="read failed"):
        run.step(engine, ref)
    assert journal_of(engine, ref).read() == before


def test_seen_ends_the_reference(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found[ID] = mention()
    run.step(engine, ref)
    assert inbox.answer(engine, ref, "seen").decision == End("done")
    assert inbox.listing(engine.state, lambda repository: engine) == []
    assert world.removed == []          # a mention has no worktree to remove


def test_the_source_finds_only_mentions_newer_than_the_starting_point(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found["issue-1"] = mention(id="issue-1", updated="2025-12-01T00:00:00Z")
    engine.tracker.found[ID] = mention()
    found = SOURCES["mentions"].find(engine, "mention", START)
    assert [(r.text(), version) for r, version in found] == [(f"{REPOSITORY}#mention-{ID}", "2026-01-02T00:00:00Z")]
    assert SOURCES["mentions"].yields == "mention" and engine.tracker.since == START


def test_the_fingerprint_follows_the_edit_and_the_deletion(tmp_path):
    world, agent, engine, ref = world_of(tmp_path)
    engine.tracker.found[ID] = mention()
    first = WORKS_ON["mention"].facts(engine, ref, [])
    engine.tracker.found[ID] = mention("@me again", "2026-01-03T00:00:00Z")
    second = WORKS_ON["mention"].facts(engine, ref, [])
    del engine.tracker.found[ID]
    gone = WORKS_ON["mention"].facts(engine, ref, [])
    fingerprints = [WORKS_ON["mention"].fingerprint(f) for f in (first, second, gone)]
    assert len(set(fingerprints)) == 3 and gone.closed and not first.closed


def test_a_role_added_before_inbox_entry_runs_by_settings_only(tmp_path):
    world, agent, engine, ref = world_of(tmp_path, '[workflows.mention]\nstart = "worker"\n[workflows.mention.nodes.worker]\nkind = "role"\nrole = "worker"\nnext = "inbox entry"\n')
    engine.tracker.found[ID] = mention()
    assert label(run.step(engine, ref))[0] == "worker"
    prompt = agent.started[0]["prompt"]
    assert "ann" in prompt and "@me please look" in prompt and URL in prompt
