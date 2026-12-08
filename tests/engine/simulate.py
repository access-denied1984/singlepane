"""A simulator of a scheme: `decide` in a loop, with the results of the nodes scripted.

A script maps a node id to its results in order: a string, or `{"result": ..., "data": {...}}`. A step of a role, command or action node
takes the next result of its node, an `Ask` the next answer of its node. The loop stops at an `End`, at a decision with nothing scripted
left for it (a wait included) or after `limit` decisions. The script is read, never changed.
"""
from dataclasses import dataclass

from singlepane.engine.decisions import Ask, End, Step
from singlepane.engine.interpret import decide

SOURCES = {"role": "role", "command": "engine", "action": "engine"}


@dataclass(frozen=True)
class Simulation:
    journal: list
    final: object


def _entry(node, item, facts, source):
    item = item if isinstance(item, dict) else {"result": item}
    entry = {"step": node, "result": item["result"], "head": facts.head, "source": source}
    if "data" in item:
        entry["data"] = item["data"]
    return entry


def run(scheme, script, live, facts, limit=200):
    journal, taken, final = [], {}, None
    for _ in range(limit):
        final = decide(scheme, facts, journal, live)[0]
        if isinstance(final, End):
            break
        node = final.name if isinstance(final, Step) else getattr(final, "step", "")
        items = script.get(node, [])
        if not isinstance(final, (Step, Ask)) or taken.get(node, 0) >= len(items):
            break
        item = items[taken.get(node, 0)]
        taken[node] = taken.get(node, 0) + 1
        source = "owner" if isinstance(final, Ask) else SOURCES[scheme.nodes[node].kind]
        journal.append(_entry(node, item, facts, source))
    return Simulation(journal, final)
