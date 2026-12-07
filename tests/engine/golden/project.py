"""A journal reduced to the decision-relevant sequence, so that a test compares the old engine and the scheme engine."""


def names(options):
    """The option names of an ask given as a list (of names or of `{id}` tables) or as a table keyed by name."""
    if isinstance(options, dict):
        return tuple(sorted(options))
    return tuple(sorted(o["id"] if isinstance(o, dict) else o for o in options or ()))


def project(entries):
    """`(step | started | asked | ended | action, node, result)` per entry that decides; the rest is bookkeeping."""
    out = []
    for entry in entries:
        if "step" in entry:
            node = entry["step"]
            if "answer" in entry:                                   # shape (b): the answer, the reason in `result`
                out.append(("action", node, entry["answer"]))
            elif entry.get("source") == "owner" and ": " in node:   # shape (c): `<node>: <reason>`, the answer in `result`
                out.append(("action", node.partition(": ")[0], entry.get("result")))
            elif "action" in entry:
                out.append(("action", node, entry["action"]))
            else:
                out.append(("step", node, entry.get("result")))
        elif "started" in entry:
            out.append(("started", entry["started"], None))
        elif "asked" in entry:
            out.append(("asked", entry["asked"], names(entry.get("options"))))
        elif "ended" in entry:
            out.append(("ended", None, entry["ended"]))
    return out
