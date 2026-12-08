"""Old and new decision compared (contract C6).

Equal means equal `Outcome(kind, node, options, reason)`. The only normalisations:
N1 node names go through the identity (node ids equal the old step names; an ask is named by the old key text);
N2 the old `Wait(<ask step>)` equals the new `Ask(<node>)`; the option keys of a plain ask (no keys in the old decision) are not
   compared, those of an ask made from a route or a limit are (as a set);
N3 the text of a `Wait` is not compared;
N4 the decision of a one-token journal is `decisions[0]`.
"""
from dataclasses import dataclass, fields, is_dataclass
from typing import Protocol

from singlepane.engine.ports import Facts
from tests.engine.golden import corpus, matrix, oracle


@dataclass(frozen=True)
class Outcome:
    kind: str       # step | wait | ask | end
    node: str
    options: tuple
    reason: str


@dataclass(frozen=True)
class Report:
    real: int               # real journals in the corpus
    synthetic: int          # synthetic journals in the corpus
    workflows: int          # registered workflows with synthetic and no real journals
    prefixes: int           # prefixes of the corpus
    profiles: int           # (prefix, profile) pairs compared
    differences: list


class Candidate(Protocol):
    def decide(self, workflow: str, facts: Facts, entries: list[dict]) -> Outcome: ...


CANDIDATES: dict[str, Candidate] = {}       # workflow -> candidate; filled by tasks 18-22, switched to shipped settings by 32-36


def from_old(decision) -> Outcome:
    """The outcome of an old decision (`Step`, `Wait`, `Ask`, `End`; the frozen or the live class)."""
    name, *values = oracle.as_tuple(decision)
    if name == "Step":
        return Outcome("step", values[0], (), "")
    if name == "Wait":
        return Outcome("wait", values[0], (), "")
    if name == "Ask":
        return Outcome("ask", values[0], tuple(values[1]), "")
    if name == "End":
        return Outcome("end", "", (), values[0])
    raise ValueError(f"not a decision: {decision!r}")


def outcome_of(decision) -> Outcome:
    """N4: a list of decisions (the tokens of a journal) is judged by its first."""
    if isinstance(decision, (list, tuple)) and not isinstance(decision, Outcome):
        decision = decision[0]
    return decision if isinstance(decision, Outcome) else from_old(decision)


def difference(old: Outcome, new: Outcome) -> str | None:
    """None when the two are equal under N1-N4, else what differs."""
    same = None
    if old.kind == "wait" and new.kind == "wait":
        same = True                                                       # N3
    elif old.kind == "wait" and new.kind == "ask":
        same = old.node == new.node                                       # N2
    elif old.kind == new.kind:
        same = old.node == new.node and old.reason == new.reason          # N1
        if same and old.kind == "ask" and old.options:                    # N2: keys of a route or a limit
            same = sorted(old.options) == sorted(new.options)
    return None if same else f"old {old} new {new}"


def run(candidates: dict, journals: list, cap: int = matrix.CAP) -> Report:
    real = [j for j in journals if j.source == "real"]
    synthetic = [j for j in journals if j.source == "synthetic"]
    only = {j.workflow for j in synthetic} - {j.workflow for j in real}
    steps = profiles = 0
    differences = []
    for journal in journals:
        old_workflow = candidate = None
        if journal.workflow in candidates:
            old_workflow, candidate = oracle.workflow(journal.workflow), candidates[journal.workflow]
        for length, entries in enumerate(corpus.prefixes(journal)):
            steps += 1
            if candidate is None:
                continue
            for number, facts in enumerate(matrix.profiles(entries, journal.workflow, cap)):
                profiles += 1
                old = from_old(oracle.decide(old_workflow, facts, entries))
                new = outcome_of(candidate.decide(journal.workflow, facts, entries))
                if found := difference(old, new):
                    differences.append(f"{journal.source} {journal.workflow}/{journal.name} prefix {length} profile {number}: {found}")
    return Report(len(real), len(synthetic), len(only & set(candidates)), steps, profiles, differences)


def summary(report: Report) -> str:
    return (f"golden: real journals {report.real}, synthetic journals {report.synthetic} over {report.workflows} workflows, "
            f"prefixes {report.prefixes}, differences {len(report.differences)}")


import tests.engine.golden.candidate  # noqa: E402,F401  (registers the staged schemes in CANDIDATES; needs the names above)
