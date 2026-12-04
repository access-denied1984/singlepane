"""The roles of a project as data: a graph of roles read from settings, and the decision on a role's result.

A preset is a table of roles, `[roles.<preset>.<role>]` in `defaults/workflow.toml` for the shipped ones,
`[role_presets.<preset>.<role>]` in the machine file or `harness.toml`, or a project's own `[roles.<role>]` table. A role:

    brief        a path in the config repository, else a shipped default `singlepane/defaults/roles/<file name>`
    pool_rule    how its profile is chosen: `POOL_RULES`
    model, effort  optional overrides for the role's session
    enabled      false: a chain role is skipped to its successor
    stand        true: the role's task holds a lease of the project's stand (port `stand`) for its time and the lease is
                 released when the task ends; the result counts for the head the task checked
    trigger      how the role starts: `chain` (after its predecessor `after`; no two chain roles share a predecessor),
                 `route` (a verdict of another role leads to it) or `event` (an event of the project starts it)
    after        the one chain role before it; none for the first
    verdicts     the results the role may end with, `[{name, effect}]`, `effect` positive | negative | neutral; the
                 board task's completion `metadata.verdict` must be one of them, else the attempt failed
    on           where each verdict leads: a role's name, `deliver`, `end` or `owner`; every verdict has an entry
    requires_edits  per verdict, the card edit operations (`settings/card_edits.py`) its result must carry,
                 `{verdict = ["narrow", "create"]}`; a result without them fails the attempt like a missing verdict
    round_limit  how many failed attempts or negative verdicts of the role are routed on before `on_limit`
    on_limit     the target after the limit, like an `on` target

No verdict name means anything to this module: a route is what the table says. `Graph` answers where a verdict leads
and `decide` turns a role's result into the next step. The core that drives the graph lives elsewhere; nothing here
starts a task.
"""
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import card_edits

DEFAULTS = Path(__file__).resolve().parent.parent / "defaults"
WORKFLOW_FILE = DEFAULTS / "workflow.toml"
BRIEFS = DEFAULTS / "roles"
DEFAULT_PRESET = "default"

EFFECTS = ("positive", "negative", "neutral")
TRIGGERS = ("chain", "route", "event")
CHAIN = "chain"
DELIVER, END, OWNER = "deliver", "end", "owner"
ENDS = (DELIVER, END, OWNER)             # targets that are no role
POOL_RULES = ("least_busy", "other_account")   # `assign.pick_pair`: the least busy pool; a pool other than the writer's
NAME = re.compile(r"[a-z][a-z0-9_-]*")
KEYS = {"brief", "pool_rule", "model", "effort", "enabled", "stand", "trigger", "after", "verdicts", "on", "round_limit",
        "on_limit", "requires_edits"}
DEFAULT_ROUND_LIMIT = 3


class RoleError(Exception):
    pass


@dataclass(frozen=True)
class Role:
    name: str
    brief: str
    verdicts: tuple             # the names; `effects` has their effects
    effects: dict = field(default_factory=dict)
    pool_rule: str = "least_busy"
    model: str | None = None
    effort: str | None = None
    enabled: bool = True
    stand: bool = False
    trigger: str = CHAIN
    after: str | None = None
    on: dict = field(default_factory=dict)
    round_limit: int = DEFAULT_ROUND_LIMIT
    on_limit: str = OWNER
    requires: dict = field(default_factory=dict)    # verdict -> the card edit operations its result must carry

    def effect(self, verdict):
        """`positive`, `negative` or `neutral`; a verdict the role does not have is neutral."""
        return self.effects.get(verdict, "neutral")

    def first(self, effect):
        """The first verdict of the role with this effect, or None: how a result that names no verdict (GitHub's review,
        a board completion with only `approved_commit`) is read as the role's own."""
        return next((verdict for verdict in self.verdicts if self.effect(verdict) == effect), None)


