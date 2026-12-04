"""The machine configuration: subscription pools, tiers and limits (`~/.config/singlepane/machine.toml`)."""
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from ..adapters.forgejo import workflow_data
from ..accounts import assign
from ..accounts.governor import CREDITS_DEFAULT, Limits, check_credits
from ..core import actions, language as texts
from . import roles as role_data, workflow as workflow_doc

MACHINE_DIR = "singlepane"
MACHINE_FILE = "machine.toml"


def machine_dir(home=None):
    """`~/.config/singlepane`: the machine file and every sibling file (controls, mode, host lists, backups) live in it."""
    return (Path.home() if home is None else Path(home)) / ".config" / MACHINE_DIR


def default_path(home=None):
    return machine_dir(home) / MACHINE_FILE


# The config repository holds what is the same on every machine: pools, tiers and limits in `harness.toml`, the
# per-project settings in `projects/<name>.toml`, the roles and the rules. The machine's own file only adds and
# overrides. It is named by `SINGLEPANE_CONFIG`, else `HARNESS_CONFIG`, else the machine file's `config_repo`; without
# a valid one nothing starts.
ENV_CONFIG = "SINGLEPANE_CONFIG"
ENV_CONFIG_OLD = "HARNESS_CONFIG"
_active = None   # the repository the last `load` resolved: later calls in the same process use the same one
SHARED_FILE = "harness.toml"
# Per-project settings that are not machine facts (tracker, target, delivery, areas, labels, review_free, verify,
# prepare, notes, ...). The machine file's [projects.<name>] overrides any key of it and adds the machine facts (repo
# path, token file, commit identity). A project file without a matching machine entry is a project this machine does
# not run.
PROJECTS_FOLDER = "projects"


class ConfigError(Exception):
    pass


def machine_value(path, key):
    """`key` of the machine file at `path`, None when the file or the key is absent."""
    try:
        with Path(path).expanduser().open("rb") as handle:
            return tomllib.load(handle).get(key)
    except FileNotFoundError:
        return None


def resolve_repo(named=None, machine_path=None, environ=None):
    """The config repository: `named`, else `SINGLEPANE_CONFIG`, else `HARNESS_CONFIG`, else `config_repo` of the
    machine file. A missing or wrong one is a `ConfigError` that says what to set, never an empty configuration."""
    environ = os.environ if environ is None else environ
    machine_path = default_path() if machine_path is None else machine_path
    value = named or environ.get(ENV_CONFIG) or environ.get(ENV_CONFIG_OLD) or machine_value(machine_path, "config_repo")
    if not value:
        raise ConfigError(f"no config repository: set {ENV_CONFIG} (or {ENV_CONFIG_OLD}) or `config_repo` in {machine_path} to the folder "
                          "that holds harness.toml, projects/, roles/ and the rules")
    if not isinstance(value, (str, os.PathLike)):
        raise ConfigError(f"config_repo is a folder path, not {value!r}")
    repo = Path(value).expanduser()
    if not repo.is_dir():
        raise ConfigError(f"the config repository {repo} is not a folder: fix {ENV_CONFIG} (or {ENV_CONFIG_OLD}) or `config_repo` in {machine_path}")
    lacking = [name for name, there in ((SHARED_FILE, (repo / SHARED_FILE).is_file()),
                                        (f"{PROJECTS_FOLDER}/", (repo / PROJECTS_FOLDER).is_dir())) if not there]
    if lacking:
        raise ConfigError(f"{repo} is not a complete config repository: it lacks {' and '.join(lacking)}")
    return repo


def config_repo(machine_path=None):
    """The config repository this process works with (the one `load` resolved, else resolved now)."""
    return _active if _active is not None else resolve_repo(machine_path=machine_path)


CLIENTS = {"claude", "codex"}
KINDS = {"subscription", "endpoint"}
ROLES = {"worker", "reviewer", "qa"}
ENDPOINT_CLIENT = "local"     # the family of an endpoint pool: it differs from every subscription client


@dataclass(frozen=True)
class Pool:
    name: str
    client: str
    binary: str
    env: dict = field(default_factory=dict)
    profile: str | None = None   # the Hermes profile that runs on this account; none: the pool takes no cards
    kind: str = "subscription"   # "endpoint": a model with no limit windows, open while `check_url` answers (endpoint.py)
    check_url: str | None = None      # endpoint pools: the OpenAI-compatible base URL; `<check_url>/models` is read
    check_key_file: str | None = None   # endpoint pools: file holding the bearer key
    check_timeout: float = 5.0        # endpoint pools: seconds the check may take
    concurrency: int | None = None    # tasks the pool holds at once; none: no cap (an endpoint pool: 1 unless set)
    roles: tuple | None = None        # the roles the pool may take (ROLES); none: all
    by_name_only: bool = False       # this pool is selected only by an explicit profile name
    credits: str = CREDITS_DEFAULT   # may the pool go on drawing paid credits past its plan limits: "deny" | "allow"

    def __post_init__(self):
        if self.kind == "endpoint" and self.concurrency is None:
            object.__setattr__(self, "concurrency", 1)


