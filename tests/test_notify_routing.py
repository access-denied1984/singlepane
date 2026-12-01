"""`cli.notifier` sends each message by its audience, whatever path it came by (owner_in, a bare notify, approvals)."""
import ast
import pathlib
from types import SimpleNamespace

import pytest

from agent_harness import cli
from agent_harness.core import alarms, approvals, controls, language
from agent_harness.core.language import say

PACKAGE = pathlib.Path(cli.__file__).parent


@pytest.fixture
def run(monkeypatch):
    commands = []
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda argv, **kwargs: commands.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    return commands


def machine(channel="desktop", **projects):
    return SimpleNamespace(language={"owner": "ru"}, owner_channel=channel, projects=projects)


def project(name="p", **messages):
    return SimpleNamespace(name=name, language={"owner": "ru"}, messages=messages)


def stop():
    return say("ld_stop", ref="R-1", title="T", text="merge refused.", id="run-1")


def wait():
    return say("ld_wait", ref="R-1", title="T", why=say("ld_owner_word", branch="b", target="m", head="h"))


def test_info_goes_to_stdout_and_sends_nothing(run, capsys):
    for channel in ("desktop", "telegram"):
        cli.notifier(machine(channel))(say("started", ref="R-1", title="T", on=""))
    assert run == []
    assert capsys.readouterr().out.splitlines() == ["[info] ▶️ R-1 «T» запущена."] * 2


def test_owner_goes_through_owner_argv(run):
    text = say("no_commit", ref="R-1", title="T", board="b")
    cli.notifier(machine("desktop"))(text)
    cli.notifier(machine("telegram"))(text)
    assert run[0] == cli.owner_argv("desktop", text)
    assert run[0][:3] == ["hermes", "corkboard", "add"]
    assert run[1] == cli.owner_argv("telegram", text)


def test_owner_argv_has_no_info_prefix_rule():
    assert not hasattr(cli, "INFO")
    assert cli.owner_argv("desktop", "ℹ️ x")[:3] == ["hermes", "corkboard", "add"]


def test_orchestrator_is_sent_to_the_owner_as_ask_hermes(run):
    cli.notifier(machine())(stop())
    sent = run[0][3]
    assert "merge refused." in sent and "разберись с run-1" in sent
    assert sent.count("Что сделать") == 1


def test_ld_stop_has_no_action_line_of_its_own():
    for code in ("ru", "en"):
        assert "Что сделать" not in language.render(stop(), code) and "What to do" not in language.render(stop(), code)


def test_project_override_of_ld_stop_to_owner_gives_ask_hermes(run):
    p = project(ld_stop="owner")
    cli.owner_in(cli.notifier(machine()), p)(stop())
    assert "разберись с run-1" in run[0][3]


def test_project_override_of_ld_stop_to_info_only_logs(run, capsys):
    p = project(ld_stop="info")
    cli.owner_in(cli.notifier(machine()), p)(stop())
    assert run == []
    assert capsys.readouterr().out.startswith("[info] ⛔ R-1")


def test_project_override_of_info_text_to_owner_is_sent(run):
    cli.owner_in(cli.notifier(machine()), project(ld_wait="owner"))(wait())
    assert run[0][:3] == ["hermes", "corkboard", "add"]


def test_ld_wait_through_owner_in_leaves_no_command(run):
    cli.owner_in(cli.notifier(machine()), project())(wait())
    cli.owner_in(cli.notifier(machine()), project())(say("ld_wait", ref="R", title="T", why="busy"))
    assert run == []


def test_owner_in_stamps_the_project():
    seen = []
    p = project()
    cli.owner_in(seen.append, p)(wait())
    assert seen[0].project is p


def test_a_bare_notify_is_routed_by_audience(run):
    cli.notifier(machine())(say("sync_started", number=1, title="T", base="main", why="x"))
    assert run == []


def test_plain_str_and_alarms_always_go_to_the_owner(run, monkeypatch):
    cli.notifier(machine())("ℹ️ plain text")
    monkeypatch.setattr(alarms, "sink", cli.notifier(machine()))
    alarms.report("broken")
    assert len(run) == 2 and all(argv[:3] == ["hermes", "corkboard", "add"] for argv in run)


def test_approval_past_owner_in_is_routed_by_the_projects_override(run, tmp_path):
    controls_file = tmp_path / "controls.json"
    controls.update(controls_file, approvals={"merge": "ask"}, project="p")

    def ask(subject, pin, notify):
        approvals.gate(controls_file, "p", "merge", subject, title="Merge?", question="Sure?", db=tmp_path / "none.db",
                       pin=lambda argv: pin, notify=notify)

    seen = []
    ask("s", "pinned 7 t", seen.append)
    assert seen[0].project == "p"
    ask("s2", "pinned 8 t", cli.notifier(machine(p=project("p", approval_message="info"))))
    assert run == []
    ask("s3", "pinned 9 t", cli.notifier(machine(p=project("p"))))
    assert run[0][:3] == ["hermes", "corkboard", "add"] and "/corkboard answer 9 yes" in run[0][3]


def senders():
    for path in PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and node.args:
                f = node.func
                name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                if name in {"notify", "speak", "_notify_owner", "told"}:
                    yield path, node


def test_no_notify_is_called_with_a_literal_or_an_fstring():
    found = [f"{path.name}:{node.lineno}" for path, node in senders()
             if isinstance(node.args[0], (ast.Constant, ast.JoinedStr))]
    assert found == []


def test_senders_exist_in_the_scan():
    assert len(list(senders())) > 20
