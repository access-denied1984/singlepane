"""The facts a result counts only for (`per`), and the digest of the work an entry recorded."""
import hashlib
from dataclasses import dataclass
from typing import Callable


def work_digest(triples):
    """A short digest of the (thread id, comment id, updated) triples, order-free; "" when there are none."""
    if not triples:
        return ""
    return hashlib.sha256("\n".join("\0".join(map(str, t)) for t in sorted(triples)).encode()).hexdigest()[:16]


def new_work(needs_work, journal):
    """The triples of `needs_work` the snapshot of the round's last entry that has one does not hold (all when none has)."""
    snapshot = next((e["snapshot"] for e in reversed(journal) if "snapshot" in e), {})
    return tuple(t for t in needs_work if (snapshot.get(t[0]) or {}).get(t[1]) != t[2])


@dataclass(frozen=True)
class Per:
    """A fact a result may count only for: its `value` now (from the facts and the round's entries), what an entry `recorded` instead (None: the value
    itself) and whether an owner's answer to a question is refused when it changed (`answers_stale`; `setup` is not: the step runs again after the answer)."""
    value: Callable
    recorded: Callable | None = None
    answers_stale: bool = True
    applies: Callable = lambda facts: True       # (facts) -> whether an entry records the fact at all (`setup`: only where the repository has a command)
    at_end: bool = False                         # a role changes it by its work (`commit`): its result records the value at its end, not at its start

    def __call__(self, facts, journal):
        return self.value(facts, journal)

    def recorded_value(self, facts, journal):
        return (self.recorded or self.value)(facts, journal)


PER = {      # fact -> its registry entry
    "head": Per(lambda facts, journal: facts.head),
    "commit": Per(lambda facts, journal: facts.commit, at_end=True),
    "threads": Per(lambda facts, journal: work_digest(new_work(facts.needs_work, journal)), lambda facts, journal: ""),      # an entry records "": its generation's work is its snapshot
    "setup": Per(lambda facts, journal: facts.setup_mark, answers_stale=False, applies=lambda facts: not facts.no_setup),
    "members": Per(lambda facts, journal: facts.members_set),
}


def entry_value(entry, fact):
    """The value of `fact` an entry recorded (`head` has its own key)."""
    return entry.get("head") if fact == "head" else (entry.get("per") or {}).get(fact)


def recorded_value(fact, facts, journal):
    return PER[fact].recorded_value(facts, journal)