@dataclass(frozen=True)
class Project:
    """A project this machine runs epics for; its issues are epics `<key>-<number>`."""
    name: str
    repo: str
    key: str
    target: str = "master"
    identity: str | None = None
    utc: bool = False
    detail: str = "minimal"         # owner messages: "minimal" (work) or "full" (home)
    delivery: str = "push"          # "push": merge into the target; "pr": push a branch and open a pull request;
    #                                 "local": merge into the local target branch, no remote (local_delivery.py);
    #                                 "preview": the tick shows the plan and acts on nothing (delivery.py)
    review_free: tuple = ()         # path prefixes: a task whose changes all lie under them needs no review
    prepare: str | None = None      # shell command the harness runs once in a new task worktree before its worker starts
    on_run_end: tuple = ()          # shell commands run, in order, in the worktree of a run that ended (merged, declined,
    #                                 removed): at least once, so each must be safe to run again (core/run_end.py)
    card_forbidden: tuple = ()      # words a card must not contain (the project's tracker rules), checked before the critic
    card_max_lines: int | None = 40  # a card longer than this goes back to the architect (None: no limit)
    remote: str = ""                # the Git remote a push goes to (a hook reads it with `singlepane project-setting`): empty = none; a local
    #                                 delivery never touches one
    commit_author: str | None = None  # `Name <email>` the harness commits and merges as (falls back to `identity`)
    deliveries: dict = field(default_factory=dict)   # name -> path prefixes: what a live check is for (group_delivery.delivery_of)
    allocations: str | None = None  # base URL of the server that hands out Allocations for the step; none: no server
    allocations_token_file: str | None = None
    allocation_policy: str | None = None   # the policy id (UUID) an Allocation of the step is asked under
    allocation_scope: dict = field(default_factory=dict)   # `requestedScope` of that request: {resourceSelectors, actions}
    allocation_resources: list = field(default_factory=list)   # `initialResources` of that request: what the server hands out
    stand: dict = field(default_factory=dict)   # the stand of the step `qa`: `adapter` (a name of port `stand`) and its options;
    #                                             empty: the old `allocation*` keys above, read until they are migrated
    skip_labels: tuple = ()         # tracker labels of another team's cards (e.g. frontend): never started from an epic
    verify: str | None = None       # shell command the harness runs on a task's HEAD before accepting its DONE
    regenerate_on_conflict: tuple = ()   # [{paths: (glob, ...), command}]: a merge conflicting only in these generated files is
    #                                      finished by the command, without a worker (core/regenerate.py)
    comments: bool | list = True    # True: every kind; False: none; a list of kinds: design, decision, accepted, delivered
    branch_type: str = "feat"       # PR branch `<branch_type>/<key>-<n>/<slug>` (delivery = "pr")
    areas: tuple = ()               # PR reviewers by changed path: [{name, paths, reviewers}] (pr_rules.py)
    labels: tuple = ()              # PR labels by touched areas: [{label, requires, forbids}]
    tracker: str = "forgejo"
    token_file: str | None = None
    project_id: str | None = None   # the tracker project the cards live in (a tracker plugin)
    api: str | None = None          # the tracker API base URL, when it is not the default
    ca_file: str | None = None
    notes: str | None = None        # appended to every worker brief: how to run the tests, local quirks
    items: dict = field(default_factory=lambda: item_settings({}))
    actions: dict = field(default_factory=lambda: action_settings({}))
    language: dict = field(default_factory=lambda: language_settings({}))   # the language of each audience's texts
    messages: dict = field(default_factory=dict)
    statuses: dict = field(default_factory=dict)   # tracker column slug per event: started, pr_open, fix, published, merged
    issue_readiness: str = "assigned_ready"     # GitHub Issues: "assigned_ready" (the executor is assigned) | "ready" (status alone)
    issue_status_mode: str = "labels"           # GitHub Issues: status from one `status/*` label | "native" (Project status)
    issue_statuses: dict = field(default_factory=dict)   # semantic status (idea, ready, working, review, done, not_planned) -> name
    issue_ready_label: str = "ready-for-work"   # GitHub Issues, native mode: the explicit dispatch label
    not_planned_settles: bool = False           # GitHub Issues: an issue closed as not planned settles the cards it blocks
    issue_graph_page_size: int = 100            # GitHub Issues: rows per page of a list read (1..100)
    tracker_notifications: str = "provider"     # "provider": the tracker's own notifications are an input | "none": not an input
    tracker_public: bool = False                # the tracker is public: outgoing text is checked against the private-name list
    discussion_profile: str | None = None       # the Hermes profile an owner's discussion draft of this project opens on (core/discussion.py);
    #                                             none: the machine's own `discussion_profile`
    poll_every: int = 300                       # seconds between two polls of the cards of the queued epics and the runs (core/card_poll.py)
    merge_approval: str = "github"              # deprecated, `[workflow.merge] approver` replaces it while it sets none: "github" | "run_review"
    merge_approval_set: bool = False            # the machine file or projects/<name>.toml sets `merge_approval` itself (the doctor reports it)
    role_preset: str = role_data.DEFAULT_PRESET   # the preset of roles the project runs (`role_presets`, machine file or harness.toml)
    roles: role_data.Graph = field(default_factory=lambda: role_data.shipped()[role_data.DEFAULT_PRESET])   # its graph; a
    #                                 project's own `[roles.<role>]` table replaces the preset (settings/roles.py)
    workflow: workflow_doc.Workflow = field(default_factory=workflow_doc.build)   # its limits and merge settings: the shipped
    #                                 preset, the machine's `[defaults.workflow]`, its `[workflow]` (settings/workflow.py)


