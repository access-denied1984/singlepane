"""The tools port (`vataga/engine/tools.py`), `{tool_args}` of an agent command and the browser's secrets file."""
import json
import time
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import agent, agents, processes, providers, tools
from tests.engine.test_settings import Home, home  # noqa: F401  (fixture)

SECRET = "pw-9f3"


def machine(check="true", args='["--cfg", "{run_dir}/c.json"]', extra=""):
    return (f'[agents.codex.tools.browser]\nargs = {args}\ncheck = "{check}"\ninstall = "install the browser"\n' + extra)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_needed_unions_role_and_surfaces(home):
    home.machine_layer('[roles.qa]\ntools = ["browser"]\n[repositories."owner/app".live_check.surfaces.web]\ntools = ["browser"]\n'
                       '[repositories."owner/app".live_check.surfaces.api]\ntools = []\n')
    loaded = home.load()
    assert tools.needed(loaded, "qa", ["web", "api"], "owner/app") == ["browser"]
    assert tools.needed(loaded, "worker", ["api"], "owner/app") == []
    assert tools.needed(loaded, "worker", ["web"], "owner/app") == ["browser"]
    assert tools.needed(loaded, "worker", [], "owner/app") == []


def test_args_concatenated_unreplaced(home):
    home.machine_layer(machine())
    assert tools.args(home.load(), "codex", ["browser"]) == ["--cfg", "{run_dir}/c.json"]
    assert tools.args(home.load(), "codex", []) == []


def make_agent(tmp_path, command="sh -c {prompt} sh {tool_args}", table=None):
    table = {"browser": ["--cfg", "{run_dir}/c.json", '{"a":1}', "{folder}", "{secrets_file}"]} if table is None else table
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return processes.ProcessAgent(command, lambda lines: None, state=tmp_path / "agents",
                                  tool_args=lambda wanted: [word for name in wanted for word in table[name]]), work


def finish(adapter, handle):
    for _ in range(200):
        if adapter.poll(handle) == "finished":
            return
        time.sleep(0.05)
    raise AssertionError("agent did not finish")


def test_args_replace_words_without_format(tmp_path):
    adapter, work = make_agent(tmp_path)
    handle = adapter.start("qa", "p:m", str(work), 'printf "%s\\n" "$@" > argv.txt', handle="h", tools=("browser",))
    finish(adapter, handle)
    lines = (work / "argv.txt").read_text().splitlines()
    assert lines[:4] == ["--cfg", f"{tmp_path / 'agents' / 'h'}/c.json", '{"a":1}', str(work.resolve())]
    assert lines[4] == str(tmp_path / "agents" / "h" / "browser.secrets")


def test_command_without_tool_args_refuses(tmp_path):
    adapter, work = make_agent(tmp_path, command="sh -c {prompt}")
    with pytest.raises(agent.AgentError, match="tools not supported"):
        adapter.start("qa", "p:m", str(work), "true", handle="h", tools=("browser",))
    assert not (tmp_path / "agents" / "h").exists()
    adapter.start("qa", "p:m", str(work), "true", handle="g")      # no tools: as before


SCRIPT = 'cat "$4" > seen.txt; stat -c %a "$4" >> seen.txt'


def secret_agent(tmp_path, table=None, command="sh -c {prompt} sh {tool_args}"):
    return make_agent(tmp_path, command, table or {"browser": ["a", "b", "c", "{secrets_file}"]})


def test_secrets_file_written_and_scrubbed(tmp_path):
    adapter, work = secret_agent(tmp_path)
    handle = adapter.start("qa", "p:m", str(work), SCRIPT, handle="h", tools=("browser",), env={"LOGIN": "me", "PASSWORD": SECRET})
    finish(adapter, handle)
    assert (work / "seen.txt").read_text().split() == ["LOGIN=me", f"PASSWORD={SECRET}", "600"]
    home = tmp_path / "agents" / "h"
    assert (home / "browser.secrets").exists()
    assert SECRET not in (home / "agent.json").read_text()
    assert SECRET not in json.dumps(json.loads((home / "agent.json").read_text()))
    assert adapter.scrub(handle, ["me", SECRET]) is True
    assert not (home / "browser.secrets").exists()


def test_secrets_file_not_created_without_the_word(tmp_path):
    adapter, work = secret_agent(tmp_path, {"browser": ["a"]})
    handle = adapter.start("qa", "p:m", str(work), "true", handle="h", tools=("browser",), env={"PASSWORD": SECRET})
    finish(adapter, handle)
    assert not (tmp_path / "agents" / "h" / "browser.secrets").exists()


def test_secrets_file_with_capture(tmp_path):
    adapter, work = secret_agent(tmp_path)
    handle = adapter.start("qa", "p:m", str(work), SCRIPT, handle="h", tools=("browser",), env={"PASSWORD": SECRET})
    finish(adapter, handle)
    assert f"PASSWORD={SECRET}" in (work / "seen.txt").read_text()
    assert json.loads((tmp_path / "agents" / "h" / "agent.json").read_text())["capture"] is True
    assert adapter.scrub(handle, [SECRET]) is True
    assert not (tmp_path / "agents" / "h" / "browser.secrets").exists()


