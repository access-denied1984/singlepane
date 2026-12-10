"""`pr review` (C11, C13): the source `PRs to review` and the facts of a PR somebody else wrote."""
from vataga import shipped
import subprocess
from pathlib import Path

from vataga.engine import ports, refs, run, settings
from vataga.engine.decisions import End, Step
from vataga.engine.works_on import SOURCES, WORKS_ON

REPOSITORY = "o/r"
HEAD = "a" * 40


def pr(number, author="bob", draft=False, requested=(), head=HEAD, head_repo=REPOSITORY, state="open"):
    return ports.Pr(number, state, head, "main", f"branch-{number}", f"https://x/pull/{number}", f"title {number}", author, draft,
                    head_repo, "2026-01-01T00:00:00Z", tuple(requested))


class Host:
    def __init__(self, prs, reviews=()):
        self.prs, self.reviews = {p.number: p for p in prs}, list(reviews)

    def me(self): return "me"
    def open_prs(self): return [p for p in self.prs.values() if p.state == "open"]
    def pr(self, number): return self.prs[number]
    def reviews_by(self, number, me): return self.reviews
    def threads(self, number): return []


class Git:
    def commit(self, branch): return "c0"
    def base_ahead(self, branch, base=None, *_): return 0
    def conflict(self, branch): return False


def engine_of(tmp_path, host, text=""):
    folder = tmp_path / "machine"
    folder.mkdir(parents=True)
    (folder / "engine.toml").write_text(text)
    loaded = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    return run.Engine(loaded, REPOSITORY, None, host, Git(), None, state=tmp_path / "state")


def found(engine):
    return [(ref.text(), version) for ref, version in SOURCES["PRs to review"].find(engine, "pr review", None)]


def test_a_colleagues_pr_is_found_as_a_review_reference(tmp_path):
    assert found(engine_of(tmp_path, Host([pr(8)]))) == [("o/r#review-8", f"2026-01-01T00:00:00Z|{HEAD}")]


def test_my_own_pr_is_not_found(tmp_path):
    assert found(engine_of(tmp_path, Host([pr(8, author="me")]))) == []


def test_a_draft_is_found_only_when_drafts_are_not_skipped(tmp_path):
    host = Host([pr(8, draft=True)])
    assert found(engine_of(tmp_path, host)) == []
    off = f'[repositories."{REPOSITORY}"]\nreview_skip_drafts = false\n'
    assert [text for text, _ in found(engine_of(tmp_path / "off", host, off))] == ["o/r#review-8"]


def test_review_authors_limits_the_authors_but_a_request_for_me_is_found(tmp_path):
    host = Host([pr(8), pr(9, requested=("me",)), pr(10, author="carol")])
    only = f'[repositories."{REPOSITORY}"]\nreview_authors = ["carol"]\n'
    assert [text for text, _ in found(engine_of(tmp_path, host, only))] == ["o/r#review-9", "o/r#review-10"]


def facts_of(engine, number=8, entries=()):
    ref = refs.parse(engine.loaded, f"{REPOSITORY}#review-{number}")
    return WORKS_ON["pr"].facts(engine, ref, list(entries))


def test_a_head_i_reviewed_by_hand_is_reviewed(tmp_path):
    host = Host([pr(8)], [{"id": "1", "commit": HEAD, "body": "", "state": "COMMENTED"}])
    assert facts_of(engine_of(tmp_path, host)).reviewed
    assert not facts_of(engine_of(tmp_path / "other", Host([pr(8, head="b" * 40)], host.reviews))).reviewed


def test_a_review_by_hand_does_not_count_when_the_setting_is_off(tmp_path):
    host = Host([pr(8)], [{"id": "1", "commit": HEAD, "body": "", "state": "APPROVED"}])
    off = f'[repositories."{REPOSITORY}"]\nreview_reviewed_by_owner_counts = false\n'
    assert not facts_of(engine_of(tmp_path, host, off)).reviewed


def test_the_owners_no_for_this_head_is_reviewed_but_not_for_another(tmp_path):
    engine = engine_of(tmp_path, Host([pr(8)]))
    no = {"step": "owner yes on review", "result": "no", "head": HEAD, "source": "owner"}
    assert facts_of(engine, entries=[no]).reviewed
    assert not facts_of(engine, entries=[{**no, "head": "b" * 40}]).reviewed
    assert not facts_of(engine, entries=[{**no, "result": "yes"}]).reviewed


