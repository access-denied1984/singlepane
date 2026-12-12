"""The model choice of a role with tools: `run.role_ready` skips models without a needed tool; the tools reach `Agent.start`."""
from types import SimpleNamespace
from dataclasses import replace

from datetime import datetime, timezone

from vataga.accounts.usage import Window, Windows
from vataga.engine import providers, run
from tests.engine.test_settings import Home, home  # noqa: F401  (fixture)
from tests.engine import test_live_check as live_check, test_run as base

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
MACHINE = ('[roles.qa]\ntools = ["browser"]\nmodels = ["claude:sonnet", "codex:terra"]\n'
           '[agents.codex.tools.browser]\nargs = ["--x"]\ncheck = "true"\ninstall = "install it"\n')


class Engine:
    repository = "owner/app"
    state = None

    def __init__(self, tmp_path, pick):
        self.state, self.pick, self.calls = tmp_path, pick, []

    def now(self):
        return 100.0

    def choose(self, role, loaded, now, **kwargs):
        self.calls.append(kwargs)
        return self.pick(kwargs)


def ctx_of(loaded, engine, round_=(), role="qa"):
    flow = base.flow("up", role)
    node = flow.scheme.nodes["up"]
    flow.scheme.nodes["up"] = replace(node, kind="action", role="", do="stands up", args={"role": role})
    return SimpleNamespace(engine=engine, loaded=loaded, flow=flow, round=list(round_), model=None, rules=(), commits=(), tools=())


def stands(surfaces):
    return {"step": "up", "result": "ok", "data": {"surfaces": surfaces, "check": {}}}


def open_readers():
    reading = Windows(Window(0, NOW), Window(0, NOW))
    return {client: (lambda *a, **k: reading) for client in ("claude", "codex")}


def test_model_without_tool_skipped(home, tmp_path):
    home.machine_layer(MACHINE)
    loaded = home.load()
    engine = Engine(tmp_path, lambda kwargs: providers.choose("qa", loaded, 100.0, readers=open_readers(), **kwargs))
    ctx = ctx_of(loaded, engine)
    assert run.role_ready(ctx, "qa") is None
    assert ctx.model == "codex:terra" and ctx.tools == ["browser"]
    verdicts = providers.status("qa", loaded, 100.0, readers=open_readers(), lacks=engine.calls[0]["lacks"])
    assert (verdicts[0].model, verdicts[0].reason) == ("claude:sonnet", "no tool browser")


def test_no_model_with_tool_waits(home, tmp_path):
    home.machine_layer(MACHINE)
    loaded = home.load()
    engine = Engine(tmp_path, lambda kwargs: providers.Wait(None, ("claude:sonnet: no tool browser", "codex:terra: no tool browser")))
    result = run.role_ready(ctx_of(loaded, engine), "qa")
    assert isinstance(result, run.Pending)
    assert "claude:sonnet: no tool browser" in result.note


def test_surface_tools_join_the_role_tools(home, tmp_path):
    home.machine_layer(MACHINE.replace('tools = ["browser"]', "tools = []") +
                       '[repositories."owner/app".live_check.surfaces.web]\ntools = ["browser"]\n')
    loaded = home.load()
    engine = Engine(tmp_path, lambda kwargs: providers.Pick("codex:terra"))
    ctx = ctx_of(loaded, engine, [{"step": "x"}, stands(["web"])])
    run.role_ready(ctx, "qa")
    assert ctx.tools == ["browser"] and "lacks" in engine.calls[0]


def test_role_without_tools_unchanged(home, tmp_path):
    home.machine_layer('[roles.qa]\nmodels = ["claude:sonnet"]\n')
    loaded = home.load()
    engine = Engine(tmp_path, lambda kwargs: providers.Pick("claude:sonnet"))
    ctx = ctx_of(loaded, engine)
    run.role_ready(ctx, "qa")
    assert engine.calls == [{}] and ctx.tools == []


def test_surfaces_of_round(home, tmp_path):
    loaded = home.load()
    ctx = ctx_of(loaded, None, [stands(["api"]), {"step": "qa", "role": "qa", "data": {"surfaces": ["x"]}}, stands(["web"])])
    assert run.surfaces_of_round(ctx) == ["web"]
    assert run.surfaces_of_round(ctx_of(loaded, None, [{"step": "a"}])) == []


class ToolAgent(live_check.EnvAgent):
    def start(self, role, model, folder, prompt, effort="medium", handle=None, env=None, tools=()):
        super().start(role, model, folder, prompt, effort, handle, env)
        self.started[-1]["tools"] = tools
        return handle


def started_with(tmp_path, text):
    world = base.World(tmp_path)
    agent = ToolAgent(world, base.SCRIPT)
    found = run.Engine(live_check.machine(tmp_path, text), base.REPOSITORY, base.Tracker(world), base.Host(world), base.Git(world), agent,
                       state=tmp_path / "state", choose=lambda role, loaded, now, lacks=None: providers.Pick("claude:sonnet"))
    live_check.until_started(found, "worker")
    return agent.started[0]


def test_tools_reach_agent_start(tmp_path):
    assert started_with(tmp_path, '[roles.worker]\ntools = ["browser"]\n')["tools"] == ["browser"]


def test_no_tools_start_as_before(tmp_path):
    assert not started_with(tmp_path, "")["tools"]