def test_start_passes_tools_through_routed_agent(tmp_path, home, monkeypatch):
    home.machine_layer(machine(args='["--one", "{folder}", "--two"]'))
    loaded = home.load()
    seen = {}

    class Fake:
        def start(self, *args, **options):
            seen["args"], seen["options"] = args, options
            return "h"
    routed = agents.RoutedAgent(loaded, tmp_path)
    routed.built["claude"] = routed.built["codex"] = Fake()
    routed.start("qa", "openai:gpt", "/f", "go", "high", "h", {"A": "1"}, ("browser",))
    assert seen["options"] == {"tools": ("browser",)}
    routed.start("qa", "openai:gpt", "/f", "go")
    assert seen["options"] == {}


def test_tool_args_in_order_through_real_adapter(home, tmp_path, monkeypatch):
    home.machine_layer('[agents.codex]\ncommand = "sh -c {prompt} sh {tool_args}"\n' + machine(args='["--one", "{folder}", "--two"]'))
    loaded = home.load()
    adapter = processes.from_settings(loaded, "codex", lambda lines: None, state=tmp_path / "agents")
    work = tmp_path / "w"
    work.mkdir()
    handle = adapter.start("qa", "codex:m", str(work), 'printf "%s\\n" "$@" > argv.txt', tools=("browser",))
    finish(adapter, handle)
    assert (work / "argv.txt").read_text().split() == ["--one", str(work.resolve()), "--two"]


def test_ready_runs_check_once_per_ttl(home, tmp_path):
    home.machine_layer(f'[tools]\ncheck_ttl = 100\n[agents.codex.tools.browser]\nargs = []\ncheck = "sh -c \'echo x >> {tmp_path}/calls\'"\ninstall = "i"\n')
    loaded, state = home.load(), tmp_path / "state"
    state.mkdir()
    assert tools.ready(loaded, "codex", "browser", 1000.0, state) is True
    assert tools.ready(loaded, "codex", "browser", 1050.0, state) is True
    assert len((tmp_path / "calls").read_text().split()) == 1
    assert json.loads((state / "tools.json").read_text())["codex/browser"] == {"ready": True, "at": 1000.0}
    assert tools.ready(loaded, "codex", "browser", 1200.0, state) is True
    assert len((tmp_path / "calls").read_text().split()) == 2


def test_ready_false_when_check_fails(home, tmp_path):
    home.machine_layer('[agents.codex.tools.browser]\nargs = []\ncheck = "false"\ninstall = "i"\n')
    assert tools.ready(home.load(), "codex", "browser", 1.0, tmp_path) is False
    assert tools.ready(home.load(), "codex", "other", 1.0, tmp_path) is False


def test_ready_false_on_timeout(home, tmp_path):
    home.machine_layer('[tools]\ncheck_timeout = 1\n[agents.codex.tools.browser]\nargs = []\ncheck = "sleep 5"\ninstall = "i"\n')
    start = time.time()
    assert tools.ready(home.load(), "codex", "browser", 1.0, tmp_path) is False
    assert time.time() - start < 4


def test_install(home):
    home.machine_layer(machine())
    assert tools.install(home.load(), "codex", "browser") == "install the browser"
    assert tools.install(home.load(), "codex", "none") == ""


def test_lacking_reason(home, tmp_path):
    home.machine_layer('[providers.openai]\nagent = "codex"\n' + machine(check="true").replace("codex", "claude"))
    loaded = home.load()
    lacks = tools.lacking(loaded, ["browser"], 1.0, tmp_path)
    assert lacks("openai:gpt") == "no tool browser"          # codex: no entry
    assert lacks("anthropic:opus") is None                   # claude: ready
    assert tools.lacking(loaded, [], 1.0, tmp_path)("openai:gpt") is None


def test_pick_words(home, tmp_path):
    home.machine_layer('[providers.openai]\nagent = "codex"\n' + machine().replace("codex", "claude"))
    loaded = home.load()

    def engine(choose):
        return SimpleNamespace(loaded=loaded, state=tmp_path, choose=choose, now=lambda: 5)
    seen = {}

    def ok(role, loaded_, now, lacks=None):
        seen["lacks"] = lacks
        return providers.Pick("anthropic:opus", (), ())
    assert tools.pick(engine(ok), "qa", ["browser"], 1.0) == "ok"
    assert seen["lacks"]("openai:gpt") == "no tool browser"
    missing = lambda role, loaded_, now, lacks=None: providers.Wait(None, ("openai:gpt: no tool browser", "x:y: banned"))
    assert tools.pick(engine(missing), "qa", ["browser"], 1.0) == "no tool"
    closed = lambda role, loaded_, now, lacks=None: providers.Wait(None, ("openai:gpt: no tool browser", "anthropic:opus: window closed"))
    assert tools.pick(engine(closed), "qa", ["browser"], 1.0) == "closed"


def test_providers_lacks(home):
    home.machine_layer("")
    loaded = home.load()
    role = loaded.names("roles")[0]
    verdicts = providers.status(role, loaded, 0, readers={}, lacks=lambda model: "no tool browser")
    assert verdicts and all(not v.open and v.reason == "no tool browser" for v in verdicts)


def test_cli_tools_check(home, capsys):
    home.machine_layer(machine().replace("codex", "claude")
                       + '[agents.codex.tools.browser]\nargs = []\ncheck = "false"\ninstall = "install it by hand"\n')
    code = cli.run(["--config", str(home.machine), "engine", "tools", "check"])
    out = capsys.readouterr().out.splitlines()
    assert "claude/browser: ready" in out
    assert "codex/browser: not ready: install it by hand" in out
    assert code == 1