@dataclass(frozen=True)
class Machine:
    pools: dict
    tiers: dict
    limits: Limits
    projects: dict = field(default_factory=dict)
    owner_channel: str | None = None   # `hermes send -t` target
    tracker_plugins: tuple = ()        # modules that register more trackers (`trackers = [...]`)
    retro: dict = field(default_factory=dict)
    review_other_account: str = assign.OTHER_ACCOUNT_DEFAULT   # `[review] other_account`: "prefer" | "require"
    language: dict = field(default_factory=lambda: language_settings({}))   # `[language]` of the machine and harness.toml
    role_presets: dict = field(default_factory=role_data.shipped)   # preset name -> role graph: the shipped ones, then `[role_presets]`
    event_workers: int = 2             # `event_workers`: events of different lock keys handled at once (machine only)
    workflow: workflow_doc.Workflow = field(default_factory=workflow_doc.build)   # the document where no project is in
    #                                    reach: the shipped preset under `[defaults.workflow]` (machine-wide stop, reconcile)
    reconcile_every: int = 15          # `reconcile_every`: minutes between two reconciles of the timer (machine only)
    discussion_profile: str | None = None   # the machine's default profile of a discussion draft; a project's own wins


PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def check_profile_name(where, value):
    """A Hermes profile name as a discussion draft names it: a plain name, never a path or a command."""
    if not (isinstance(value, str) and PROFILE_NAME.fullmatch(value)):
        raise ConfigError(f"{where}: discussion_profile is a plain Hermes profile name, not {value!r}")
    return value


def check_event_workers(value):
    """`event_workers`: an int from 1 to 8; a fact of the machine (shared CPU), so only the machine file sets it."""
    if type(value) is not int or not 1 <= value <= 8:
        raise ConfigError(f"event_workers must be an int from 1 to 8, not {value!r}")
    return value


def check_reconcile_every(value):
    """`reconcile_every`: minutes, an int from 1 to 1440; the timer of the machine, so only the machine file sets it."""
    if type(value) is not int or not 1 <= value <= 1440:
        raise ConfigError(f"reconcile_every must be an int from 1 to 1440 minutes, not {value!r}")
    return value


def status_event(statuses, event):
    """The tracker column slug (or status name) a project names for a harness event, from either form of `statuses`."""
    if workflow_data.is_structured(statuses):
        return statuses.get("events", {}).get(event)
    return statuses.get(event)


def expand(value):
    return str(Path(value).expanduser()) if value else value


def merged(shared, local):
    """Shared settings overlaid by the machine's own: tables merge key by key at every depth (a machine can switch
    one key of a shared pool), anything else is replaced."""
    out = dict(shared)
    for key, value in local.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merged(out[key], value)
        else:
            out[key] = value
    return out


