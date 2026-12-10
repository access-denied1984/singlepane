"""The names test (task 48d): every workflow, node, edge, interrupt and role name of the shipped schemes is replaced by a generated one,
and a flow of each scheme runs to its end on both sets of names with the same journal shape (the same steps in the same order, names mapped).
A literal of the engine's code that names a shipped id makes the renamed run fail; no test scans source text."""
import shutil

from vataga import shipped as shipped_dir
import re
import tomllib

from vataga.engine import settings

CONDITIONS = ("when", "until", "done_when", "again_when", "starts_when")
NODE_CALLS = "data|result|visits|passed|visited|stale|came_from|limit_reached|role_answers|after_abort"
CALL = re.compile(rf"\b({NODE_CALLS}|fired)\(((?:'[^']*'|\s*,\s*)+)\)")     # the functions whose arguments are ids of nodes (`fired`: of interrupts)
QUOTED = re.compile(r"'([^']*)'")


def shipped_table():
    return tomllib.loads((shipped_dir.DIR / "defaults.toml").read_text(encoding="utf-8"))


def _condition(text, nodes, interrupts):
    def call(found):
        names = interrupts if found.group(1) == "fired" else nodes
        return f"{found.group(1)}({QUOTED.sub(lambda quoted: repr(names.get(quoted.group(1), quoted.group(1))), found.group(2))})"
    return CALL.sub(call, text)


def _renamed_node(raw, nodes, interrupts, roles):
    node = dict(raw)
    for key in ("next", "on_limit", "why_from"):
        if key in node:
            node[key] = nodes.get(node[key], node[key])
    if "role" in node:
        node["role"] = roles.get(node["role"], node["role"])
    if "resets" in node:
        node["resets"] = [interrupts.get(name, name) for name in node["resets"]]
    if "join" in node:
        node["join"] = {**node["join"], "of": nodes.get(node["join"].get("of"), node["join"].get("of"))}
    return _conditions(node, nodes, interrupts)


def _conditions(table, nodes, interrupts):
    return {**table, **{key: _condition(table[key], nodes, interrupts) for key in CONDITIONS if isinstance(table.get(key), str)}}


def _renamed_workflow(raw, ids, roles):
    nodes, edges, interrupts = ids["nodes"], ids["edges"], ids["interrupts"]
    flow = {key: value for key, value in raw.items() if key not in ("nodes", "edges", "interrupts")}
    if "start" in flow:
        flow["start"] = nodes.get(flow["start"], flow["start"])
    flow = _conditions(flow, nodes, interrupts)
    flow["nodes"] = {nodes[i]: _renamed_node(n, nodes, interrupts, roles) for i, n in raw.get("nodes", {}).items()}
    flow["edges"] = {}
    for i, edge in raw.get("edges", {}).items():
        edge = _conditions(edge, nodes, interrupts)
        for key in ("from", "to", "limit_of"):
            if key in edge:
                edge[key] = nodes.get(edge[key], edge[key])
        if "via" in edge:
            edge["via"] = interrupts.get(edge["via"], edge["via"])
        flow["edges"][edges[i]] = edge
    flow["interrupts"] = {}
    for i, interrupt in raw.get("interrupts", {}).items():
        interrupt = _conditions(interrupt, nodes, interrupts)
        for key in ("to", "after_abort"):
            if key in interrupt:
                interrupt[key] = nodes.get(interrupt[key], interrupt[key])
        if "via" in interrupt:
            interrupt["via"] = interrupts.get(interrupt["via"], interrupt["via"])
        if "reset_on" in interrupt:
            interrupt["reset_on"] = {**interrupt["reset_on"], "node": nodes.get(interrupt["reset_on"]["node"], interrupt["reset_on"]["node"])}
        flow["interrupts"][interrupts[i]] = interrupt
    return {key: value for key, value in flow.items() if value != {} or key == "nodes"}


def _outside(item, names):
    """Every string of the settings outside `roles` and `workflows` that is a role or workflow name (`queue.workflow_order`, `report.review_steps`,
    `repository_defaults.workflows`, `findings.role`) is replaced."""
    if isinstance(item, dict):
        return {key: _outside(value, names) for key, value in item.items()}
    if isinstance(item, list):
        return [_outside(value, names) for value in item]
    return names.get(item, item) if isinstance(item, str) else item


