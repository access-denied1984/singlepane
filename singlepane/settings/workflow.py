"""The workflow document of a project: the numbers that steer how its work flows, built in layers.

    shipped preset  <  the machine's `[defaults.workflow]`  <  the project's `[workflow]`

A layer is a table of `limits.<group>.<key>`, `delivery.<key>`, `grouping.<key>` and `merge.<key>` values and `[[reactions]]` rows
(core/reactions.py; a layer's rows replace the rows of the same events in the layers below, no other); the project's (and the machine's) table may also
name `preset = "<name>"`, the shipped preset the layers above it override. The presets are `defaults/workflow.toml`.
Every key has one entry in `SCHEMA` (its check); an unknown key or a value of the wrong type stops the load with the layer
and the key in the message. Each effective value remembers the layer it came from (`Workflow.layer`).

    `limits.events.*`      core/events.py: the retry of a failed event and how long a handled one stays in the inbox
    `limits.verify.*`      core/kanban_run.py: the fix tasks a failed project check gets
    `limits.board.*`       core/kanban_run.py: the board's retries and the unblocks of a crashed run
    `limits.workers.*`     core/workers.py: how long a worker process has to end
    `limits.run_events.*`  core/run_events.py: the ignored events a run remembers
    `limits.run_end.*`     core/run_end.py: the seconds one `on_run_end` command has and the passes a failing end is tried
    `limits.reconcile.*`   the sleep gap of the reconcile pass
    `limits.queue.*`       the order of a card the tracker gives no rank
    `delivery.grouping`    core/group_delivery.py: `epic` merges a card into its epic's group branch, `none` delivers each card alone
    `grouping.order`       core/group_delivery.py: the order members merge into a group branch: `epic` (the epic's blocker order) | `number`
    `queue.*`              core/queue_rule.py: the rule that picks what starts when a slot frees, and its kinds, tiebreak,
                           intake and sources
    `colleague_review.*`   core/queue_sources.py: which open PRs of colleagues become `colleague_review` entries (`select`:
                           `requested_reviewer` | `any_open_pr` | `team`) and what a new head does to the queued entry of
                           its PR (`on_head_change`: `supersede` | `keep`); `profile` pins the Hermes profile of the review run
                           (empty: the least busy eligible account, as for cards) and `role` names the file of the
                           config repository that holds the review role text (empty: the prompt of the cron job
                           `pr-review-colleagues`)
    `merge.*`              core/merge_condition.py: the merge condition, what a new push does to an approval and the roles
                           that run on the merged target (`after_merge`)
    `split.mode`           core/kanban_run.py: `ask` waits for the owner's Yes before the card edits of a result are written
                           through the tracker port (`approvals.gate`, action `split`); `auto` writes them at once
    `card_edits.*`         core/card_edits.py: what a `create` that names no `blocked_by` / `queue` takes: `blocked_by`
                           (`current`: the card of the run | `none`) and `queue` (`after_current` | `end` | `none`)
    `stop.running`         cli.py: what the owner's Stop does to running runs of the project: `finish` lets them end, `stop`
                           ends them through the single-card stop
    `reconcile.orphans`    core/orphans.py: what a confirmed-deleted card does to its run: `remove` cleans it up when every
                           safety check holds, `ask` only routes it to `orphans.on_unsafe`
    `orphans.on_unsafe`    core/orphans.py: where a run goes that is not removed (a check failed, `ask`, an end that kept
                           failing): a workflow target, `owner` | `orchestrator`
    `update.apply`         core/versions.py: when a version of singlepane installed after a merge into its own repository becomes
                           the one the command runs: `between_runs` (when singlepane is idle) | `manual` (`singlepane update --switch`)
    `stand.*`              core/stand_route.py: who hears of a stand lease the stand cannot confirm (`on_unknown`: a
                           workflow target; `owner` today, role targets come with the role routes)
"""
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

from ..core import orphan_route, queue_rule, queue_sources, reactions

DEFAULTS = Path(__file__).resolve().parent.parent / "defaults"
PRESETS_FILE = DEFAULTS / "workflow.toml"
DEFAULT_PRESET = "default"
NAME = re.compile(r"[a-z][a-z0-9_-]*")
PRESET_LAYER = "preset {name}"
MACHINE_LAYER = "machine defaults"
PROJECT_LAYER = "project {name}"


class WorkflowError(Exception):
    pass


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def integer(least):
    def check(value):
        if type(value) is not int or value < least:
            raise ValueError(f"an integer from {least}, not {value!r}")
        return value
    return check


def seconds(least, positive=False):
    def check(value):
        if not _number(value) or (value <= 0 if positive else value < 0):
            raise ValueError(f"a number of {'more than 0' if positive else 'at least 0'}, not {value!r}")
        return value
    return check


def choice(*names):
    def check(value):
        if value not in names:
            raise ValueError(f"one of {', '.join(names)}, not {value!r}")
        return value
    return check


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"a non-empty text, not {value!r}")
    return value