def project_file(projects_dir, name):
    path = Path(projects_dir) / f"{name}.toml" if projects_dir else None
    if not path or not path.is_file():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def action_settings(value):
    defaults = {name: entry['default_mode'] for name, entry in actions.ACTIONS.items()}
    if not isinstance(value, dict):
        raise ConfigError('actions must be a table')
    for name, mode in value.items():
        if name not in defaults:
            raise ConfigError(f'actions: unknown key {name}')
        if mode not in ('auto', 'ask', 'off'):
            raise ConfigError(f'actions: invalid {name}: {mode!r}')
    return {**defaults, **value}


def item_settings(value):
    defaults = {'refusal_accepted_by': 'reviewer', 'resolved_closes': True, 'max_item_returns': 3,
                'max_action_retries': 3, 'announce': 'notify', 'include_bots': False}
    if not isinstance(value, dict):
        raise ConfigError('items must be a table')
    for key, val in value.items():
        if key not in defaults:
            raise ConfigError(f'items: unknown key {key}')
        valid = ((key == 'refusal_accepted_by' and val in ('reviewer', 'owner')) or
                 (key == 'announce' and val in ('notify', 'none')) or
                 (key in ('resolved_closes', 'include_bots') and type(val) is bool) or
                 (key in ('max_item_returns', 'max_action_retries') and type(val) is int and val > 0))
        if not valid:
            raise ConfigError(f'items: invalid {key}: {val!r}')
    return {**defaults, **value}


def language_settings(value):
    """`[language]`: the language of each audience's texts (docs/items.md §9), defaults filled in."""
    if not isinstance(value, dict):
        raise ConfigError("language must be a table")
    for key, val in value.items():
        if key not in texts.DEFAULTS:
            raise ConfigError(f"language: unknown key {key}; the audiences are {', '.join(texts.DEFAULTS)}")
        if not isinstance(val, str) or not val.strip():
            raise ConfigError(f"language: {key} is a language code such as \"en\", not {val!r}")
    merged_settings = {**texts.DEFAULTS, **{key: val.strip() for key, val in value.items()}}
    try:
        texts.check(merged_settings["owner"])
    except ValueError as error:
        raise ConfigError(f"language: owner: {error}") from None
    return merged_settings


def message_settings(value):
    if not isinstance(value, dict):
        raise ConfigError("messages must be a table")
    for key, val in value.items():
        if key not in texts.AUDIENCE or key == "ask_hermes":
            raise ConfigError(f"messages: unknown or locked key {key}")
        if not isinstance(val, str) or val not in ("info", "owner", "orchestrator"):
            raise ConfigError(f"messages: invalid audience for {key}: {val!r}")
    return dict(value)


ISSUE_STATUSES = ("idea", "ready", "working", "review", "done", "not_planned")


def issue_status_names(names):
    """`{semantic: name}` of every semantic status: the configured name, else the default `status/<semantic>` label."""
    return {semantic: names.get(semantic, f"status/{semantic}") for semantic in ISSUE_STATUSES}


def ambiguous_issue_status(names):
    """The first name (case-insensitive) that stands for two semantic statuses, with them, or None."""
    seen = {}
    for semantic, name in issue_status_names(names).items():
        seen.setdefault(name.strip().casefold(), []).append(semantic)
    return next(((key, found) for key, found in seen.items() if len(found) > 1), None)


def check_issue_settings(name, spec):
    """The GitHub Issues settings of one project (docs/github-issues.md), validated."""
    for key, allowed in (("issue_readiness", ("assigned_ready", "ready")), ("issue_status_mode", ("labels", "native"))):
        if spec.get(key, allowed[0]) not in allowed:
            raise ConfigError(f"project {name}: {key} is one of {', '.join(allowed)}, not {spec[key]!r}")
    size = spec.get("issue_graph_page_size", 100)
    if not (isinstance(size, int) and not isinstance(size, bool) and 1 <= size <= 100):
        raise ConfigError(f"project {name}: issue_graph_page_size is an integer from 1 to 100, not {size!r}")
    if not isinstance(spec.get("not_planned_settles", False), bool):
        raise ConfigError(f"project {name}: not_planned_settles is true or false, not {spec['not_planned_settles']!r}")
    if not isinstance(spec.get("tracker_public", False), bool):
        raise ConfigError(f"project {name}: tracker_public is true or false, not {spec['tracker_public']!r}")
    if spec.get("tracker_notifications", "provider") not in ("provider", "none"):
        raise ConfigError(f"project {name}: tracker_notifications is provider or none, not {spec['tracker_notifications']!r}")
    if spec.get("merge_approval", "github") not in ("github", "run_review"):
        raise ConfigError(f"project {name}: merge_approval is github or run_review, not {spec['merge_approval']!r}")
    label = spec.get("issue_ready_label", "ready-for-work")
    if not (isinstance(label, str) and label.strip()):
        raise ConfigError(f"project {name}: issue_ready_label is a label name, not {label!r}")
    names = spec.get("issue_statuses", {})
    if not (isinstance(names, dict) and set(names) <= set(ISSUE_STATUSES)
            and all(isinstance(v, str) and v.strip() for v in names.values())):
        raise ConfigError(f"project {name}: issue_statuses maps {', '.join(ISSUE_STATUSES)} to a name, not {names!r}")
    clash = ambiguous_issue_status(names)
    if clash:
        raise ConfigError(f"project {name}: issue_statuses: the name {clash[0]!r} stands for {' and '.join(clash[1])} "
                          "(an unset status keeps `status/<name>`), so a status cannot be read unambiguously")


