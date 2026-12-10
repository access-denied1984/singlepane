"""A code host through the bridge (C3): the example adapter's host port over a local bare repository, its capabilities
(`supports`) and the settings check that refuses a workflow the host cannot serve."""
from vataga import shipped
import json
import shutil
import subprocess

import pytest

from vataga.engine import bridge, settings, trackers
from vataga.engine.adapters import github
from vataga.engine.ports import StaleHead
from tests.engine.test_bridge import EXAMPLE, Setup
from tests.engine.test_bridge import setup as _setup  # noqa: F401  the fixture

pytestmark = pytest.mark.skipif(shutil.which("node") is None or shutil.which("git") is None, reason="node and git are needed")
setup = _setup


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True).stdout.strip()


class Remote:
    """A bare repository with `main` and a branch `feat/x` one commit ahead of it, and a clone to move the branch with."""

    def __init__(self, root):
        self.bare, self.clone = root / "remote.git", root / "clone"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.clone)], check=True)
        self.commit("base")
        git(self.clone, "remote", "add", "origin", str(self.bare))
        git(self.clone, "push", "-q", "origin", "main")
        git(self.clone, "checkout", "-q", "-b", "feat/x")
        self.commit("work")
        git(self.clone, "push", "-q", "origin", "feat/x")

    def commit(self, text):
        (self.clone / "f.txt").write_text(text)
        git(self.clone, "add", "f.txt")
        git(self.clone, "commit", "-q", "-m", text)

    def move(self):
        self.commit("more work")
        git(self.clone, "push", "-q", "origin", "feat/x")
        return self.head("feat/x")

    def head(self, branch):
        return git(self.bare, "rev-parse", f"refs/heads/{branch}")


@pytest.fixture
def hosted(setup, tmp_path):
    setup.repository += 'code_host = "process:file"\n'
    setup.extra = enable("mention")
    remote = Remote(tmp_path)
    setup.more["repository"] = str(remote.bare)
    return setup, remote


def enable(*names):
    return f"[repository_defaults]\nworkflows = {json.dumps(list(names))}\n"


def host_of(setup):
    return trackers.connect_host(setup.load(), "demo")


def test_open_pr_pr_and_open_prs_read_the_same_pull_request(hosted):
    setup, remote = hosted
    host = host_of(setup)
    assert host.default_branch() == "main" and host.me() == "file"
    assert host.pr_for_branch("feat/x") is None
    opened = host.open_pr("feat/x", "main", "a title", "a body")
    assert (opened.state, opened.head, opened.base, opened.branch) == ("open", remote.head("feat/x"), "main", "feat/x")
    assert host.open_pr("feat/x", "main", "other", "other") == opened      # found before created
    assert host.pr_for_branch("feat/x") == host.pr(opened.number) == opened
    assert host.open_prs() == [opened]
    assert host.branch_head("feat/x") == opened.head and host.branch_head("nope") is None


def test_merge_moves_the_base_and_a_second_merge_at_the_same_head_is_false(hosted):
    setup, remote = hosted
    host = host_of(setup)
    pr = host.open_pr("feat/x", "main", "t", "b")
    assert host.merge(pr.number, pr.head) is True
    assert remote.head("main") == pr.head and host.pr(pr.number).state == "merged"
    assert host.merge(pr.number, pr.head) is False


def test_merge_with_a_moved_head_is_stale_head(hosted):
    setup, remote = hosted
    host = host_of(setup)
    pr = host.open_pr("feat/x", "main", "t", "b")
    remote.move()
    with pytest.raises(StaleHead):
        host.merge(pr.number, pr.head)
    assert remote.head("main") != pr.head


def test_checks_are_read_for_a_head(hosted):
    setup, remote = hosted
    host = host_of(setup)
    pr = host.open_pr("feat/x", "main", "t", "b")
    assert host.checks(pr.head) == "none"
    data = json.loads(setup.data.read_text())
    data["checks"] = {pr.head: "passed"}
    setup.data.write_text(json.dumps(data))
    assert host.checks(pr.head) == "passed"


def test_retarget_and_edit_report_whether_they_changed_something(hosted):
    setup, _ = hosted
    host = host_of(setup)
    pr = host.open_pr("feat/x", "main", "t", "b")
    assert host.edit_pr(pr.number, "b") is False and host.edit_pr(pr.number, "new") is True
    assert host.retarget(pr.number, "main") is False and host.retarget(pr.number, "dev") is True
    assert host.pr(pr.number).base == "dev"


def test_the_host_says_which_methods_it_supports(hosted):
    setup, _ = hosted
    assert "post_review" in host_of(setup).supports()
    setup.wrapper(methods="delete methods.host.post_review;")
    supported = host_of(setup).supports()
    assert "post_review" not in supported and "merge" in supported


def test_a_call_of_a_method_the_host_lacks_is_unsupported(hosted):
    setup, _ = hosted
    setup.wrapper(methods="delete methods.host.resolve;")
    host = host_of(setup)
    with pytest.raises(Exception) as caught:
        host.resolve(1, "t")
    assert caught.value.kind == "unsupported" and isinstance(caught.value, bridge.HostError)


def test_a_host_without_post_review_refuses_the_workflow_that_posts_it_naming_both(hosted):
    setup, _ = hosted
    setup.wrapper(methods="delete methods.host.post_review;")
    setup.extra = enable("pr review")
    with pytest.raises(settings.SettingsError) as caught:
        setup.load()
    assert "post_review" in str(caught.value) and "pr review" in str(caught.value)


def test_a_host_without_post_review_does_not_refuse_a_workflow_the_repository_does_not_list(hosted):
    # the shipped scheme of `pr review` is checked against the host's methods only where the repository runs it (task 32 moved it to a scheme)
    setup, _ = hosted
    setup.wrapper(methods="delete methods.host.post_review;")
    setup.load()


def test_a_host_without_threads_refuses_a_workflow_that_waits_on_needs_work(hosted):
    setup, _ = hosted
    setup.wrapper(methods="delete methods.host.threads;")
    setup.extra = enable("task")
    with pytest.raises(settings.SettingsError) as caught:
        setup.load()
    assert "threads" in str(caught.value) and "task" in str(caught.value)


def test_a_host_that_has_every_method_enables_every_shipped_workflow(hosted):
    setup, _ = hosted
    setup.extra = enable("task", "pr comments", "pr review", "mention")
    setup.load()


def test_code_host_unset_is_github_as_before(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text('[repositories.demo]\nengine = "new"\ntracker = "github:acme/demo"\n')
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    assert "github" in trackers.HOSTS
    host = trackers.connect_host(loaded, "demo")
    assert isinstance(host, github.GitHubCodeHost) and "post_review" in host.supports()


def test_an_unknown_code_host_is_named(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text('[repositories.demo]\nengine = "new"\ntracker = "github:acme/demo"\ncode_host = "nope"\n')
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    with pytest.raises(trackers.TrackerPluginError, match="nope"):
        trackers.connect_host(loaded, "demo")