def test_facts_of_a_pr_to_review(tmp_path):
    got = facts_of(engine_of(tmp_path, Host([pr(8)])))
    assert (got.task, got.pr, got.head, got.closed, got.title, got.url) == (None, 8, HEAD, False, "title 8", "https://x/pull/8")
    assert facts_of(engine_of(tmp_path / "c", Host([pr(8, state="merged")]))).closed


def test_describe_names_the_fork(tmp_path):
    engine = engine_of(tmp_path, Host([pr(8, head_repo="dave/r")]))
    text = WORKS_ON["pr"].describe(engine, facts_of(engine))
    assert "title 8" in text and "dave/r" in text
    plain = engine_of(tmp_path / "p", Host([pr(8)]))
    assert "fork" not in WORKS_ON["pr"].describe(plain, facts_of(plain))


def decisions_of(engine, facts, entries):
    return run.workflow_of(engine, refs.parse(engine.loaded, f"{REPOSITORY}#review-8")).decisions(facts, list(entries))


def test_a_reviewed_head_starts_no_round_with_starts_when_unreviewed(tmp_path):
    host = Host([pr(8)], [{"id": "1", "commit": HEAD, "body": "", "state": "COMMENTED"}])
    engine = engine_of(tmp_path, host, '[workflows."pr review"]\nstarts_when = "unreviewed"\n')
    assert decisions_of(engine, facts_of(engine), []) == [End("nothing to do")]
    off = engine_of(tmp_path / "off", host, '[workflows."pr review"]\nstarts_when = ""\n')
    assert decisions_of(off, facts_of(off), []) == [Step("review checkout")]


# ---- the workflow: review checkout -> pr reviewer -> owner yes on review -> post review

import pytest

from vataga.engine import inbox, providers
from vataga.engine.agent import FINISHED, UNKNOWN
from vataga.engine.decisions import Ask, End, Wait
from vataga.engine.inbox import AnswerError
from vataga.engine.journal import Journal

NEW = "b" * 40
DRAFT = {"event": "REQUEST_CHANGES", "body": "the loop never ends", "comments": [{"path": "a.py", "line": 3, "body": "off by one"},
                                                                                     {"path": "b.py", "line": 9, "body": "unused"}]}


class Crash(BaseException):
    """The engine process dies here."""


class World:
    def __init__(self, tmp_path, head=HEAD):
        self.tmp, self.pull, self.posted, self.reviews = tmp_path, pr(8, head=head), [], []
        self.checkouts, self.removed, self.crash_after_post = [], [], False
        self.reads, self.armed, self.moves_to = 0, None, None

    def arm(self, head, reads=1):
        """The head moves on at the read of the PR after the next `reads` ones (the step's own facts are one)."""
        self.armed, self.moves_to = self.reads + reads, head

    def move(self, head, state=None):
        from dataclasses import replace
        self.pull = replace(self.pull, head=head, state=state or self.pull.state)


class ReviewHost:
    def __init__(self, world): self.w = world
    def me(self): return "me"
    def open_prs(self): return [self.w.pull]
    def reviews_by(self, number, me): return list(self.w.reviews)
    def threads(self, number): return []

    def pr(self, number):
        self.w.reads += 1
        if self.w.armed is not None and self.w.reads > self.w.armed:
            self.w.move(self.w.moves_to)
            self.w.armed = None
        return self.w.pull

    def branch_head(self, branch): raise AssertionError("a review has no branch")

    def post_review(self, number, head, draft, marker):
        found = next((r for r in self.w.reviews if marker in r["body"]), None)
        if found:
            return found["id"]
        self.w.posted.append((number, head, draft, marker))
        self.w.reviews.append({"id": str(len(self.w.posted)), "commit": head, "body": f"{draft['body']}\n\n{marker}", "state": "COMMENTED"})
        if self.w.crash_after_post:
            raise Crash()
        return str(len(self.w.posted))


class ReviewGit:
    def __init__(self, world): self.w = world
    def commit(self, branch): return None
    def status_outside(self, folder, keep): return []
    def base_ahead(self, branch, base, *_): return 0
    def conflict(self, branch): return False

    def checkout_commit(self, fetch_ref, commit, folder):
        self.w.checkouts.append((fetch_ref, commit, folder))
        path = self.w.tmp / "wt" / folder
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        return str(path)

    def remove(self, branch, folder): self.w.removed.append((branch, folder))


class ReviewAgent:
    """`pr reviewer` answers from a script of (verdict, data); each run is finished at once."""

    def __init__(self, script):
        self.script, self.done, self.started = list(script), {}, []

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        verdict, data = self.script.pop(0)
        self.started.append({"role": role, "folder": folder, "prompt": prompt})
        self.done[handle] = {"verdict": verdict, "data": data, "session": "s"}
        return handle

    def poll(self, handle): return FINISHED if handle in self.done else UNKNOWN
    def result(self, handle): return self.done[handle]


