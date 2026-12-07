"""The facts a result counts only for (`per`), and the digest of the work an entry recorded."""
import hashlib


def work_digest(triples):
    """A short digest of the (thread id, comment id, updated) triples, order-free; "" when there are none."""
    if not triples:
        return ""
    return hashlib.sha256("\n".join("\0".join(map(str, t)) for t in sorted(triples)).encode()).hexdigest()[:16]


def new_work(needs_work, journal):
    """The triples of `needs_work` the snapshot of the round's last entry that has one does not hold (all when none has)."""
    snapshot = next((e["snapshot"] for e in reversed(journal) if "snapshot" in e), {})
    return tuple(t for t in needs_work if (snapshot.get(t[0]) or {}).get(t[1]) != t[2])


PER = {      # fact -> its value now, from the facts and the round's entries
    "head": lambda facts, journal: facts.head,
    "commit": lambda facts, journal: facts.commit,
    "threads": lambda facts, journal: work_digest(new_work(facts.needs_work, journal)),
}
RECORDED = {"threads": lambda facts, journal: ""}      # what an entry records instead: its generation's work is its snapshot


def entry_value(entry, fact):
    """The value of `fact` an entry recorded (`head` has its own key)."""
    return entry.get("head") if fact == "head" else (entry.get("per") or {}).get(fact)


def recorded_value(fact, facts, journal):
    return RECORDED.get(fact, PER[fact])(facts, journal)
