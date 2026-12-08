"""The worlds of the scenarios of `pr review`, `pr comments` and `mention`: the fakes of `test_pr_review.py`, `test_pr_comments.py` and `test_mentions.py`,
wrapped so that the calls of a scenario are known (`RECORDINGS.md` has a line per method called)."""
from singlepane.engine import refs, run, settings
from tests.engine import test_mentions as mentions
from tests.engine import test_pr_comments as comments
from tests.engine import test_pr_review as review
from tests.engine import test_run as base
from tests.engine.golden.world import Recorded
from tests.engine.test_run import PICK


class Scene:
    """What the player needs of a world: the engine, the reference stepped, where its journal is, the exception that kills the engine and how settings change."""

    def __init__(self, tmp, world, engine, ref, name, crash, reconfigure):
        self.tmp, self.world, self.engine, self.ref, self.name, self.Crash, self.reconfigure = tmp, world, engine, ref, name, crash, reconfigure

    @property
    def repository(self):
        return self.ref.repository

    def settings(self, text):
        self.engine, self.ref = self.reconfigure(text)


# ---- pr review

class ReviewWorld(review.World):
    def __init__(self, tmp):
        super().__init__(tmp)
        self.called, self.agent = set(), None

    @property
    def crash(self): return self.crash_after_post

    @crash.setter
    def crash(self, where): self.crash_after_post = where == "after_post"

    def verdicts(self, *verdicts):
        """The next runs of `pr reviewer` answer these, a name or a `(name, data)` pair."""
        self.agent.script[:0] = [v if isinstance(v, tuple) else (v, {"draft": review.DRAFT} if v == "draft" else {}) for v in verdicts]


class ReviewHost(Recorded, review.ReviewHost): kind = "Host"
class ReviewGit(Recorded, review.ReviewGit): kind = "Git"


class ReviewAgent(Recorded, review.ReviewAgent):
    kind = "Agent"

    def __init__(self, world, script):
        super().__init__(script)
        self.w = world


def review_scene(tmp):
    world = ReviewWorld(tmp)
    world.agent = ReviewAgent(world, [("draft", {"draft": review.DRAFT})] * 4)

    def engine(text):
        return run.Engine(review.machine(tmp, text), review.REPOSITORY, None, ReviewHost(world), ReviewGit(world), world.agent, state=tmp / "state", choose=PICK)

    def reconfigure(text):
        found = engine(text)
        return found, review.ref_of(found)
    made = engine("")
    return Scene(tmp, world, made, review.ref_of(made), review.ref_of(made).name(), review.Crash, reconfigure)


# ---- pr comments

class Tracker(Recorded, comments.Tracker):
    kind = "Tracker"


class CommentsHost(Recorded, comments.FlowHost):
    kind = "Host"

    def checks(self, head): return self.f.checks_result


class CommentsGit(Recorded, comments.FlowGit):
    kind = "Git"

    def conflict(self, branch): return self.f.conflict
    def base_ahead(self, branch, base=None, *_): return self.f.ahead

    def merge_base(self, folder, base=None, *_):
        if self.f.merge_conflict:
            self.f.conflict = True
            return "conflict"
        self.f.ahead = 0
        return "merged"


class CommentsAgent(Recorded, comments.FlowAgent):
    kind = "Agent"

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        self.f.conflict = self.f.merge_conflict = False             # the role resolves the unfinished merge
        return super().start(role, model, folder, prompt, effort, handle)


class Flow(comments.Flow):
    """The flow of the existing tests with recording fakes under the engine."""

    def __init__(self, tmp, extra=""):
        self.called, self.checks_result, self.conflict, self.merge_conflict, self.ahead = set(), "passed", False, False, 0
        super().__init__(tmp, extra)
        self.script = {"fixer": [("done", comments.answers())] * 6, "reviewer": [("go", {})] * 6}

    def configure(self, extra=""):
        super().configure(extra)
        tracker = Tracker()
        tracker.w = self
        self.engine = run.Engine(self.loaded, comments.REPOSITORY, tracker, CommentsHost(self), CommentsGit(self), CommentsAgent(self), state=self.state, choose=PICK)
        return self

    def verdicts(self, role, *verdicts):
        self.script[role][:0] = [v if isinstance(v, tuple) else (v, {"findings": ["it is wrong"]} if v == "no_go" else {}) for v in verdicts]


def comments_scene(tmp):
    flow = Flow(tmp)
    scene = Scene(tmp, flow, flow.engine, flow.ref, flow.ref.name(), comments.Crash, None)

    def reconfigure(text):
        flow.configure(text)
        return flow.engine, flow.ref
    scene.reconfigure = reconfigure
    return scene


# ---- mention

class MentionWorld(base.World):
    def __init__(self, tmp):
        super().__init__(tmp)
        self.called, self.found, self.removed = set(), {}, []


class MentionTracker(Recorded, base.Tracker):
    kind = "Tracker"

    def mention(self, id):
        if self.w.crash == "read":
            raise base.Crash()
        return self.w.found.get(id)

    def mentions(self, me, since): return [m for m in self.w.found.values() if m.updated > since]
    def find_marked(self, marker): return []


class MentionHost(Recorded, base.Host): kind = "Host"


class MentionGit(Recorded, mentions.Git):
    kind = "Git"


def mention_scene(tmp):
    world = MentionWorld(tmp)

    def reconfigure(text):
        folder = tmp / "machine"
        folder.mkdir(exist_ok=True)
        (folder / "engine.toml").write_text(f'[repository_defaults]\nworkflows = ["task", "mention"]\n[skills]\nadapter = "none"\n{text}')
        loaded = settings.load(None, machine_file=folder / "machine.toml")
        engine = run.Engine(loaded, base.REPOSITORY, MentionTracker(world), MentionHost(world), MentionGit(world), base.Agent(world, {}), state=tmp / "state", choose=PICK)
        return engine, refs.parse(loaded, f"{base.REPOSITORY}#mention-{mentions.ID}")
    engine, ref = reconfigure("")
    return Scene(tmp, world, engine, ref, ref.name(), base.Crash, reconfigure)


def build(tmp, workflow):
    return {"pr review": review_scene, "pr comments": comments_scene, "mention": mention_scene}[workflow](tmp)
