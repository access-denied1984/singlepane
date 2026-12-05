"""`pr review` (C11, C13): the source `PRs to review` and the facts of a PR somebody else wrote."""
from singlepane.engine import ports, refs, run, settings
from singlepane.engine.decide import End, Step, Workflow, decide
from singlepane.engine.works_on import SOURCES, WORKS_ON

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
    def base_ahead(self, branch, base=None): return 0
    def conflict(self, branch): return False


def engine_of(tmp_path, host, text=""):
    folder = tmp_path / "machine"
    folder.mkdir(parents=True)
    (folder / "engine.toml").write_text(text)
    loaded = settings.load(None, machine_file=folder / "machine.toml")
    return run.Engine(loaded, REPOSITORY, None, host, Git(), None, state=tmp_path / "state")


def found(engine):
    return [(ref.text(), version) for ref, version in SOURCES["PRs to review"].find(engine, "pr review", None)]


def test_a_colleagues_pr_is_found_as_a_review_reference(tmp_path):
    assert found(engine_of(tmp_path, Host([pr(8)]))) == [("o/r#review-8", HEAD)]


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


def workflow_of(engine):
    return Workflow.from_settings(engine.loaded, "pr review", run.STEPS, REPOSITORY)


def test_a_reviewed_head_starts_no_round_with_starts_when_unreviewed(tmp_path):
    host = Host([pr(8)], [{"id": "1", "commit": HEAD, "body": "", "state": "COMMENTED"}])
    steps = '[workflows."pr review"]\nsteps = ["worker"]\n'
    engine = engine_of(tmp_path, host, steps + 'starts_when = "unreviewed"\n')
    assert isinstance(decide(workflow_of(engine), facts_of(engine), []), End)
    off = engine_of(tmp_path / "off", host, steps + 'starts_when = ""\n')
    assert decide(workflow_of(off), facts_of(off), []) == Step("worker")
