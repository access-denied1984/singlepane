"""The surfaces of a repository's live check (`live_check.surfaces.<f>`) and which of them a round uses."""
from dataclasses import dataclass, replace

from . import cel, interpret, targets
from .scheme_check import _walk
from .vocabulary import TOUCHED


@dataclass(frozen=True)
class Surface:
    name: str
    stand: str
    tools: tuple[str, ...]
    instructions: str
    env: dict[str, str]         # NAME -> "{file:PATH}"
    when: str = ""              # unset: always chosen


def _names(loaded, head):
    prefix = tuple(head.split(".")) + ("live_check", "surfaces")
    return {parts[len(prefix)] for parts in loaded.segments.values() if len(parts) > len(prefix) + 1 and parts[:len(prefix)] == prefix}


def configured(loaded, repository):
    """The surfaces of `repository`: `repository_defaults` laid under `repositories.<repository>`, leaf by leaf; sorted by name."""
    defaults, own = "repository_defaults", f"repositories.{repository}"
    found = []
    for name in sorted(_names(loaded, defaults) | _names(loaded, own)):
        def read(key, default=None):
            return loaded.value(f"{own}.live_check.surfaces.{name}.{key}", loaded.value(f"{defaults}.live_check.surfaces.{name}.{key}", default))
        env = {**loaded.table(f"{defaults}.live_check.surfaces.{name}.env"), **loaded.table(f"{own}.live_check.surfaces.{name}.env")}
        found.append(Surface(name, read("stand", "") or "", tuple(read("tools", []) or ()), read("instructions", "") or "", env, read("when", "") or ""))
    return found


def tags_of(selection):
    """The effective tags of the selected scenarios, `@` stripped, sorted, unique."""
    return tuple(sorted({tag.lstrip("@") for scenario in selection.scenarios for tag in scenario.tags}))


def _names_touched(text):
    return any((isinstance(node, cel.Call) and node.name == TOUCHED) or (isinstance(node, cel.Name) and node.parts[0] == TOUCHED)
               for node in _walk(cel.parse(text)))


def _with_paths(ctx, facts):
    """`facts` with the paths its head changes, read as `works_on.with_changed_paths` would (the flow did not read them)."""
    engine = ctx.engine
    head = facts.commit or facts.head
    base = facts.wanted or facts.target or facts.base
    if not (base and head):
        return facts
    base_from = ctx.loaded.workflow_value(engine.repository, ctx.flow.name, "base_from", "remote")
    ref = targets.ref_of(ctx.loaded.repository_value(engine.repository, "remote"), base, base_from)
    return replace(facts, changed_paths=tuple(engine.git.changed_paths(ref, head)))


def choose(ctx, selection):
    """`(chosen, reasons)`: the surfaces whose `when` holds (no `when`: always), sorted by name; a condition that does not evaluate to a
    bool chooses nothing and its reason is returned (fails closed)."""
    surfaces = configured(ctx.loaded, ctx.engine.repository)
    facts = replace(ctx.facts, scenario_tags=tags_of(selection))
    if not facts.changed_paths and any(s.when and _names_touched(s.when) for s in surfaces):
        facts = _with_paths(ctx, facts)
    env = interpret.Env(facts)
    chosen, reasons = [], []
    for surface in surfaces:
        if not surface.when:
            chosen.append(surface)
            continue
        try:
            answer = cel.evaluate(cel.parse(surface.when), env)
        except cel.CelError as error:
            reasons.append(f"surface {surface.name}: when is not evaluated: {error}")
            continue
        if answer is True:
            chosen.append(surface)
        elif answer is not False:
            reasons.append(f"surface {surface.name}: when is not a condition (it gave {type(answer).__name__})")
    return chosen, reasons


def env_conflicts(chosen, general):
    """Name every conflicting setting without reading the referenced files."""
    refs = {}
    for name, ref in general.items():
        refs.setdefault(name, []).append((f"live_check.env.{name}", ref))
    for surface in chosen:
        for name, ref in surface.env.items():
            refs.setdefault(name, []).append((f"live_check.surfaces.{surface.name}.env.{name}", ref))
    return sorted(key for entries in refs.values() if len({ref for _, ref in entries}) > 1 for key, _ in entries)


def text(ctx, chosen, stands, unavailable, folder):
    """Describe the chosen surfaces without exposing their environment values."""
    from . import run, stand_actions
    sections = []
    for surface in chosen:
        lines = [f"### Surface {surface.name}"]
        if surface.instructions:
            lines.append(run.read_live_instructions(ctx, surface.instructions, f"live_check.surfaces.{surface.name}.instructions", folder))
        if surface.stand in unavailable:
            lines.append(f"unavailable: {surface.stand} did not come up")
        else:
            for stand in stands:
                if stand.get("stand") == surface.stand or stand.get("stand") == stand_actions.surface_id(surface.stand):
                    lines.append(f"stand {surface.stand}, slot {stand['slot']}")
                    lines.extend(f"{key}={value}" for key, value in sorted(stand.get("outputs", {}).items()))
        if surface.env:
            lines.append("Variables: " + ", ".join(sorted(surface.env)))
        sections.append("\n".join(lines))
    return "\n\n" + "\n\n".join(sections) + "\n" if sections else ""


def env(ctx, chosen):
    """Read the chosen surfaces' variables, naming the setting on failure."""
    from . import run
    found = {}
    for surface in chosen:
        found.update(run.read_live_env(surface.env, f"live_check.surfaces.{surface.name}.env"))
    return found
