"""The `Flow` facade (C3): what the engine asks of a workflow, whatever it is made of.

`run`, `inbox` and the daemon read a workflow only through these methods; `decide.Workflow` (the settings' `steps` list) implements them,
a scheme-built flow will too. A `node` is a step name of the list (an action or a role); a `fact` is a key of `per.PER` or a Facts attribute.
"""
from typing import Protocol, runtime_checkable

from .decisions import Decision, End
from .ports import Facts


@runtime_checkable
class Flow(Protocol):
    name: str                                                    # the workflow's name

    def decisions(self, facts: Facts, entries: list[dict]) -> list[Decision]: ...      # never empty
    def round_of(self, facts: Facts, entries: list[dict]) -> tuple[list[dict], End | None]: ...   # the entries of the round now, the End when none starts
    def node_kind(self, node: str) -> str | None: ...           # a key of `run.KINDS`; None: no such node
    def role_of_node(self, node: str) -> str: ...               # the role a role node runs, "" otherwise
    def per_facts(self) -> tuple[str, ...]: ...                 # the `per` facts any node lists
    def per_of(self, node: str) -> tuple[str, ...]: ...         # the `per` facts this node is listed under
    def per_first(self, fact: str) -> str: ...                  # the first node listed under the `per` fact ("" none)
    def approver_of(self, node: str) -> str: ...                # the ask node that approves this action ("" when the workflow has none)
    def approves(self, node: str) -> str: ...                   # "head" | "target"
    def consumes(self, node: str) -> str: ...                   # the result field the node uses ("draft", "replies", "")
    def auto_yes(self, node: str) -> str: ...                   # the repository setting that passes an ask ("" none)
    def tags(self, node: str) -> frozenset[str]: ...
    def delivering(self, node: str) -> bool: ...                # the node delivers the work (task 25c replaces it by a tag)
    def own_options(self, node: str, asked: dict) -> list[str]: ...    # the question's own options (inbox)
    def retryable(self, node: str) -> bool: ...
    def repinnable(self) -> bool: ...
    def reads(self, fact: str) -> bool: ...                     # a live fact one of its conditions or waits names
    def wakes(self, facts: Facts) -> tuple: ...                 # values of the live facts its conditions name, for the daemon's fingerprint
    def needs_host(self) -> tuple[str, ...]: ...                # `CodeHost` methods its actions and live facts call
    def again_when(self) -> str: ...
    def on_end(self) -> str: ...                                # the action run once when the round ends ("" none)
    def waiting(self, decision: Decision) -> bool: ...          # a hold at a wait that blocks the "after" interrupts
    def waits_on_fact(self, decision: Decision) -> bool: ...    # a hold on a live fact (a notice, the branch is released)
    def replies(self) -> bool: ...                              # lists an action that posts per-thread replies
    def active_tokens(self, facts: Facts, entries: list[dict]) -> list[str]: ...


def tagged(flow: Flow, entries: list[dict], tag: str, result: str | None = None) -> list[dict]:
    """The `step` entries whose node carries `tag` (and `result`, when given), oldest first."""
    return [e for e in entries if "step" in e and tag in flow.tags(e["step"]) and (result is None or e.get("result") == result)]