@dataclass(frozen=True)
class Outcome:
    """What a role's result leads to. `kind`: `route` (start `role`), `retry` (run `role` again), `deliver`, `end`
    (the graph is finished without a delivery), `owner` (the owner decides). `failed`: the attempt counts against the
    role's round limit."""
    kind: str
    role: str | None = None
    failed: bool = False


@dataclass(frozen=True)
class Graph:
    name: str
    roles: dict   # role name -> Role: the chain in the order of `after`, then the other roles

    def role(self, name):
        return self.roles[name]

    def chain(self):
        return tuple(role for role in self.roles.values() if role.trigger == CHAIN)

    def enabled(self):
        """The enabled roles of the chain."""
        return tuple(role for role in self.chain() if role.enabled)

    def first(self):
        return self.enabled()[0]

    def successor(self, name):
        """The enabled chain role after `name` (skipping disabled ones), None at the end."""
        names = [role.name for role in self.chain()]
        for follower in names[names.index(name) + 1:]:
            if self.roles[follower].enabled:
                return self.roles[follower]
        return None

    def resolved(self, name):
        """`name` itself when enabled, else the enabled chain role that takes its place (None: the chain ends)."""
        role = self.roles[name]
        return role if role.enabled else self.successor(name)

    def target(self, name):
        """`Outcome` of the target `name` (a role, `deliver`, `end` or `owner`)."""
        if name in ENDS:
            return Outcome(name)
        role = self.resolved(name)
        return Outcome(END) if role is None else Outcome("route", role.name)

    def route(self, name, verdict):
        """The `Outcome` the verdict of role `name` leads to."""
        return self.target(self.roles[name].on[verdict])

    def limit(self, name):
        return self.target(self.roles[name].on_limit)


def role_error(preset, message):
    return RoleError(f"role preset {preset}: {message}")


def parse_verdicts(preset, where, verdicts):
    """`(names, effects)` of a `verdicts` list of `{name, effect}` tables."""
    shape = f"{where}: verdicts is a non-empty list of {{ name, effect }} tables (effect: {', '.join(EFFECTS)}), "
    if not (isinstance(verdicts, list) and verdicts):
        raise role_error(preset, f"{shape}not {verdicts!r}")
    names, effects = [], {}
    for entry in verdicts:
        if not (isinstance(entry, dict) and set(entry) == {"name", "effect"}
                and isinstance(entry["name"], str) and NAME.fullmatch(entry["name"])):
            raise role_error(preset, f"{shape}not {entry!r}")
        if entry["effect"] not in EFFECTS:
            raise role_error(preset, f"{where}: verdict {entry['name']} has effect {entry['effect']!r}; the effects "
                                     f"are {', '.join(EFFECTS)}")
        if entry["name"] in effects:
            raise role_error(preset, f"{where}: verdict {entry['name']} is listed twice")
        names.append(entry["name"])
        effects[entry["name"]] = entry["effect"]
    return tuple(names), effects


def parse_requires(preset, where, table, verdicts):
    """`{verdict: (operation, ...)}` of a role's `requires_edits` table."""
    if not isinstance(table, dict):
        raise role_error(preset, f"{where}: requires_edits is a table of verdict = [operations], not {table!r}")
    found = {}
    for verdict, ops in table.items():
        if verdict not in verdicts:
            raise role_error(preset, f"{where}: requires_edits names {verdict!r}, which is not one of its verdicts")
        try:
            found[verdict] = card_edits.requirement(ops)
        except card_edits.CardEditError as error:
            raise role_error(preset, f"{where}: requires_edits.{verdict} is {error}") from None
    return found