def optional_text(value):
    """A text, or the empty one: the setting is not set."""
    if not isinstance(value, str):
        raise ValueError(f"a text (empty: not set), not {value!r}")
    return value.strip()


def backoff(value):
    if not isinstance(value, (list, tuple)) or not value or not all(_number(item) and item > 0 for item in value):
        raise ValueError(f"a non-empty list of numbers of seconds above 0, not {value!r}")
    return tuple(value)


def requires(value):
    bad = ValueError(f"a list of non-empty lists of texts such as [[\"reviewer:go\"]], not {value!r}")
    if not isinstance(value, (list, tuple)) or not value:
        raise bad
    rows = []
    for row in value:
        if not isinstance(row, (list, tuple)) or not row or not all(isinstance(item, str) and item.strip() for item in row):
            raise bad
        rows.append(tuple(row))
    return tuple(rows)


def role_names(value):
    bad = ValueError(f"a list of role names (lowercase letters, digits, - and _) without repeats, not {value!r}")
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and NAME.fullmatch(item) for item in value) \
            or len(set(value)) != len(value):
        raise bad
    return tuple(value)


def on_reset(value):
    if not (isinstance(value, str) and re.fullmatch(r"owner|[a-z][a-z0-9_-]*:(delta|full)", value)):
        raise ValueError(f"owner, <role>:delta or <role>:full, not {value!r}")
    return value


def role_names(value):
    """The distinct roles of a list (`merge.after_merge`), in order; their existence is the configuration's check
    (`config.check_after_merge`), the roles of the project being unknown here."""
    bad = ValueError(f"a list of distinct role names such as [\"auditor\"], not {value!r}")
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item.strip() for item in value) \
            or len(set(value)) != len(value):
        raise bad
    return tuple(value)


def name_list(names, what, empty=False):
    """A list of distinct names out of `names` (non-empty unless `empty`)."""
    def check(value):
        if not isinstance(value, (list, tuple)) or (not value and not empty) \
                or any(not isinstance(item, str) or item not in names for item in value) or len(set(value)) != len(value):
            raise ValueError(f"a {'' if empty else 'non-empty '}list of distinct {what} from {', '.join(names)}, not {value!r}")
        return tuple(value)
    return check


# path -> check; the order is the order `workflow show` prints
SCHEMA = {
    "limits.events.backoff": backoff,
    "limits.events.max_failures": integer(1),
    "limits.events.alarm_after": integer(1),
    "limits.events.keep_done": seconds(0),
    "limits.verify.max_fixes": integer(0),
    "limits.board.max_crash_unblocks": integer(0),
    "limits.board.max_retries": integer(0),
    "limits.workers.grace": seconds(0),
    "limits.workers.kill_wait": seconds(0),
    "limits.run_events.ignored_kept": integer(1),
    "limits.run_end.timeout": seconds(0, positive=True),
    "limits.run_end.retries": integer(1),
    "limits.reconcile.gap_factor": seconds(0, positive=True),
    "limits.queue.order_fallback": choice("number", "created"),
    "delivery.grouping": choice("epic", "none"),
    "grouping.order": choice("epic", "number"),
    "queue.rule": choice(*queue_rule.RULES),
    "queue.kinds": name_list(queue_rule.KIND_NAMES, "kinds"),
    "queue.tiebreak": choice(*queue_rule.TIEBREAKS),
    "queue.intake": choice(*queue_rule.INTAKES),
    "queue.sources": name_list(queue_rule.KIND_NAMES, "kinds", empty=True),
    "colleague_review.select": choice(*queue_sources.SELECTS),
    "colleague_review.on_head_change": choice(*queue_sources.HEAD_CHANGES),
    "colleague_review.profile": optional_text,
    "colleague_review.role": optional_text,
    "merge.mode": choice("ask", "auto"),
    "merge.approver": choice("github", "run"),
    "merge.requires": requires,
    "merge.after_merge": role_names,
    "merge.after_push": choice("reset", "keep_if_clean_base_merge"),
    "merge.on_reset": on_reset,
    "split.mode": choice("ask", "auto"),
    "card_edits.blocked_by": choice("current", "none"),
    "card_edits.queue": choice("after_current", "end", "none"),
    "stand.on_unknown": choice("owner"),
    "stop.running": choice("finish", "stop"),
    "reconcile.orphans": choice("ask", "remove"),
    "orphans.on_unsafe": choice(*orphan_route.TARGETS),
    "update.apply": choice("between_runs", "manual"),
}
PATHS = tuple(SCHEMA)
REACTIONS = "reactions"     # the `[[reactions]]` rows (core/reactions.py): a list of tables, not a value of `SCHEMA`
SECTIONS = {".".join(path.split(".")[:n]) for path in PATHS for n in range(1, len(path.split(".")))}