def command_list(name, key, value):
    """`on_run_end` of one project: a list of non-empty shell commands, as a tuple."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(c, str) and c.strip() for c in value):
        raise ConfigError(f"project {name}: {key} is a list of shell commands, not {value!r}")
    return tuple(value)


def regenerate_rules(name, value):
    """`regenerate_on_conflict` of one project: a list of `{paths: [glob, ...], command}`, as a tuple of such tables."""
    bad = f"project {name}: regenerate_on_conflict is a list of {{paths = [globs], command = \"...\"}}, not {value!r}"
    if not isinstance(value, (list, tuple)):
        raise ConfigError(bad)
    rules = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ConfigError(bad)
        paths, command = entry.get("paths"), entry.get("command")
        if not (set(entry) == {"paths", "command"} and isinstance(paths, (list, tuple)) and paths
                and all(isinstance(p, str) and p for p in paths) and isinstance(command, str) and command.strip()):
            raise ConfigError(bad)
        rules.append({"paths": tuple(paths), "command": command})
    return tuple(rules)


def stand_settings(project):
    """`(adapter, options, resources)` of the project's stand: the `stand` table (`adapter`, `resources` and the
    adapter's own options), else the old `allocation*` keys, else no stand (`none`)."""
    table = dict(getattr(project, "stand", None) or {})
    if table:
        return table.pop("adapter"), {k: v for k, v in table.items() if k != "resources"}, list(table.get("resources") or [])
    if getattr(project, "allocations", None):
        return ("allocation_server",
                {"url": project.allocations, "token_file": getattr(project, "allocations_token_file", None),
                 "policy": getattr(project, "allocation_policy", None), "scope": getattr(project, "allocation_scope", None)},
                list(getattr(project, "allocation_resources", None) or []))
    return "none", {}, []


def checked_settings(name, spec):
    """`remote`, `commit_author` and `deliveries` of one project, validated; the table's lists become tuples."""
    stand = spec.get("stand")
    if stand is not None and not (isinstance(stand, dict) and isinstance(stand.get("adapter"), str) and stand["adapter"]):
        raise ConfigError(f"project {name}: stand is a table with the `adapter` name and its options, not {stand!r}")
    if not isinstance(spec.get("remote", ""), str):
        raise ConfigError(f"project {name}: remote is a remote's name or empty, not {spec['remote']!r}")
    author = spec.get("commit_author")
    if author is not None and not (isinstance(author, str) and re.fullmatch(r"\s*.+?\s*<[^>]+>\s*", author)):
        raise ConfigError(f"project {name}: commit_author is `Name <email>`, not {author!r}")
    policy, scope = spec.get("allocation_policy"), spec.get("allocation_scope")
    if policy is not None and not (isinstance(policy, str) and policy):
        raise ConfigError(f"project {name}: allocation_policy is the policy's id, not {policy!r}")
    if scope is not None and not (isinstance(scope, dict) and set(scope) == {"resourceSelectors", "actions"}
                                  and isinstance(scope["resourceSelectors"], list) and isinstance(scope["actions"], list)):
        raise ConfigError(f"project {name}: allocation_scope is a table with `resourceSelectors` and `actions` lists "
                          f"(the server's requestedScope), not {scope!r}")
    resources = spec.get("allocation_resources")
    if resources is not None and not (isinstance(resources, list) and all(isinstance(r, dict) and r for r in resources)):
        raise ConfigError(f"project {name}: allocation_resources is a list of the server's resource requests "
                          f"(`initialResources`), not {resources!r}")
    if spec.get("allocations"):
        lacking = [key for key in ("allocation_policy", "allocation_scope", "allocation_resources")
                   if not spec.get(key)]
        if lacking:
            raise ConfigError(f"project {name}: `allocations` names a server for the step `qa`, so it needs "
                              + ", ".join(lacking))
    check_issue_settings(name, spec)
    if "discussion_profile" in spec:
        check_profile_name(f"project {name}", spec["discussion_profile"])
    every = spec.get("poll_every", 300)
    if not (isinstance(every, int) and not isinstance(every, bool) and 1 <= every <= 86400):
        raise ConfigError(f"project {name}: poll_every is a number of seconds from 1 to 86400, not {every!r}")
    spec = dict(spec, regenerate_on_conflict=regenerate_rules(name, spec.get("regenerate_on_conflict", ())))
    if "on_run_end" in spec:
        spec = dict(spec, on_run_end=command_list(name, "on_run_end", spec["on_run_end"]))
    table = spec.get("deliveries", {})
    if not isinstance(table, dict) or any(
            not isinstance(prefixes, list) or not prefixes or not all(isinstance(p, str) and p for p in prefixes)
            for prefixes in table.values()):
        raise ConfigError(f"project {name}: deliveries is a table of non-empty lists of path prefixes")
    return dict(spec, deliveries={key: tuple(prefixes) for key, prefixes in table.items()})