def rename(table):
    """The table with every workflow, node, edge, interrupt and role name generated, and `names` mapping each shipped name to its new one."""
    workflows = {name: f"flow-{n}" for n, name in enumerate(table["workflows"])}
    roles = {name: f"role-{n}" for n, name in enumerate(table["roles"])}
    ids = {name: {part: {i: f"{part[:-1]}-{n}" for n, i in enumerate(raw.get(part, {}))} for part in ("nodes", "edges", "interrupts")}
           for name, raw in table["workflows"].items()}
    outside = _outside({key: value for key, value in table.items() if key not in ("workflows", "roles")}, {**roles, **workflows})
    out = {**outside, "roles": {roles[name]: role for name, role in table["roles"].items()},
           "workflows": {workflows[name]: _renamed_workflow(raw, ids[name], roles) for name, raw in table["workflows"].items()}}
    return out, {"workflows": workflows, "roles": roles, "ids": ids}


def toml_text(table):
    """TOML text of a table of strings, numbers, booleans and lists (`[a."b"]` headers; a sub-table follows its leaves)."""
    lines = []

    def value(item):
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, (int, float)):
            return repr(item)
        if isinstance(item, str):
            return '"' + item.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
        if isinstance(item, list):
            return "[" + ", ".join(value(i) for i in item) + "]"
        raise TypeError(item)

    def emit(path, body):
        leaves = {k: v for k, v in body.items() if not isinstance(v, dict)}
        if path and (leaves or not any(isinstance(v, dict) for v in body.values())):
            lines.append("[" + ".".join(f'"{p}"' for p in path) + "]")
        lines.extend(f'"{k}" = {value(v)}' for k, v in leaves.items())
        for key, sub in body.items():
            if isinstance(sub, dict):
                emit(path + [key], sub)
    emit([], table)
    return "\n".join(lines) + "\n"


# ---- the runs ----
import pytest

from vataga.engine import run
from vataga.engine.decisions import Ask, End, Step, Wait
from vataga.engine.interpret import decide
from vataga.engine.journal import Journal
from vataga.engine.per import PER
from vataga.engine.ports import Facts, Task
from vataga.engine.refs import Ref
from tests.engine import test_run as base

WORKFLOWS = ("task", "task local", "epic", "epic local", "pr review", "pr comments")


def loaded_with(tmp_path, monkeypatch, renamed):
    """The shipped settings, or the same with every name generated; `names` maps shipped names to the ones in use (the identity for the shipped)."""
    shipped = shipped_table()
    table, names = rename(shipped)
    directory = shipped_dir.DIR
    if renamed:
        directory = tmp_path / "renamed-shipped"
        shutil.copytree(shipped_dir.DIR, directory)
        (directory / "defaults.toml").write_text(toml_text(table), encoding="utf-8")
    else:
        names = {"workflows": {n: n for n in shipped["workflows"]}, "roles": {n: n for n in shipped["roles"]},
                 "ids": {w: {p: {i: i for i in ids} for p, ids in parts.items()} for w, parts in names["ids"].items()}}
    return settings.load(None, machine_file=base.no_skills_machine(), shipped=directory), names


def shipped_name(names, workflow):
    """`{name in use: shipped name}` for the nodes of `workflow` (a shipped workflow name)."""
    return {new: old for old, new in names["ids"][workflow]["nodes"].items()}


def facts_of(workflow):
    return Facts(task=Task(7, "a task", "open", "ready", None, ""), head="h1", base="main", pr=1, checks="passed", closed=False, commit="c1",
                 needs_work=(("t1", "c1", "u1"),) if workflow == "pr comments" else (), members_open=(11,), members_in=(11,))