def parse_role(preset, name, spec):
    if not isinstance(spec, dict):
        raise role_error(preset, f"role {name} is a table, not {spec!r}")
    if name in ENDS:
        raise role_error(preset, f"role name {name!r} is a target ({', '.join(ENDS)}), not a role")
    where = f"role {name}"
    unknown = sorted(set(spec) - KEYS)
    if unknown:
        raise role_error(preset, f"{where}: unknown key(s) {', '.join(unknown)}")
    brief = spec.get("brief")
    if not (isinstance(brief, str) and brief.strip()):
        raise role_error(preset, f"{where}: brief is a path in the config repository or a shipped default's file name")
    verdicts, effects = parse_verdicts(preset, where, spec.get("verdicts"))
    pool_rule = spec.get("pool_rule", "least_busy")
    if pool_rule not in POOL_RULES:
        raise role_error(preset, f"{where}: pool_rule is one of {', '.join(POOL_RULES)}, not {pool_rule!r}")
    trigger = spec.get("trigger", CHAIN)
    if trigger not in TRIGGERS:
        raise role_error(preset, f"{where}: trigger is one of {', '.join(TRIGGERS)}, not {trigger!r}")
    limit = spec.get("round_limit", DEFAULT_ROUND_LIMIT)
    if not (type(limit) is int and limit > 0):
        raise role_error(preset, f"{where}: round_limit is a positive integer, not {limit!r}")
    for key in ("enabled", "stand"):
        if type(spec.get(key, True)) is not bool:
            raise role_error(preset, f"{where}: {key} is true or false, not {spec[key]!r}")
    for key in ("model", "effort", "after", "on_limit"):
        if key in spec and not (isinstance(spec[key], str) and spec[key].strip()):
            raise role_error(preset, f"{where}: {key} is a non-empty string, not {spec[key]!r}")
    if "after" in spec and trigger != CHAIN:
        raise role_error(preset, f"{where}: only a chain role has `after`; a {trigger} role starts by its trigger")
    on = spec.get("on", {})
    if not isinstance(on, dict):
        raise role_error(preset, f"{where}: on is a table of verdict = <role> | {' | '.join(ENDS)}, not {on!r}")
    for verdict, target in on.items():
        if verdict not in verdicts:
            raise role_error(preset, f"{where}: on names {verdict!r}, which is not one of its verdicts")
        if not (isinstance(target, str) and target.strip()):
            raise role_error(preset, f"{where}: on.{verdict} is a role's name or one of {', '.join(ENDS)}, not {target!r}")
    for verdict in verdicts:
        if verdict not in on:
            raise role_error(preset, f"{where}: verdict {verdict} needs a route: on.{verdict} = <role> | "
                                     f"{' | '.join(ENDS)}")
    requires = parse_requires(preset, where, spec.get("requires_edits", {}), verdicts)
    return Role(name=name, brief=brief.strip(), verdicts=verdicts, effects=effects, pool_rule=pool_rule,
                model=spec.get("model"), effort=spec.get("effort"), enabled=spec.get("enabled", True),
                stand=spec.get("stand", False),
                trigger=trigger, after=spec.get("after"), on=dict(on), round_limit=limit,
                on_limit=spec.get("on_limit", OWNER), requires=requires)


def chain(preset, parsed):
    """The roles with the chain in the order of `after` first, then the rest; refused: an unknown target or
    predecessor, a cycle of `after`, two chain roles after one predecessor, no chain, a disabled route or event role
    as a target."""
    for role in parsed.values():
        if role.after is not None and (role.after not in parsed or parsed[role.after].trigger != CHAIN):
            raise role_error(preset, f"role {role.name} comes after {role.after!r}, which is not a chain role of the preset")
        for what, target in (*((f"on.{verdict}", target) for verdict, target in role.on.items()),
                             ("on_limit", role.on_limit)):
            if target not in ENDS and target not in parsed:
                raise role_error(preset, f"role {role.name}: {what} names {target!r}, which is not a role of the "
                                         f"preset (a role, {', '.join(ENDS)})")
            if target in parsed and parsed[target].trigger != CHAIN and not parsed[target].enabled:
                raise role_error(preset, f"role {role.name}: {what} names the disabled role {target!r}")
    chained = {name: role for name, role in parsed.items() if role.trigger == CHAIN}
    if not chained:
        raise role_error(preset, "no chain role: one role starts the work")
    for role in chained.values():
        seen, at = {role.name}, role.after
        while at is not None:
            if at in seen:
                raise role_error(preset, f"roles come after each other in a cycle ({' -> '.join(sorted(seen))}); "
                                         "a loop belongs in `on`, not in `after`")
            seen.add(at)
            at = chained[at].after
    followers = {}
    for role in chained.values():
        followers.setdefault(role.after, []).append(role.name)
    for after, names in followers.items():
        if len(names) > 1:
            what = "no predecessor (several first roles)" if after is None else f"the same predecessor {after!r}"
            raise role_error(preset, f"roles {', '.join(names)} have {what}; roles run one after another, "
                                     "there are no parallel roles")
    ordered, at = [], followers[None][0]
    while at is not None:
        ordered.append(at)
        at = followers.get(at, [None])[0]
    return {**{name: parsed[name] for name in ordered}, **{name: role for name, role in parsed.items()
                                                           if role.trigger != CHAIN}}