_SHARED = object()


def pool_of(name, spec, credits=CREDITS_DEFAULT):
    kind = spec.get("kind", "subscription")
    if kind not in KINDS:
        raise ConfigError(f"pool {name}: kind must be one of {sorted(KINDS)}, not {kind!r}")
    roles = spec.get("roles")
    if roles is not None and (not isinstance(roles, list) or not set(roles) <= ROLES or not roles):
        raise ConfigError(f"pool {name}: roles must be a non-empty list of {sorted(ROLES)}, not {roles!r}")
    extra = dict(roles=tuple(roles) if roles is not None else None, profile=spec.get("profile"), kind=kind,
                 concurrency=spec.get("concurrency"), by_name_only=bool(spec.get("by_name_only", False)))
    try:
        extra["credits"] = check_credits(f"pool {name}", spec.get("credits", credits))
    except ValueError as error:
        raise ConfigError(str(error)) from None
    if kind == "endpoint":
        if not spec.get("check_url"):
            raise ConfigError(f"pool {name}: an endpoint pool needs check_url")
        return Pool(name, spec.get("client", ENDPOINT_CLIENT), spec.get("binary", "hermes"), dict(spec.get("env", {})),
                    **extra, check_url=spec["check_url"],
                    check_key_file=spec.get("check_key_file"), check_timeout=float(spec.get("check_timeout", 5.0)))
    client = spec.get("client")
    if client not in CLIENTS:
        raise ConfigError(f"pool {name}: client must be one of {sorted(CLIENTS)}, not {client!r}")
    return Pool(name, client, spec.get("binary", client), dict(spec.get("env", {})), **extra)


def workflow_table(where, value):
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a table, not {value!r}")
    return value


def machine_workflow(raw, presets):
    """The machine's own document: the preset under `[defaults.workflow]`."""
    defaults = raw.get("defaults", {})
    table = workflow_table("defaults", defaults).get("workflow", {})
    try:
        return workflow_doc.build(workflow_table("defaults.workflow", table), presets=presets)
    except workflow_doc.WorkflowError as error:
        raise ConfigError(str(error)) from None


def project_workflow(name, raw, shared_spec, spec, presets):
    """The document of one project: the preset, `[defaults.workflow]`, then the project file's `[workflow]` overlaid key
    by key by the machine file's `[projects.<name>.workflow]`."""
    own = workflow_table(f"project {name}: workflow", shared_spec.get("workflow", {}))
    machine_own = workflow_table(f"project {name}: workflow", spec.get("workflow", {}))
    try:
        layer = workflow_doc.PROJECT_LAYER.format(name=name)
        workflow_doc.check(own, layer)
        workflow_doc.check(machine_own, f"{layer} (machine file)")
        table = merged(own, machine_own)
        return workflow_doc.build(raw.get("defaults", {}).get("workflow", {}), table, name, presets)
    except workflow_doc.WorkflowError as error:
        raise ConfigError(f"project {name}: {error}") from None