def machine(tmp_path, text):
    folder = tmp_path / "machine"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "engine.toml").write_text('[skills]\nadapter = "none"\n' + text)
    return settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)


def build(tmp_path, script=((("draft", {"draft": DRAFT})),), text="", head=HEAD):
    world = World(tmp_path, head)
    agent = ReviewAgent(script)
    engine = run.Engine(machine(tmp_path, text), REPOSITORY, None, ReviewHost(world), ReviewGit(world), agent, state=tmp_path / "state",
                        choose=lambda role, loaded, now: providers.Pick("claude:sonnet"))
    return world, agent, engine


def ref_of(engine, number=8):
    return refs.parse(engine.loaded, f"{REPOSITORY}#review-{number}")


def go(engine, ref=None, limit=30):
    """Steps until the reference waits, asks or ends; that decision."""
    ref = ref or ref_of(engine)
    for _ in range(limit):
        decision = run.step(engine, ref).decision
        if not isinstance(decision, Step):
            return decision
    raise AssertionError("the workflow does not settle")


def entries(engine):
    return Journal(REPOSITORY, ref_of(engine).name(), engine.state).read()


def steps_of(engine):
    return [(e["step"], e["result"]) for e in entries(engine) if "step" in e]


def answer(engine, option, text=None):
    inbox.answer(engine, ref_of(engine), option, text)


def test_a_colleagues_pr_is_checked_out_detached_drafted_and_asked(tmp_path):
    world, agent, engine = build(tmp_path)
    decision = go(engine)
    assert decision == Ask("owner yes on review", {}) or decision == Wait("owner yes on review")
    assert set(world.checkouts) == {("pull/8/head", HEAD, "review-8")}
    assert [s for s, _ in steps_of(engine)] == ["review checkout", "pr reviewer"]
    assert agent.started[0]["folder"].endswith("review-8") and world.posted == []


def test_the_inbox_shows_the_drafts_event_body_and_comment_count(tmp_path):
    world, agent, engine = build(tmp_path)
    go(engine)
    item = inbox.find(engine, ref_of(engine))
    assert item.step == "owner yes on review" and "yes" in item.options and "no" in item.options
    assert "REQUEST_CHANGES" in item.output and "the loop never ends" in item.output and "2 comments" in item.output


def test_yes_posts_the_review_at_that_head_and_records_its_id(tmp_path):
    world, agent, engine = build(tmp_path)
    go(engine)
    answer(engine, "yes")
    assert go(engine).reason == "done"
    assert [(n, h, d) for n, h, d, _ in world.posted] == [(8, HEAD, DRAFT)]
    post = [e for e in entries(engine) if e.get("step") == "post review"][0]
    assert post["result"] == "ok" and post["data"]["review"] == "1" and post["head"] == HEAD
    assert world.removed == [(None, "review-8")]


def test_a_new_head_before_yes_is_refused_as_stale_and_a_new_draft_is_made(tmp_path):
    world, agent, engine = build(tmp_path, script=[("draft", {"draft": DRAFT}), ("draft", {"draft": {**DRAFT, "body": "again"}})])
    go(engine)
    world.move(NEW)
    with pytest.raises(AnswerError, match="stale: head changed"):
        answer(engine, "yes")
    assert inbox.find(engine, ref_of(engine)) is not None
    decision = go(engine)
    assert world.checkouts[-1] == ("pull/8/head", NEW, "review-8") and decision.step == "owner yes on review"
    assert "again" in inbox.find(engine, ref_of(engine)).output
    answer(engine, "yes")
    go(engine)
    assert [(h, d["body"]) for _, h, d, _ in world.posted] == [(NEW, "again")]


def test_no_ends_the_round_the_same_head_is_not_reviewed_again_a_new_head_starts_a_round(tmp_path):
    world, agent, engine = build(tmp_path, script=[("draft", {"draft": DRAFT}), ("draft", {"draft": DRAFT})])
    go(engine)
    answer(engine, "no")
    assert isinstance(go(engine), End) and len(agent.started) == 1 and world.posted == []
    world.move(NEW)
    assert go(engine).step == "owner yes on review" and len(agent.started) == 2


def test_skip_posts_nothing_and_ends(tmp_path):
    world, agent, engine = build(tmp_path, script=[("skip", {})])
    assert isinstance(go(engine), End) and world.posted == []
    assert isinstance(go(engine), End) and len(agent.started) == 1


