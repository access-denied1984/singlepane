"""`engine scheme check` and `engine scheme show` (task 27): what the owner reads of a scheme before it runs."""
import io

from singlepane import cli
from singlepane.engine import scheme_cli, settings
from tests.engine.test_daemon import Machine, machine  # noqa: F401  (fixture)
from tests.engine.test_settings import Home, home  # noqa: F401  (fixture)

SCHEME = '''[workflows.flowx]
works_on = "task"
start = "worker"
[workflows.flowx.nodes.worker]
kind = "role"
role = "worker"
next = "reviewer"
[workflows.flowx.nodes.reviewer]
kind = "role"
role = "reviewer"
passes = ["go"]
[workflows.flowx.nodes.done]
kind = "end"
[workflows.flowx.edges."reviewer: go"]
from = "reviewer"
to = "done"
when = "result == 'go' && !needs_work"
[workflows.flowx.edges."reviewer: no_go"]
from = "reviewer"
to = "@owner"
when = "result == 'no_go'"
[workflows.flowx.edges."reviewer: rest"]
from = "reviewer"
to = "@owner"
'''
OLD = '''[workflows.oldflow]
works_on = "task"
steps = ["worker", "reviewer"]
'''


def loaded_for(home_):
    return lambda repository: settings.load(repository, machine_file=home_.machine)


def text_of(home_, command, *args):
    out = io.StringIO()
    code = getattr(scheme_cli, command)(loaded_for(home_), "singlepane", *args, out)
    return code, out.getvalue()


def test_check_prints_nodes_edges_interrupts_facts_and_needs_host(home):
    home.repository_layer(SCHEME + '[repository_defaults]\nworkflows = ["flowx"]\n')
    code, out = text_of(home, "check")
    lines = out.splitlines()
    assert code == 0
    assert "workflow flowx" in lines
    assert "nodes: 3  edges: 5  interrupts: 0" in lines
    assert any(line.startswith("fact needs_work  ports host.threads  cost 1/per_decision") for line in lines)
    assert "needs_host: threads" in lines


def test_a_bad_scheme_exits_2_naming_path_key_and_repository(home, capsys):
    home.repository_layer(SCHEME.replace('to = "done"', 'to = "nowhere"'))
    code = cli.run(["--config", str(home.machine), "engine", "scheme", "check", "singlepane"])
    err = capsys.readouterr().err
    assert code == 2
    assert err.startswith("engine: ") and "nowhere" in err
    assert "path=workflows.flowx.edges.reviewer: go key=to repository=singlepane" in err


def test_show_prints_the_layer_of_an_edge(home):
    home.repository_layer(SCHEME)
    home.machine_layer('[workflows.flowx.edges."reviewer: no_go"]\norder = 7\n')
    code, out = text_of(home, "show", "flowx")
    lines = out.splitlines()
    assert code == 0
    assert "reviewer: go: reviewer -> done [when result == 'go' && !needs_work] order 0 (repository)" in lines
    assert "reviewer: no_go: reviewer -> @owner [when result == 'no_go'] order 7 (machine)" in lines
    assert any(line.startswith("node worker") and "kind=role" in line for line in lines)


def test_the_old_format_workflow_is_named_not_a_scheme_yet(home):
    home.repository_layer(SCHEME + OLD + '[repository_defaults]\nworkflows = ["flowx", "oldflow"]\n')
    code, out = text_of(home, "check")
    assert code == 0
    assert "workflow oldflow: not a scheme yet" in out.splitlines()