def parse_graph(preset, table):
    """The `Graph` of one preset's table of roles, refused when it is not a sound graph."""
    if not isinstance(table, dict) or not table:
        raise role_error(preset, "a table of roles, one table per role")
    for name in table:
        if not NAME.fullmatch(name):
            raise role_error(preset, f"role name {name!r} is lowercase letters, digits, - and _")
    graph = Graph(preset, chain(preset, {name: parse_role(preset, name, spec) for name, spec in table.items()}))
    if not graph.enabled():
        raise role_error(preset, "no role is enabled")
    return graph


def parse_presets(table):
    """`{preset: Graph}` of a `role_presets` table."""
    if not isinstance(table, dict):
        raise RoleError("role_presets is a table of presets")
    return {name: parse_graph(name, roles) for name, roles in table.items()}


def shipped():
    """The presets that ship with the package: `[roles.<preset>.<role>]` of `defaults/workflow.toml`."""
    with WORKFLOW_FILE.open("rb") as handle:
        return parse_presets(tomllib.load(handle)["roles"])


def brief_path(role, repo):
    """The role's brief file: `role.brief` in the config repository `repo`, else the shipped default of that file
    name. None when neither exists."""
    named = Path(repo) / role.brief
    if named.is_file():
        return named
    shipped_file = BRIEFS / Path(role.brief).name
    return shipped_file if shipped_file.is_file() else None


def check_briefs(graph, repo):
    for role in graph.roles.values():
        if brief_path(role, repo) is None:
            raise role_error(graph.name, f"role {role.name}: brief {role.brief} is neither in the config repository nor "
                                         "a shipped default")


def edits_problem(role, verdict, metadata):
    """Why the card edits of a result do not serve the verdict (malformed, or lacking an operation the verdict
    requires), or None."""
    try:
        edits = card_edits.parse(metadata)
    except card_edits.CardEditError as error:
        return str(error)
    lacking = card_edits.missing(role.requires.get(verdict, ()), edits)
    return f"the verdict {verdict} needs card edits: {', '.join(lacking)}" if lacking else None


def decide(graph, name, metadata, failures=0):
    """What the result of role `name` leads to. `metadata` is the completion's metadata; `failures` how many earlier
    attempts of this role failed or came back negative. A missing verdict, or one the role does not have, fails the
    attempt, and so does a result whose card edits are malformed or lack what the verdict requires
    (`requires_edits`): the role runs again until `round_limit` attempts have failed; the attempt that reaches it goes to the
    role's `on_limit`. A verdict whose effect is negative counts as a round and routes on until the limit; every
    other verdict goes where the role's `on` says, at any count."""
    role = graph.role(name)
    verdict = metadata.get("verdict") if isinstance(metadata, dict) else None
    if not isinstance(verdict, str) or verdict not in role.verdicts or edits_problem(role, verdict, metadata):
        if failures + 1 >= role.round_limit:
            return replace(graph.limit(name), failed=True)
        return Outcome("retry", name, failed=True)
    negative = role.effect(verdict) == "negative"
    if negative and failures + 1 > role.round_limit:
        return replace(graph.limit(name), failed=True)
    return replace(graph.route(name, verdict), failed=negative)
