"""Merges into one target run one at a time (`run.merge_lock`): the read of the target, the up-to-date check, the merge and the check of its
result are one span. A fake host and git record the order; two threads merge into the same target."""
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

from singlepane.engine import run

SETTINGS = {"merge_via": "host", "require_up_to_date": True, "merge_method": "merge"}


class Host:
    """A code host whose target moves on every merge; `merge` takes a moment, so an unlocked second merge reads the old target meanwhile."""

    def __init__(self):
        self.target, self.moves, self.events, self.guard = "t0", 0, [], threading.Lock()

    def pr_for_branch(self, branch): return None

    def branch_head(self, branch):
        with self.guard:
            self.events.append("branch_head")
            return self.target

    def merge(self, pr, head):
        time.sleep(0.2)
        with self.guard:
            self.events.append("merge")
            self.moves += 1
            self.merged_over, self.target = self.target, f"t{self.moves}"

    def pr(self, number):
        with self.guard:
            return SimpleNamespace(merge_commit="mc", state="merged", head="h", base="master", commits=1)

    def first_parents(self, sha, count): return [self.merged_over]


class Git:
    def contains(self, ancestor, head, fetch): return ancestor == "t0"      # a head made over the first target only


def context(tmp_path, host, git=None, **settings):
    values = {**SETTINGS, **settings}
    return SimpleNamespace(
        engine=SimpleNamespace(repository="demo", state=tmp_path), host=host, git=git or Git(), branch="feat/x", entries=[],
        facts=SimpleNamespace(base="master", head="h", pr=7, wanted=None, target="master", in_epic_branch=False, epic=None),
        source=lambda: ("local", False), journal=SimpleNamespace(append=lambda entry: None),
        loaded=SimpleNamespace(repository_value=lambda repository, key: values.get(key), value=lambda key, default=None: 1),
        works=SimpleNamespace(recheck=None))


def merge_in_threads(tmp_path, host):
    found = []
    threads = [threading.Thread(target=lambda: found.append(run.host_merge_now(context(tmp_path, host), "merge"))) for _ in range(2)]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    for thread in threads:
        thread.join(5)
    return found


def test_merges_into_one_target_are_serial(tmp_path):
    host = Host()
    merge_in_threads(tmp_path, host)
    assert host.events == ["branch_head", "merge", "branch_head"]       # the second head is read after the first merge; behind, it merges nothing


def test_second_merge_sees_the_moved_target(tmp_path):
    host = Host()
    found = merge_in_threads(tmp_path, host)
    assert sorted(done.result for done in found) == ["behind", "ok"] and host.moves == 1
    assert [done.data["old"] for done in found if done.result == "behind"] == ["t1"]


def test_merge_lock_does_not_block_branch_lock(tmp_path):
    engine = SimpleNamespace(repository="demo", state=tmp_path)
    taken = []

    def take():
        with run.merge_lock(engine, "master"):
            taken.append("merge")

    with run.branch_lock(engine, "master"):         # a branch of the same name is held: the merge lock is another lock
        thread = threading.Thread(target=take)
        thread.start()
        thread.join(2)
    assert taken == ["merge"] and not thread.is_alive()


def recording(monkeypatch):
    seen = []

    @contextmanager
    def lock(engine, target):
        seen.append(("in", target))
        yield
        seen.append(("out", target))

    monkeypatch.setattr(run, "merge_lock", lock)
    return seen


def test_merge_locally_takes_the_same_lock(tmp_path, monkeypatch):
    seen = recording(monkeypatch)

    class LocalGit:
        @contextmanager
        def integration_lock(self, wait):
            yield

        def main_checkout(self): return tmp_path

        def prepare_merge(self, *args):
            seen.append(("plan", None))
            return SimpleNamespace(outcome="behind", old="t1")

    ctx = context(tmp_path, Host(), LocalGit())
    ctx.subject = SimpleNamespace(id=7, number=7, title="calc: add power")
    ctx.loaded.repository_value = lambda repository, key: {"require_up_to_date": True, "merge_message": "merge {number}: {title}"}.get(key)
    assert run.git_merge_locally(ctx, "merge locally").result == "behind"
    assert seen == [("in", "master"), ("plan", None), ("out", "master")]


def test_host_push_merge_takes_the_same_lock(tmp_path, monkeypatch):
    seen = recording(monkeypatch)

    class PushGit:
        def branch_head(self, target, where):
            seen.append(("read", None))
            return "t1"

        def contains(self, ancestor, head, fetch): return False

    ctx = context(tmp_path, Host(), PushGit(), merge_via="push")
    assert run.host_merge_now(ctx, "merge").result == "behind"
    assert seen == [("in", "master"), ("read", None), ("out", "master")]
