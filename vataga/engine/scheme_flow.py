"""The `Flow` (flow.py) of a scheme workflow: what the run, the inbox and the daemon ask of a workflow, answered from a `Scheme`,
the registry of actions and the live settings. Pure; the live facts the conditions name are found once, at construction."""
from . import interpret, scheme_check
from .decisions import Wait
from .fact_registry import FACTS
from .replay import role_of


class SchemeFlow:
    def __init__(self, scheme, live, pinned):
        self.scheme, self.live, self.pinned = scheme, live, pinned
        self.name = scheme.name
        self._named = tuple(sorted(name for name, fact in scheme_check.facts_used(scheme).items() if fact.kind == "live" and fact.wakes))
        self._read = frozenset(name for name, fact in scheme_check.facts_used(scheme).items() if fact.kind == "live")

    def _action(self, node):
        from .run import ACTIONS
        found = self.scheme.nodes.get(node)
        return ACTIONS.get(found.do or found.id) if found is not None and found.kind == "action" else None

    def decisions(self, facts, entries):
        return interpret.decide(self.scheme, facts, entries, self.live)

    def round_of(self, facts, entries):
        return interpret.current_round(self.scheme, facts, entries)

    def node_kind(self, node):
        found = self.scheme.nodes.get(node)
        if found is None:
            return None
        if found.kind == "action":
            return "action" if self._action(node) else None
        return found.kind if found.kind in ("role", "ask", "command") else None

    def action_kind(self, node):
        action = self._action(node)
        return action.kind if action else ""

    def role_of_node(self, node):
        return role_of(self.scheme.nodes[node], self.live) if self.node_kind(node) == "role" else ""

    def per_facts(self):
        return tuple(dict.fromkeys(fact for n in self.scheme.nodes.values() for fact in n.per))

    def per_of(self, node):
        found = self.scheme.nodes.get(node)
        return tuple(found.per) if found else ()

    def per_first(self, fact):
        return next((id for id, n in self.scheme.nodes.items() if fact in n.per), "")

    def approver_of(self, node):
        ask = getattr(self._action(node), "approved_by", "")
        return ask if ask in self.scheme.nodes else ""

    def approves(self, node):
        found = self.scheme.nodes.get(node)
        return found.approves if found else "head"

    def consumes(self, node):
        found = self.scheme.nodes.get(node)
        if found is not None and found.kind == "ask":
            return found.shows
        return getattr(self._action(node), "consumes", "")

    def auto_yes(self, node):
        found = self.scheme.nodes.get(node)
        return found.auto_yes if found else ""

    def tags(self, node):
        found = self.scheme.nodes.get(node)
        return found.tags if found else frozenset()

    def own_options(self, node, asked):
        found = self.scheme.nodes.get(node)
        if found is not None and found.options:
            return list(found.options)
        return list(asked.get("options") or ())

    def retryable(self, node):
        return node in self.scheme.nodes

    def repinnable(self):
        return True

    def reads(self, fact):
        return fact in self._read

    def wakes(self, facts):
        return tuple((name, (FACTS[name].wake or FACTS[name].read)(facts)) for name in self._named)

    def needs_host(self):
        return scheme_check.needs_host(self.scheme)

    def again_when(self):
        return self.scheme.again_when

    def on_end(self):
        return self.scheme.on_end

    def _wait(self, decision):
        found = self.scheme.nodes.get(decision.step) if isinstance(decision, Wait) else None
        return found if found is not None and found.kind == "wait" else None

    def waiting(self, decision):
        found = self._wait(decision)
        return found is not None and not found.interruptible

    def waits_on_fact(self, decision):
        found = self._wait(decision)
        if found is None or not found.until:
            return False
        calls, names = scheme_check._names(found.until)
        return any(name in FACTS and FACTS[name].kind == "live" for name in calls | names)

    def replies(self):
        return any(getattr(self._action(id), "consumes", "") == "replies" for id in self.scheme.nodes)

    def active_tokens(self, facts, entries):
        return interpret.active_tokens(self.scheme, facts, entries, self.live)