def project_roles(name, spec, presets, repo):
    """`role_preset` and `roles` of one project: its own `[roles.<role>]` table, else the preset it names (`default`
    when it names none); every brief must be found."""
    try:
        if "roles" in spec:
            graph = role_data.parse_graph(name, spec["roles"])
        else:
            graph = presets.get(spec.get("role_preset", role_data.DEFAULT_PRESET))
            if graph is None:
                raise role_data.RoleError(f"role_preset {spec['role_preset']!r} is not a preset; "
                                          f"the presets are {', '.join(sorted(presets))}")
        role_data.check_briefs(graph, repo)
    except role_data.RoleError as error:
        raise ConfigError(f"project {name}: {error}") from None
    return {"role_preset": graph.name, "roles": graph}


def check_after_merge(name, graph, document):
    """Every role of `merge.after_merge` is an enabled role of the project that no chain starts."""
    where = f"project {name}: workflow: merge.after_merge ({document.layer('merge.after_merge')})"
    for role in document.merge.after_merge:
        found = graph.roles.get(role)
        if found is None:
            raise ConfigError(f"{where} names {role!r}, which is not a role of the preset {graph.name} "
                              f"(the roles are {', '.join(graph.roles)})")
        if found.trigger not in ("route", "event"):
            raise ConfigError(f"{where} names {role!r}, a {found.trigger} role: only a role with trigger = \"route\" "
                              "or \"event\" runs on a merge")
        if not found.enabled:
            raise ConfigError(f"{where} names {role!r}, which is disabled")