def flatten(table, layer, prefix=""):
    """`{path: value}` of one layer's table, each value checked; the layer and the key are in every error."""
    if not isinstance(table, dict):
        raise WorkflowError(f"workflow: {layer}: {prefix or 'the workflow table'} must be a table, not {table!r}")
    found = {}
    for key, value in table.items():
        path = f"{prefix}.{key}" if prefix else key
        if path == REACTIONS:
            found[path] = reactions.parse(value, layer)
        elif path in SECTIONS:
            found.update(flatten(value, layer, path))
        elif path in SCHEMA:
            try:
                found[path] = SCHEMA[path](value)
            except ValueError as error:
                raise WorkflowError(f"workflow: {layer}: {path} must be {error}") from None
        else:
            raise WorkflowError(f"workflow: {layer}: unknown key {path}")
    return found


class Workflow:
    """The effective document: `values` by dotted path, `layers` by dotted path, and the groups as attributes
    (`workflow.limits.events.max_failures`, `workflow.merge.mode`)."""

    def __init__(self, preset, values, layers):
        self.preset, self.values, self.layers = preset, dict(values), dict(layers)
        self.reactions = self.values.pop(REACTIONS, ())
        for root in ("limits", "delivery", "grouping", "queue", "colleague_review", "merge", "split", "card_edits", "stand", "stop", "reconcile", "orphans", "update"):
            setattr(self, root, self._tree(root))

    def _tree(self, root):
        node = SimpleNamespace()
        for path, value in self.values.items():
            parts = path.split(".")
            if parts[0] != root:
                continue
            here = node
            for part in parts[1:-1]:
                if not hasattr(here, part):
                    setattr(here, part, SimpleNamespace())
                here = getattr(here, part)
            setattr(here, parts[-1], value)
        return node

    def layer(self, path):
        return self.layers[path]

    def rows(self):
        """`[(path, value, layer)]` in the order of `SCHEMA`."""
        return [(path, self.values[path], self.layers[path]) for path in PATHS]

    def as_json(self):
        def plain(value):
            return [plain(item) for item in value] if isinstance(value, (tuple, list)) else value
        return {path: {"value": plain(value), "layer": layer} for path, value, layer in self.rows()}


def shipped(file=PRESETS_FILE):
    """`{preset name: {path: value}}` of the presets that ship; a preset holds every key."""
    with Path(file).open("rb") as handle:
        raw = tomllib.load(handle)
    presets = {}
    for name, table in raw.get("presets", {}).items():
        values = flatten(table, PRESET_LAYER.format(name=name))
        lacking = [path for path in PATHS if path not in values]
        if lacking:
            raise WorkflowError(f"workflow: {PRESET_LAYER.format(name=name)}: lacks {', '.join(lacking)}")
        presets[name] = values
    return presets


def _preset_name(table, layer):
    name = table.get("preset")
    if name is not None and not (isinstance(name, str) and name.strip()):
        raise WorkflowError(f"workflow: {layer}: preset must be the name of a preset, not {name!r}")
    return name


def check(table, layer):
    """Refuse one layer's table with a wrong key or value, before another layer can overlay it."""
    _preset_name(table, layer)
    flatten({key: value for key, value in table.items() if key != "preset"}, layer)


def build(machine=None, project=None, project_name=None, presets=None):
    """The document of one project (`project_name`), or of the machine alone (no `project`): the preset the project's
    table names, else the machine's, else `default`; then the machine's layer; then the project's."""
    presets = shipped() if presets is None else presets
    machine, project = machine or {}, project or {}
    machine_layer = MACHINE_LAYER
    project_layer = PROJECT_LAYER.format(name=project_name)
    named = _preset_name(project, project_layer) if project_name else None
    named = named or _preset_name(machine, machine_layer) or DEFAULT_PRESET
    if named not in presets:
        where = project_layer if _preset_name(project, project_layer) else machine_layer
        raise WorkflowError(f"workflow: {where}: preset {named!r} is not a preset; the presets are "
                            f"{', '.join(sorted(presets))}")
    values = dict(presets[named])
    layers = dict.fromkeys(values, PRESET_LAYER.format(name=named))
    for layer, table in ((machine_layer, machine), *(((project_layer, project),) if project_name else ())):
        found = flatten({key: value for key, value in table.items() if key != "preset"}, layer)
        if REACTIONS in found:      # a layer's rows replace the rows of the same events only
            found[REACTIONS] = reactions.overlay(values.get(REACTIONS, ()), found[REACTIONS])
        values.update(found)
        layers.update(dict.fromkeys(found, layer))
    short = values["limits.events.max_failures"] - 1 - len(values["limits.events.backoff"])
    if short > 0:
        raise WorkflowError(
            f"workflow: limits.events.backoff ({layers['limits.events.backoff']}) has {len(values['limits.events.backoff'])} "
            f"delays but limits.events.max_failures ({layers['limits.events.max_failures']}) = "
            f"{values['limits.events.max_failures']} needs {values['limits.events.max_failures'] - 1}")
    return Workflow(named, values, layers)
