"""A smaller `pr comments` for a test: the shipped scheme with every node but the kept ones disabled, and the edges and interrupts that
lead to or from a disabled node (a layer changes one leaf, `disabled = true` removes an entry of a lower layer)."""
from vataga import shipped
from pathlib import Path

from vataga.engine import settings

ENDS = ("done", "task closed")      # the end `stopped` is kept only by a caller that keeps an edge to it


def trimmed(keep=None, extra="", prefix="", drop=()):
    """The TOML of a layer: the nodes outside `keep` (and the ends) are disabled with what touches them; `extra` is appended as it is (the
    other leaves to set; `keep` is None: every node but `drop`); `prefix` is the table path of the workflow in that layer."""
    scheme = settings.load(None, machine_file=Path("/nonexistent/machine.toml"), shipped=shipped.DIR).scheme(None, "pr comments")
    kept = set(scheme.nodes) - set(drop) if keep is None else set(keep) | set(ENDS)      # `keep`: only these; `drop`: all but these
    path = f'{prefix}workflows."pr comments"'
    out = [f'[{path}.nodes."{id}"]\ndisabled = true\n' for id in scheme.nodes if id not in kept]
    out += [f'[{path}.edges."{e.id}"]\ndisabled = true\n' for e in scheme.edges if e.from_ not in kept or e.to not in kept and e.to != "@owner"]
    for one in scheme.interrupts:
        names = {one.to, getattr(one, "after_abort", "")}
        if not names - {""} <= kept:
            out.append(f'[{path}.interrupts."{one.id}"]\ndisabled = true\n')
    return "\n".join(out) + "\n" + extra