def load(path=None, shared=_SHARED, projects_dir=None, repo=None):
    """The machine, with the shared settings of the config repository below it. `shared=None` reads no shared file."""
    global _active
    path = Path(default_path() if path is None else path).expanduser()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as error:
        raise ConfigError(f"no machine config at {path}; start from docs/machine.example.toml") from error
    item_settings(raw.get('items', {}))
    language_settings(raw.get('language', {}))
    if isinstance(raw.get('owner', {}), dict):
        item_settings(raw.get('owner', {}).get('items', {}))
    root = resolve_repo(repo, machine_path=path)
    _active = root
    if shared is _SHARED:
        shared = root / SHARED_FILE
    if shared and Path(shared).exists():
        with Path(shared).open("rb") as handle:
            shared_raw = tomllib.load(handle)
        item_settings(shared_raw.get('items', {}))
        language_settings(shared_raw.get('language', {}))
        if "event_workers" in shared_raw:
            raise ConfigError("event_workers is a fact of the machine: set it in the machine file, not in the shared one")
        if "discussion_profile" in shared_raw:
            raise ConfigError("discussion_profile of the machine is a fact of the machine: set it in the machine file, "
                              "not in the shared one (a project's own is in its projects/<name>.toml)")
        if "reconcile_every" in shared_raw:
            raise ConfigError("reconcile_every is a fact of the machine: set it in the machine file, not in the shared one")
        presets = {**shared_raw.get("role_presets", {}), **raw.get("role_presets", {})}
        raw = merged(shared_raw, raw)
        if presets:
            raw["role_presets"] = presets
    limits_raw = dict(raw.get("limits", {}))
    try:
        credits = check_credits("[limits]", limits_raw.pop("credits", CREDITS_DEFAULT))
    except ValueError as error:
        raise ConfigError(f"{path}: {error}") from None
    pools = {}
    for name, spec in raw.get("pools", {}).items():
        pools[name] = pool_of(name, spec, credits)
    if not pools:
        raise ConfigError(f"{path}: no [pools]")
    queue_raw = limits_raw.pop("queue", {})
    if not isinstance(queue_raw, dict):
        raise ConfigError(f"{path}: [limits] queue is a table of queue.reservation_expiry and queue.max_retries")
    limits_raw.update({f"queue_{k}": v for k, v in queue_raw.items()})
    try:
        limits = Limits(credits=credits, **{k: int(v) for k, v in limits_raw.items()})
    except (TypeError, ValueError) as error:
        raise ConfigError(f"{path}: [limits] {error}") from None
    try:
        other_account = assign.check_other_account(raw.get("review", {}).get("other_account", assign.OTHER_ACCOUNT_DEFAULT))
    except ValueError as error:
        raise ConfigError(str(error)) from None
    try:
        role_presets = {**role_data.shipped(), **role_data.parse_presets(raw.get("role_presets", {}))}
    except role_data.RoleError as error:
        raise ConfigError(str(error)) from None
    workflow_presets = workflow_doc.shipped()
    machine_document = machine_workflow(raw, workflow_presets)
    projects = {}
    for name, spec in raw.get("projects", {}).items():
        shared_spec = project_file(root / PROJECTS_FOLDER if projects_dir is None else projects_dir, name)
        if projects_dir is None and not shared_spec and "delivery" not in spec:
            # the shared file is where a preview policy lives: without it the default would be a push
            raise ConfigError(f"project {name}: the config repository {root} has no {PROJECTS_FOLDER}/{name}.toml; add "
                              f"it, or set `delivery` in the machine file's [projects.{name}] to run without one")
        item_settings(shared_spec.get('items', {}))
        item_settings(spec.get('items', {}))
        action_settings(shared_spec.get('actions', {}))
        action_settings(spec.get('actions', {}))
        action_spec = merged(shared_spec.get('actions', {}), spec.get('actions', {}))
        shared_messages = message_settings(shared_spec.get('messages', {}))
        local_messages = message_settings(spec.get('messages', {}))
        item_spec = merged(merged(raw.get('items', {}), raw.get('owner', {}).get('items', {})),
                           merged(shared_spec.get('items', {}), spec.get('items', {})))
        language_spec = merged(merged(raw.get('language', {}), shared_spec.get('language', {})), spec.get('language', {}))
        spec = {**shared_spec, **spec, 'items': item_settings(item_spec), 'actions': action_settings(action_spec),
                'language': language_settings(language_spec), 'messages': merged(shared_messages, local_messages)}
        if not spec.get("repo") or not spec.get("key"):
            raise ConfigError(f"project {name}: repo and key are required")
        if spec.get("delivery", "push") not in ("push", "pr", "preview", "local"):
            raise ConfigError(f"project {name}: delivery must be 'push', 'pr', 'preview' or 'local', "
                              f"not {spec['delivery']!r}")
        spec = dict(spec, **{k: expand(spec.get(k)) for k in ("repo", "token_file", "ca_file", "allocations_token_file")})
        if isinstance(spec.get("stand"), dict) and spec["stand"].get("token_file"):
            spec = dict(spec, stand={**spec["stand"], "token_file": expand(spec["stand"]["token_file"])})
        spec = dict(checked_settings(name, spec), merge_approval_set="merge_approval" in spec)
        if shared_spec.get("delivery") == "preview" and spec.get("delivery") not in ("preview", "local"):
            raise ConfigError(f"project {name}: projects/{name}.toml sets delivery = 'preview'; the machine file may "
                              "replace it only with the local delivery (no push, no PR): remove `delivery` from the "
                              "machine file or set it to 'preview' or 'local'")
        if spec.get("delivery") == "local":
            if shared_spec.get("delivery") == "local":
                raise ConfigError(f"project {name}: projects/{name}.toml sets delivery = 'local'; the local delivery is "
                                  "enabled by a machine file only (an isolated test configuration), never for everyone")
            if "*" in str(spec.get("target", "master")):
                raise ConfigError(f"project {name}: a local delivery needs a plain target branch, not "
                                  f"{spec['target']!r}: resolving a pattern needs a fetch, and a fetch is no local base")
        if workflow_data.is_structured(shared_spec.get("statuses")) \
                and not workflow_data.is_structured(spec.get("statuses")):
            raise ConfigError(f"project {name}: the machine file's statuses replaces the structured table of "
                              f"projects/{name}.toml whole; leave statuses out of it")
        if workflow_data.is_structured(spec.get("statuses")):
            try:
                workflow_data.parse_statuses(spec["statuses"])
            except workflow_data.StatusesError as error:
                raise ConfigError(f"project {name}: {error}") from None
        spec = dict(spec, **project_roles(name, spec, role_presets, root),
                    workflow=project_workflow(name, raw, shared_spec, raw["projects"][name], workflow_presets))
        check_after_merge(name, spec["roles"], spec["workflow"])
        spec.pop("team_docs", None)   # read by scripts/sync-team-docs.py, not by the harness
        known = {f.name for f in fields(Project)} - {"name"}
        unknown = sorted(set(spec) - known)
        if unknown:
            layer = {k: ("machine file" if k in raw["projects"][name] else f"projects/{name}.toml") for k in unknown}
            raise ConfigError(f"project {name}: unknown key(s) {', '.join(f'{k} ({v})' for k, v in layer.items())}")
        projects[name] = Project(name=name, **spec)
    return Machine(pools, dict(raw.get("tiers", {})), limits, projects, raw.get("owner", {}).get("channel"),
                   tuple(raw.get("trackers", ())), dict(raw.get("retro", {})), other_account,
                   language_settings(raw.get("language", {})), role_presets,
                   check_event_workers(raw.get("event_workers", 2)), machine_document,
                   check_reconcile_every(raw.get("reconcile_every", 15)),
                   check_profile_name("machine", raw["discussion_profile"]) if "discussion_profile" in raw else None)