def test_a_crash_after_an_uncertain_post_posts_no_second_review(tmp_path):
    world, agent, engine = build(tmp_path)
    go(engine)
    world.crash_after_post = True
    with pytest.raises(Crash):
        answer(engine, "yes")
    world.crash_after_post = False
    assert go(engine).reason == "done"
    assert len(world.posted) == 1
    assert [e for e in entries(engine) if e.get("step") == "post review"][-1]["data"]["review"] == "1"


def test_a_new_head_after_post_review_and_before_ended_starts_the_next_round(tmp_path):
    world, agent, engine = build(tmp_path, script=[("draft", {"draft": DRAFT}), ("draft", {"draft": DRAFT})])
    go(engine)
    answer(engine, "yes")                                  # the post is made; the round has not ended yet
    assert len(world.posted) == 1 and "ended" not in {k for e in entries(engine) for k in e}
    world.move(NEW)
    assert isinstance(go(engine), End)                     # the round ends on the head it worked on...
    assert go(engine).step == "owner yes on review"        # ...and the next step starts the round for the new one
    assert [e["again"] for e in entries(engine) if "ended" in e] == [HEAD] and len(agent.started) == 2


# The ask node and its edge are disabled and the reviewer goes on to the post (a layer changes one leaf, `disabled` removes a lower layer's entry).
NO_ASK = ('[workflows."pr review".nodes."owner yes on review"]\ndisabled = true\n[workflows."pr review".edges."owner yes on review: no"]\n'
          'disabled = true\n[workflows."pr review".nodes."pr reviewer"]\nnext = "post review"\n')


def test_without_the_ask_the_review_is_posted_without_asking(tmp_path):
    world, agent, engine = build(tmp_path, text=NO_ASK)
    assert go(engine).reason == "done"
    assert [h for _, h, _, _ in world.posted] == [HEAD]


def test_without_the_ask_a_head_change_just_before_the_post_is_stale_and_posts_nothing(tmp_path):
    world, agent, engine = build(tmp_path, text=NO_ASK, script=[("draft", {"draft": DRAFT}), ("skip", {})])
    for _ in range(3):
        run.step(engine, ref_of(engine))
    world.arm(NEW)
    run.step(engine, ref_of(engine))                       # the post: the PR is read again and has moved
    assert world.posted == [] and steps_of(engine)[-1] == ("post review", "stale")
    assert go(engine).__class__.__name__ == "End" and world.checkouts[-1][1] == NEW


def test_the_head_moving_between_yes_and_the_post_is_stale_and_goes_to_the_reviewer(tmp_path):
    world, agent, engine = build(tmp_path, script=[("draft", {"draft": DRAFT}), ("draft", {"draft": DRAFT})])
    go(engine)
    world.arm(NEW, 2)                                      # the answer's own check and the step's facts read the PR first
    answer(engine, "yes")
    assert world.posted == [] and steps_of(engine)[-1] == ("post review", "stale")
    assert go(engine).step == "owner yes on review" and len(agent.started) == 2 and world.checkouts[-1][1] == NEW


def test_a_closed_pr_is_not_reviewed_and_nothing_is_posted(tmp_path):
    world, agent, engine = build(tmp_path, text=NO_ASK, script=[("draft", {"draft": DRAFT})])
    for _ in range(3):
        run.step(engine, ref_of(engine))
    world.arm(HEAD)
    world.move(HEAD, state="closed")
    assert go(engine).__class__.__name__ == "End" and world.posted == []


def test_the_shipped_workflow_and_role_are_in_the_settings():
    loaded = settings.load(None, machine_file=Path("/nonexistent/machine.toml"), shipped=shipped.DIR)
    assert loaded.is_scheme(None, "pr review") and loaded.value("workflows.pr review.start") == "review checkout"
    scheme = loaded.scheme(None, "pr review")
    assert sorted(n for n, node in scheme.nodes.items() if list(node.per) == ["head"]) == sorted(["review checkout", "pr reviewer", "owner yes on review", "post review"])
    assert (loaded.value("workflows.pr review.again_when"), loaded.value("workflows.pr review.starts_when")) == ("head", "unreviewed")
    assert loaded.value("roles.pr reviewer.verdicts") == ["draft", "skip"] and loaded.value("roles.pr reviewer.writes_code") is False
    assert "pr review" in loaded.repository_value("o/r", "workflows")
    assert run.ACTIONS["post review"].approved_by == "owner yes on review"