def flow_of(loaded, names, workflow):
    """A flow of `workflow` run by `decide` to its end with fake agents: a role answers with its first verdict that passes, an action with its first
    pass, the owner with the first pass of the ask. Returns the steps `[(shipped node, result)]` and the end it came to."""
    live = settings.SettingsLive(loaded, base.REPOSITORY)
    scheme = loaded.scheme(base.REPOSITORY, names["workflows"][workflow])
    inverse, facts, journal, steps = shipped_name(names, workflow), facts_of(workflow), [], []
    for _ in range(60):
        decision = decide(scheme, facts, journal, live)[0]
        if isinstance(decision, End):
            return steps, decision.reason
        node = scheme.nodes[decision.name if isinstance(decision, Step) else decision.step]
        if isinstance(decision, Wait) and node.kind != "ask":
            pytest.fail(f"{workflow}: waits on {inverse[node.id]}")
        if node.kind == "ask":
            result, source = (node.passes or node.options)[0], "owner"
        elif node.kind == "role":
            result, source = next(v for v in live.verdicts(node.role) if v in live.passes(node.role)), "role"
        else:
            result, source = node.passes[0], "engine"
        entry = {"step": node.id, "result": result, "head": facts.head, "source": source}
        entry["per"] = {fact: PER[fact].recorded_value(facts, journal) for fact in node.per if fact != "head"}
        if node.kind == "role" and "threads" in node.per:
            entry["snapshot"] = {"t1": {"c1": "u1"}}
        journal.append(entry)
        steps.append((inverse[node.id], result))
    pytest.fail(f"{workflow}: no end in 60 decisions")


def test_the_renamed_table_holds_no_shipped_name():
    shipped = shipped_table()
    table, names = rename(shipped)
    assert not set(shipped["workflows"]) & set(table["workflows"]) and not set(shipped["roles"]) & set(table["roles"])
    for workflow, raw in shipped["workflows"].items():
        new = table["workflows"][names["workflows"][workflow]]
        for part in ("nodes", "edges", "interrupts"):
            assert not set(raw.get(part, {})) & set(new.get(part, {})), (workflow, part)
        assert {n.get("role") for n in new["nodes"].values()}.isdisjoint(shipped["roles"])
    shipped_nodes = {i for raw in shipped["workflows"].values() for i in raw["nodes"] if i not in shipped["roles"]}
    texts = [e["when"] for w in table["workflows"].values() for e in (*w.get("edges", {}).values(), *w.get("interrupts", {}).values()) if "when" in e]
    quoted = {name for text in texts for found in CALL.finditer(text) for name in QUOTED.findall(found.group(2))}
    assert quoted and quoted.isdisjoint(shipped_nodes)       # the names inside conditions are the generated ones


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_a_flow_runs_to_its_end_on_generated_names_as_on_the_shipped_ones(tmp_path, monkeypatch, workflow):
    shipped = flow_of(*loaded_with(tmp_path, monkeypatch, False), workflow)
    generated = flow_of(*loaded_with(tmp_path, monkeypatch, True), workflow)
    assert generated == shipped
    assert shipped[0] and shipped[1]


# ---- the engine over the fakes of test_run.py: `task` ----

def engine_journal(tmp_path, monkeypatch, renamed):
    tmp_path.mkdir()
    loaded, names = loaded_with(tmp_path, monkeypatch, renamed)
    roles, ids = names["roles"], names["ids"]["task"]["nodes"]
    world = base.World(tmp_path)
    agent = base.Agent(world, {roles["worker"]: [("done", {}), ("done", {})],
                               roles["reviewer"]: [("no_go", {"findings": ["power(0, 0) is not defined"]}), ("go", {})]})
    engine = run.Engine(loaded, base.REPOSITORY, base.Tracker(world), base.Host(world), base.Git(world), agent, state=tmp_path / "state", choose=base.PICK)
    ref = Ref(base.REPOSITORY, names["workflows"]["task"], str(base.NUMBER), "")
    journal = Journal(base.REPOSITORY, base.NUMBER, tmp_path / "state")
    for _ in range(40):
        decision = run.step(engine, ref).decision
        if isinstance(decision, End):
            break
        if isinstance(decision, Wait) and decision.step == ids["owner yes on merge"]:
            journal.append({"step": decision.step, "result": "yes", "head": world.remote[world.branch], "source": "owner"})
    else:
        pytest.fail("no end in 40 steps")
    inverse = {new: old for old, new in ids.items()}
    return [(inverse.get(e["step"], e["step"]), e.get("result"), "started" in e) for e in journal.read() if "step" in e], decision.reason


def test_the_engine_runs_a_task_on_generated_names_with_the_journal_of_the_shipped_ones(tmp_path, monkeypatch):
    shipped = engine_journal(tmp_path / "shipped", monkeypatch, False)
    generated = engine_journal(tmp_path / "generated", monkeypatch, True)
    assert generated == shipped
    assert shipped[1] == "done" and ("merge", "ok", False) in shipped[0] and [s for s, _, _ in shipped[0]].count("worker") >= 2
