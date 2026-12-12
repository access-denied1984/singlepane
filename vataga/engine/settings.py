"""The engine's settings: shipped < settings repository (`engine/<repository>.toml`) < the machine's `engine.toml`.

A layer is a TOML file. Its keys are checked against `SPEC` (an unknown key or a wrong value is an error naming the file
and the key); keys marked `machine` are refused outside the machine layer. The layers merge key by key: a list or a
scalar of a later layer replaces the earlier one, and each entry of a workflow's `on` is one key. What refers to
something else (a step, a model's provider) is checked on the merged result, and the error names the file of the layer
the value came from.
"""
import json
import os
import re
import socket
import string
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from ..accounts.governor import CREDITS
from . import machine_file
from . import scheme as schemes
from .agents import AGENTS
from .checks import CHECKS
from .inputs import INPUTS
from .skills import SKILL_SETS
from .tools import TOOLS
from .vocabulary import MERGE_METHODS, MERGE_VIA

HERE = Path(__file__).resolve().parent
SCHEMA_FILE = HERE / "settings.schema.json"
ENGINE_FILE = "engine.toml"
REPOSITORY_FOLDER = "engine"
ENV_CONFIG = "VATAGA_CONFIG"
SHIPPED, REPOSITORY, FLEET, MACHINE = "shipped", "repository", "fleet", "machine"
END = "end"
HANDED = "new"            # the value of `repositories.<name>.engine` that hands a repository over
WINDOW = re.compile(r"\d\d:\d\d-\d\d:\d\d")
# IPv6 alternatives count the 16-bit groups on either side of a single compression.
_H16 = r"[0-9A-Fa-f]{1,4}"
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]?|0)"
_IPV4 = rf"{_OCTET}(?:\.{_OCTET}){{3}}"
_IPV6 = []
for tail, units in ((_H16, 1), (_IPV4, 2)):
    _IPV6.append(":".join([_H16] * (8 - units) + [tail]))
    for left in range(8 - units):
        for right in range(8 - units - left):
            _IPV6.append(":".join([_H16] * left) + "::" + ":".join([_H16] * right + [tail]))
for left in range(8):
    _IPV6.append(":".join([_H16] * left) + "::")
IPV6_PATTERN = "(?:" + "|".join(_IPV6) + ")"
URL_PORT = r"0*(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])"
HUB_URL_PATTERN = (r"^(?:|https://(?:[A-Za-z0-9._~-]+|\[" + IPV6_PATTERN + r"\])(?::" + URL_PORT
                   + r")?(?:[/?][^\s#]*)?|http://(?:localhost|127\.0\.0\.1):" + URL_PORT + r"(?:[/?][^\s#]*)?)$")


class SettingsError(Exception):
    """A setting the layers do not allow. `path` is the dotted name of the leaf, `key` its TOML key (C0), `repository` the
    repository whose merged settings it failed in."""

    def __init__(self, message, path=None, key=None, repository=None):
        super().__init__(message)
        self.path, self.key, self.repository = path, key, repository


class NotHandedOver(SettingsError, ValueError):
    """The engine was asked to serve a repository the old code still serves (no `engine = "new"` in the machine file)."""


@dataclass(frozen=True)
class Leaf:
    kind: str                    # str | int | bool | list | table | authors | on | text_or_list
    machine: bool = False        # allowed only in the machine layer
    enum: tuple = ()
    minimum: int | None = None
    maximum: int | None = None
    description: str = ""        # shown in the JSON Schema
    empty: bool = False          # a list may be empty
    items: str = "str"           # list: the type of its items, str | int | list (a list of lists of strings)
    prefix: str = ""             # str: besides `enum`, a text that starts with this and goes on (`process:<name>`) is accepted
    max_items: int | None = None    # list: at most this many entries
    own: bool | None = None
    pattern: str = ""
    max_words: int | None = None    # list of str: each entry has at most this many words


@dataclass(frozen=True)
class Table:
    keys: dict                   # name -> Leaf | Table | Each


@dataclass(frozen=True)
class Each:
    """A table whose keys are names chosen by the owner (`[roles.<name>]`), each holding `value`."""
    value: object


def _text(machine=False, enum=()):
    return Leaf("str", machine, enum)


LIVE_CHECK_REFERENCE = re.compile(r"\{file:[^{}]+\}")      # the only value of `live_check.env.<NAME>`
MESSAGE_MAX = 4096          # characters of one Telegram message
EVERYONE = "everyone"       # `review_authors`: every author but me
CHECKS_FROM = ("codehost", "command", "both")
PR_COMMENTS_ON = ("engine", "mine")
BASE_FROM = ("remote", "local")
CARDS_CONFIRM = ("owner", "none")
LISTENERS = ("local", "public")
CAUSE_RULES = ({"step", "result"}, {"aborted"}, {"waiting_prefix"})      # the shapes of a `report.causes` rule

BASE_ORDER = Leaf("list", items="list", description="Alternatives, each a list of sort keys (`name date`, `name version`, `commit date`): the first alternative that applies to every branch the glob `base` matches sorts them, the highest wins.")

STAND_OUTPUT_PATTERN = re.compile(r"[a-z][a-z0-9_]*")

# `live_check.surfaces.<f>`: one thing of the project the live check may drive, the stand it runs on and what that needs (docs/engine-settings.md, "`stands` and `live_check.surfaces`").
SURFACE = Table({
    "stand": Leaf("str", machine=True, own=True, empty=True, description="The stand the surface runs on: a key of `stands`; empty: none."),
    "when": Leaf("str", machine=True, own=True, description="A condition over live facts (`touched('web/**') || 'web' in scenario_tags`); unset: the surface is always chosen."),
    "tools": Leaf("list", machine=True, own=True, empty=True, description="The tools the live check needs on this surface: keys of `tools.TOOLS`."),
    "instructions": Leaf("str", machine=True, own=True, empty=True, description="The surface's instructions: `worktree:<relative path>`, or a path in the settings repository or the machine folder."),
    "env": Each(Leaf("str", machine=True, own=True, description="`{file:PATH}`: the variable the live check gets on this surface, read from the file when the role starts.")),
})

# `repositories.<r>.live_check`: what the roles that make the project's live check are given (docs/engine-settings.md, "live_check").
LIVE_CHECK = Table({
    "instructions": Leaf("str", machine=True, empty=True, description="The file with the live check's instructions (a path in the settings repository or the machine folder); its text is the `{live_check}` of the prompt of each role in `roles`."),
    "env": Each(Leaf("str", machine=True, description="`{file:PATH}`: the variable the roles in `roles` get, read from the file when the role starts.")),
    "roles": Leaf("list", machine=True, empty=True, description="The roles that get the instructions and the environment (the reviewer, `setup`, `checks`, chat and process adapters get none)."),
    "surfaces": Each(SURFACE),
})

# `repository_defaults.questions` and `repositories.<r>.questions`: who answers the questions raised inside a task's work (docs/engine-settings.md, "questions").
QUESTIONS = Table({
    "answered_by": Leaf("str", description="`owner`: every question of a task (a role's `ask_owner` or `escalate`, a round limit) is the owner's. The name of a role of `roles.*`: that role answers first; only what it escalates, or a question of a kind in `always_owner`, reaches the owner."),
    "always_owner": Leaf("list", empty=True, description="The kinds a role marks on its question (`kind` in its data) that go to the owner whatever `answered_by` says."),
})

# `repository_defaults.languages` and `repositories.<r>.languages`: the language each kind of writing is in (docs/engine-settings.md,
# "repository_defaults.languages"); every value is "" or a tag of `languages.names()`.
LANGUAGES = Table({
    "code": Leaf("str", empty=True, description="The language the code the worker writes is in: its comments and docstrings; \"\": the clause is dropped."),
    "commits": Leaf("str", empty=True, description="The language of the commit messages; \"\": the clause is dropped."),
    "tracker": Leaf("str", empty=True, description="The language of the text the engine writes on the tracker: task and issue bodies and comments; \"\": the clause is dropped."),
    "pull_requests": Leaf("str", empty=True, description="The language of the pull requests the engine writes: title and body; \"\": the clause is dropped."),
    "owner": Leaf("str", empty=True, description="The language of the messages the engine sends the owner; \"\": the clause is dropped."),
})

def _declared(spec):
    """The settings table a registry entry of `checks.CHECKS` declares: a dict of `name: (kind, empty, description)` or of a sub-table."""
    return Table({name: _declared(item) if isinstance(item, dict) else Leaf(item[0], empty=item[1], description=item[2]) for name, item in spec.items()})


# One table per result check, named as the check (`[walk]`, `repositories.<r>.walk`): what its registry entry declares (docs/engine-settings.md, "walk").
CHECK_TABLES = {name: _declared(entry.SETTINGS) for name, entry in CHECKS.items()}

# `repository_defaults.cards` and `repositories.<r>.cards`: how the cards a role proposes are filed (docs/engine-settings.md, "cards").
CARDS = Table({
    "confirm": Leaf("str", enum=CARDS_CONFIRM, description="`owner`: the owner confirms the cards a role proposes before they are filed. `none`: they are filed without asking. Schemes read it as `setting('cards.confirm')`."),
})

# `repository_defaults.findings` and `repositories.<r>.findings`: how the findings of a repository are found and decided (docs/engine-settings.md, "findings").
FINDINGS = Table({
    "sources": Leaf("list", description="The sources the findings are found in: keys of the registry `SOURCES` that yield `finding` (shipped `command`)."),
    "label": Leaf("str", description="The label of the source `tracker label`: an open issue that carries it and holds a finding is a finding."),
    "file": Leaf("str", empty=True, description="The Markdown list the source `file` reads, one finding per item `file:line | what was seen | why it looks wrong` (relative to the repository's `path`); empty: none."),
    "role": Leaf("str", description="The role that checks a finding and proposes its outcome."),
    "outcomes": Table({
        "allowed": Leaf("list", empty=True, description="The outcomes a finding may end in."),
        "needs_owner": Leaf("list", empty=True, description="The allowed outcomes that wait for the owner's yes."),
    }),
})


# `[agents.<adapter>]`: how an adapter starts a role, as data. A command line is a machine setting (it runs on the machine).
ADAPTER = Table({
    "command": Leaf("str", machine=True),       # the command that runs one role; the words {model} {effort} {folder} {prompt} {role} {provider} ...
    "chat": Leaf("str", machine=True),          # opens a session for the owner: {session}
    "chat_send": Leaf("str", machine=True),     # sends text to a session without opening it: {session} {text}
    "write_args": Leaf("str", machine=True),    # {permission_mode} / {sandbox_args} of a role that writes code
    "read_args": Leaf("str", machine=True),     # the same for a role that does not
    "env": Each(Leaf("str", machine=True)),     # environment variables the command gets; {config_dir} is the provider's
    "tools": Each(Table({
        "args": Leaf("list", machine=True, own=True, empty=True, description="The words `{tool_args}` of `command` becomes for this tool: `{folder}`, `{run_dir}`, `{secrets_file}` are replaced."),
        "check": Leaf("str", machine=True, own=True, description="A command; exit 0 = the tool is ready."),
        "install": Leaf("str", machine=True, own=True, description="Text shown to the owner when the tool is not ready."),
    })),
    "models": Each(_text()),                    # the settings' model name -> the CLI's name, where they differ
    "profiles": Each(_text()),                  # Hermes: provider -> the profile that runs it
})

# The knobs of an adapter run as a process, shipped (`[adapter_defaults]`) and per adapter (`[adapters.<name>]`, which wins).
PROCESS_KNOBS = {
    "timeout": Leaf("int", minimum=1, description="Seconds a call (and `hello`) may take before the process is killed and the call fails as transient."),
    "restart_wait": Leaf("int", minimum=0, description="Seconds a killed process waits before the next call starts a new one."),
    "max_line": Leaf("int", minimum=1, description="The longest line (bytes) the engine accepts from the process; a longer one fails the call as transient."),
    "log_line": Leaf("int", minimum=1, description="How many characters of a line the process writes to stderr are kept in the log."),
    "check_event": Leaf("str", description="`adapter check --write`: the status event it sets on the sandbox task."),
}
# `[adapters.<name>]`: a program the engine starts and speaks JSON lines with (docs/adapters/protocol.md).
PROCESS = Table({
    "command": Leaf("list", machine=True, description="The program and its arguments; each one that starts with `~` is expanded as a path."),
    "env": Each(Leaf("str", machine=True, description="`{env:NAME}`, `{file:PATH}` or a literal; the process gets the variable.")),
    "settings": Leaf("table", machine=True, description="Passed to the process as is, in `hello`."),
    "sandboxes": Leaf("list", machine=True, empty=True, description="Repositories `adapter check --write` may write in."),
    **PROCESS_KNOBS,
})

def _words(description=""):
    return Leaf("str", empty=True, description=description)


def _names(description="", **more):
    return Leaf("list", empty=True, description=description, **more)


# `[workflows.<w>.nodes.<id>]`, `.edges.<id>` and `.interrupts.<id>` of a scheme workflow (docs/engine-settings.md, "Schemes"): each key is a
# leaf of its own, so a layer changes one leaf of one node; `disabled = true` removes the entry of a lower layer.
NODE = Table({
    "kind": Leaf("str", enum=("role", "command", "action", "ask", "wait", "xor", "fork", "join", "end"), description="What the node is."),
    **{name: _words() for name in ("role", "do", "text", "recommended", "shows", "auto_yes", "why", "why_from", "legacy", "reason",
                                   "next", "on_limit", "until", "done_when")},
    "args": Leaf("table", description="The arguments of the action, validated by the action."),
    **{name: _names() for name in ("run", "env", "resets", "passes", "per", "tags")},
    "options": _names("The owner's answers of an ask: at most three, each of one to three words.", max_items=3, max_words=3),
    "timeout": Leaf("int", minimum=1),
    "max_visits": Leaf("int", minimum=1),
    "repeat": Leaf("str", enum=("safe",)),
    "approves": Leaf("str", enum=("head", "target")),
    "interruptible": Leaf("bool", description="A `wait` node an interrupt may leave."),
    "join": Table({"of": _words("The id of the `fork` this join collects.")}),
    "disabled": Leaf("bool", description="true: the node of a lower layer is removed."),
})
EDGE = Table({
    **{name: _words() for name in ("from", "to", "when", "via", "limit_of")},
    "order": Leaf("int"),
    "return": Leaf("bool"),
    "disabled": Leaf("bool", description="true: the edge of a lower layer is removed."),
})
INTERRUPT = Table({
    "phase": Leaf("str", enum=("first", "before", "after")),
    **{name: _words() for name in ("when", "to", "via", "after_abort")},
    "order": Leaf("int"),
    "return": Leaf("bool"),
    "reset_on": Table({"node": _words(), "result": _words(), "clean": Leaf("bool")}),
    "disabled": Leaf("bool", description="true: the interrupt of a lower layer is removed."),
})

WORKFLOW = Table({
    "prefix": Leaf("str", empty=True, description="How the references of this workflow start after `#`: empty, or lowercase words ending in `-` (C1)."),
    "id_pattern": _text(),                  # the regular expression the rest of the reference must match
    "works_on": Leaf("str", description="What the workflow works on: a key of the registry `WORKS_ON` (how its facts are read, what a role is told, which branch it uses)."),
    "starts_from": Leaf("str", description="Where its references come from: a key of the registry `SOURCES` whose `yields` is the `works_on` of the workflow."),
    "needs_epic_branch": Leaf("bool", description="For a workflow that works on epics. true (also when unset): it finds the undelivered epics of the queue while `epic_branch` is on; false: every open epic of the queue."),
    "folder": Leaf("str", description="The worktree folder of a reference that has none by its branch: a template ending with `{id}`, its literal start unlike any other workflow's."),
    "steps": Leaf("list"),
    "per": Each(Leaf("list")),              # fact (head | commit | threads) -> the steps whose result counts only for the value it had then
    "again_when": Leaf("str", empty=True, description="A fact of `per`: a round that ended on another value of it starts again; empty: no second round."),
    "starts_when": Leaf("str", empty=True, description="A Facts attribute that must be truthy for a round to start; empty: always."),
    "checks_from": Leaf("str", enum=CHECKS_FROM, description="Where the step `checks` reads its result for this workflow; overrides the repository's."),
    "base_from": Leaf("str", enum=BASE_FROM, description="Where the workflow reads the target branch from: `remote` (<remote>/<target>) or `local` (the local branch)."),
    "fetch": Leaf("bool", description="false: the workflow runs no `git fetch`; the remote-tracking refs are used as they are."),
    "starts_from_now": Leaf("bool", description="true: the source is asked only for what is newer than the moment the daemon first polled this workflow of the repository."),
    "takes_slot": Leaf("bool", description="false: a step of its references runs whatever `queue.parallel` says and takes none of its slots."),
    "waits": Each(Leaf("text_or_list", description="step -> a Facts attribute, or a list of them: the step waits while one of them is truthy.")),
    "passes": Each(Leaf("list")),
    "limits": Each(Leaf("int", minimum=1)),
    "conflict_rounds": Leaf("int", minimum=1, description="How many base conflicts in a row a role resolves before the owner is asked (`base conflict: round limit`); they use up none of the role's `rounds`."),
    "on": Each(Leaf("on")),
    "start": Leaf("str", description="A scheme workflow: the id of the node it starts at."),
    "on_end": Leaf("str", empty=True, description="A scheme workflow: the action run once when the round ends (a key of `ACTIONS`); empty: none."),
    "nodes": Each(NODE),
    "edges": Each(EDGE),
    "interrupts": Each(INTERRUPT),
})

# `[skills.superpowers.<agent>]`: where an agent keeps the skills of the set, and how the set is installed for it.
SKILL_PLACES = Table({
    "dirs": Leaf("list", machine=True),         # folders (globs, `~` allowed) holding `<skill>/SKILL.md`
    "install": Leaf("str", machine=True),       # the command the owner runs to install the set for this agent
})

TAKE = ("status", "order")        # `queue.take`
BUDGET_PAGES = ("inbox", "tasks", "queue", "report", "settings", "providers")      # the pages `web.budget_kb` names
NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"

SPEC = Table({
    "machine": Table({"name": Leaf("str", empty=True, own=True, pattern=NAME_PATTERN)}),
    "hub": Table({
        "url": Leaf("str", machine=True, empty=True, own=True),
        "port": Leaf("int", minimum=0, maximum=65535, own=True),
        "token_file": Leaf("str", own=True),
        "poll_wait": Leaf("int", minimum=1, own=True),
        "retry_wait": Leaf("int", minimum=1, own=True),
        "request_timeout": Leaf("int", minimum=1, own=True),
        "lease_ttl": Leaf("int", minimum=10),
        "on_lost": Leaf("str", enum=("ask", "wait")),
        "fallback": Leaf("str", enum=("own", "none", "all"), own=True),
        "follow": Leaf("bool", own=True),
        "join_code_ttl": Leaf("int", minimum=60),
        "update_requires_checks": Leaf("bool"),
        "result_keep": Leaf("int", minimum=10),
        "replica_batch": Leaf("int", minimum=4096),
    }),
    "skills": Table({
        "adapter": Leaf("str", enum=tuple(SKILL_SETS), description="The skill set the roles use: one of the registry's (vataga/engine/skills.py); none = no practices."),
        "superpowers": Table({name: SKILL_PLACES for name in AGENTS}),
    }),
    "agent": Table({"adapter": Leaf("str", enum=tuple(AGENTS), own=True, description="The agent adapter that runs the roles: one of the registry's (vataga/engine/agents.py).")}),
    "agents": Table({name: ADAPTER for name in AGENTS}),
    "stands": Each(Table({
        "up": Leaf("str", machine=True, own=True, empty=True, description="The command that brings the stand up; empty: nothing to start."),
        "down": Leaf("str", machine=True, own=True, empty=True, description="The command that takes the stand down; empty: nothing to stop."),
        "outputs": Each(Leaf("str", machine=True, own=True, description="A fixed output of the stand (the name matches `[a-z][a-z0-9_]*`); a line `name=value` the `up` prints overrides it.")),
        "slots": Leaf("int", machine=True, own=True, minimum=1, description="How many rounds may hold the stand at once."),
        "timeout": Leaf("int", machine=True, own=True, minimum=1, description="Seconds one `up` or `down` may take."),
    })),
    "stand_defaults": Table({
        "slots": Leaf("int", machine=True, own=True, minimum=1, description="`stands.<s>.slots` of a stand that sets none."),
        "timeout": Leaf("int", machine=True, own=True, minimum=1, description="`stands.<s>.timeout` of a stand that sets none."),
    }),
    "tools": Table({
        "check_ttl": Leaf("int", machine=True, own=True, minimum=0, description="Seconds a tool's readiness answer is reused."),
        "check_timeout": Leaf("int", machine=True, own=True, minimum=1, description="Seconds a tool's `check` may take."),
    }),
    "adapter_defaults": Table(PROCESS_KNOBS),
    "adapters": Each(PROCESS),
    "api": Table({
        "port": Leaf("int", machine=True, minimum=1, maximum=65535),          # the local listener (127.0.0.1)
        "public_port": Leaf("int", machine=True, minimum=1, maximum=65535),   # the public listener (127.0.0.1, behind a tunnel); not `api.port`
        "token_file": Leaf("str", machine=True),                              # the local bearer token, created on first use
        "keepalive": Leaf("int", minimum=1),                                 # seconds between two `: keepalive` comments on an event stream
        "watch_interval": Leaf("int", minimum=1),                            # seconds between two looks at the journals for the event log
        "edit_retries": Leaf("int", minimum=1),                              # times `PUT /api/queue` re-reads engine.toml when it changed under it before it answers 409
        "list_refresh": Leaf("int", minimum=1),                              # seconds: the page re-reads its lists (tasks, inbox, queue, report) at most this often
        "events_keep": Leaf("int", minimum=100),                             # lines kept in the event log (`events.jsonl`)
        "session_ttl": Leaf("int", minimum=60),                              # seconds a public-listener session lives (in memory; a daemon restart ends them)
    }),
    "report": Table({
        "reading_interval": Leaf("int", minimum=1),                          # seconds: a subscription's windows are written to providers.jsonl at most this often per provider
        "reading_reuse": Leaf("int", minimum=0),                             # seconds: a recorded reading this young is used for a choice instead of running the reader; 0 reads every time
        "readings_keep": Leaf("int", minimum=1),                             # days of providers.jsonl kept
        "review_steps": Leaf("list", description="The role steps whose first result in a round counts as the first review (accepted when it is one of the role's `passes`)."),
        "fix_labels": Leaf("list", empty=True, description="The tracker labels that mark a task as a fix; the report counts the ones opened in its period."),
        "calibration_days": Leaf("int", minimum=1, description="Days of provider readings (ending at the report's end) a tokens-per-1% rate is measured from."),
        "causes": Each(Leaf("table", description="`{step, result}`, `{aborted}` or `{waiting_prefix}`: the journal entries the report counts under this name.")),
    }),
    "telegram": Table({
        "via": Leaf("str", enum=("none", "bot", "hermes"), prefix="process:",
                    description="Who sends the owner's notifications: nobody, the own bot, the Hermes bot, or the adapter `process:<name>` (`[adapters.<name>]`)."),
        "notify": Leaf("list", empty=True),                                  # what is sent: `all`, a step name, `gave up`
        "quiet_hours": Leaf("list", empty=True),                             # windows "HH:MM-HH:MM" (local time) in which nothing is sent; held until they end
        "max_age": Leaf("int", minimum=1),                                   # seconds: Mini App initData older than this is refused
        "poll_timeout": Leaf("int", minimum=1, maximum=50),                  # seconds one long poll of the own bot's `getUpdates` waits for a tap
        "token_file": Leaf("str", machine=True),                             # the bot token (the Mini App's initData is checked against it)
        "owners": Leaf("list", machine=True, empty=True, items="int"),       # Telegram user ids allowed in; empty = nobody
        "target": Leaf("str", machine=True),                                 # `via = hermes`: the name of the variable in ~/.hermes/.env that holds the Hermes bot's token
    }),
    "web": Table({
        "origin": _text(),                                                   # the https origin of the Mini App page: the only one the public listener answers with CORS
        "page": _text(),                                                     # the https URL of the Mini App page that a notification opens
        "api_url": _text(machine=True),                                      # the https URL of the Funnel the page reaches the API by; unset: no notifications
        "settings_edit": Leaf("list", machine=True, empty=True, enum=LISTENERS, description="The listeners that accept settings writes."),
        "public_readonly": Leaf("list", machine=True, empty=True, description="Keys shown but not written from the public listener: dot-separated segments, `*` matching one whole segment; a pattern matches the keys it is the start of."),
        "budget_kb": Table({page: Leaf("int", minimum=1, description=f"The size budget in KB (1024 bytes) of the answers the {page} page reads; a test holds the engine to it.")
                            for page in BUDGET_PAGES}),
        "row_output_chars": Leaf("int", minimum=1, description="The most characters of a task's last output a row of the page's lists carries (`GET /api/tasks?view=page`)."),
        "first_screen_ms": Leaf("int", minimum=1, description="The time budget in milliseconds of the reads the first screen of the Settings tab makes; a test holds the engine to it."),
    }),
    "look": Table({
        "theme": Leaf("str", description="A shipped theme (telegram, linear, github) or the name of a file in <machine folder>/themes/."),
        "appearance": Leaf("str", enum=("system", "light", "dark")),
        "font": Leaf("str", empty=True, description="\"\" = the theme's font; else one of `fonts`."),
        "fonts": Leaf("list", description="The fonts the page ships."),
        "language": Leaf("str", empty=True, description="\"\" = the client's language when a table for it exists, else en; else a listed language."),
        "mode": Leaf("str", enum=("auto", "ios", "md")),
    }),
    "webhooks": Table({
        "secret_file": Leaf("str", machine=True),                            # the secret GitHub signs deliveries with, created (mode 0600) at first use
    }),
    "funnel": Table({
        "enabled": Leaf("bool", machine=True),                               # the daemon turns the Tailscale Funnel on at start (else off)
        "port": Leaf("int", machine=True, minimum=1, maximum=65535),         # the https port of the Funnel
    }),
    "workflows": Each(WORKFLOW),
    "roles": Each(Table({
        "machines": Leaf("list", empty=True, pattern=NAME_PATTERN),
        "instruction": _text(),
        "models": Leaf("list"),
        "effort": _text(enum=("low", "medium", "high", "xhigh")),
        "writes_code": Leaf("bool"),
        "verdicts": Leaf("list"),
        "passes": Leaf("list"),
        "rounds": Leaf("int", minimum=1),
        "inputs": Leaf("list", empty=True, description="The input blocks the role is told at its start: keys of the registry `INPUTS` (inputs.py), in this order."),
        "skills": Leaf("list", empty=True),             # the practices the role is told to load (names in the skill set)
        "check": Leaf("str", description="The result check of the role: a key of the registry `CHECKS` (checks.py); unset: none."),
        "tools": Leaf("list", machine=True, own=True, empty=True, description="The tools the role is given: keys of `tools.TOOLS`."),
        "tail_lines": Leaf("int", minimum=1, description="A role with a check that shows a command's output: how many of its last lines the prompt holds."),
    })),
    "providers": Each(Table({
        "account": Leaf("str", own=True),
        "kind": _text(enum=("subscription", "api_key", "local")),
        "agent": _text(enum=tuple(AGENTS)),             # the adapter that runs this provider's models; unset: `[agent] adapter`
        "models": Leaf("list", empty=True, description="The models the settings page offers for this provider; not checked against the roles."),
        "token_file": Leaf("str", machine=True),
        "client": _text(enum=("claude", "codex")),      # subscription: which provider's limit windows are read
        "config_dir": Leaf("str", machine=True),        # claude subscription: the account's CLAUDE_CONFIG_DIR
        "url": _text(),                                 # local: the OpenAI-compatible base URL that must answer
        "key_file": Leaf("str", machine=True),          # local: file with the bearer key of the check
        "timeout": Leaf("int", minimum=1),              # local: seconds the check may take
        "budget": Leaf("int", minimum=1),               # api_key: the spend that closes it
        "spent": Leaf("int", machine=True, minimum=0,   # api_key: the spend so far
                      description="Entered by hand until a spend reader exists: nothing measures or writes it."),
        "credits": _text(enum=CREDITS),                 # codex subscription: may it go on drawing paid credits past its plan
        "limits": Table({
            "five_hour_max": Leaf("int", minimum=1),
            "weekly_max": Leaf("int", minimum=1),
            "weekly_buffer": Leaf("int", minimum=0),
        }),
    })),
    "models": Table({"banned": Leaf("list", empty=True)}),          # provider:model never used
    "provider_groups": Each(Leaf("list", description="A named set of providers: every member is a key of `providers`.")),
    "model_rules": Each(Table({
        "when": _text(),                                # a condition of the `choice` scope (bool); unset: `true`
        "roles": Leaf("list", description="The roles the rule edits, or [\"*\"] for every role."),
        "action": _text(enum=("replace", "prepend", "append", "remove", "order", "share")),
        "models": Leaf("list", description="The `provider:model` entries the action works on."),
        "by": _text(),                                  # order: a choice fact of one provider returning an int
        "direction": _text(enum=("asc", "desc")),       # order: unset `asc`
        "weights": Each(Leaf("int", minimum=1)),        # share: provider -> its weight
        "window_hours": Leaf("int", minimum=1),         # share: the span of started runs counted; unset 24
        "hold": Leaf("int", minimum=0),                 # seconds a matched rule stays matched after its condition falls; unset 0
        "order": Leaf("int"),                           # evaluation order; ties by rule name
    })),
    "inbox": Table({"actions": Leaf("list", empty=True), "answer_wait": Leaf("int", minimum=1),         # what the owner may do with every inbox entry
                    "custom_option_action": Leaf("str", description="What the button of an option of an ask that is no question answers with; the option goes as the owner's text."),
                    "option_id": Leaf("str", description="The pattern (a regular expression, matched whole) an option id of a role's structured question must match."),
                    "options_max": Leaf("int", minimum=1), "question_max": Leaf("int", minimum=1), "label_max": Leaf("int", minimum=1),
                    "detail_max": Leaf("int", minimum=1), "line_max": Leaf("int", minimum=1)}),     # structured questions: most options, and longest texts (characters)
    "queue": Table({
        "parallel": Leaf("int", minimum=1, own=True, description="Agents running at once: a task with two running roles takes two."),
        "mode": _text(enum=("always", "schedule", "pause")),
        "schedule": Leaf("list", machine=True, own=False, empty=True),     # mode `schedule`: the windows "HH:MM-HH:MM" (local time) work may start in
        "order": Leaf("list", machine=True, own=False, empty=True),        # the owner's order: "<repository>#<task>", tasks and epics
        "take": Leaf("str", enum=TAKE, description="Which cards make the queue: `status` = every card in the queue status, `order` first; `order` = only the cards `queue.order` names."),
        "workflow_order": Leaf("list", machine=True, own=False, empty=True),   # the workflows in the order their woken references are stepped, whatever the repository
    }),
    "daemon": Table({
        "poll_interval": Leaf("int", minimum=1),        # seconds between two reads of the trackers and code hosts
        "python": Leaf("str", machine=True, description="The interpreter the engine's systemd unit runs: a path is used as given; a name (the default `python3`) is the first one on PATH outside a virtual environment."),
        "quiet_poll_interval": Leaf("int", minimum=1),  # seconds before a task whose facts did not change is read again (poll_interval while they change)
        "http_cache_entries": Leaf("int", minimum=1),   # GitHub answers kept with their ETag for conditional reads (the least recently used one is dropped)
        "idle_notice": Leaf("int", minimum=0),          # seconds a repository with free slots and startable tasks may start nothing before the inbox says the queue stands still (0 = never)
        "rate_reserve": Leaf("int", minimum=0),         # GitHub requests left under which the poll stops reading until the reset time (writes go on)
        "token_lifetime": Leaf("int", minimum=1),       # seconds the code host login token is kept before `gh auth token` is asked again
        "queue_refresh": Leaf("int", minimum=1),        # seconds between two full rebuilds of the queue tree (the epics' snapshots come from it)
        "safety_interval": Leaf("int", minimum=1),      # seconds between two passes over every task, the rare safety net
        "webhook_poll_interval": Leaf("int", minimum=1),    # seconds between two polls of a repository whose webhook is on (`webhooks.<provider>`): the safety pass of the events
        "watch_interval": Leaf("int", minimum=1),       # seconds between two looks at what the machine itself shows (agents, answers, settings files)
        "failures": Leaf("int", minimum=1),             # the same step failing this many times in a row goes to the inbox
        "lock_wait": Leaf("int", minimum=0, description="Seconds a merge into a target waits for the integration lock another merge holds; after that the step is `locked` and tried again at the next poll."),
        "stop_grace": Leaf("int", minimum=0, description="Seconds a Stop waits after SIGTERM before it sends SIGKILL to the processes of the task that still run."),
        "orphan_grace": Leaf("int", minimum=0, description="Seconds a run of the engine (agent or check) may go on after its daemon is gone; after that it gets SIGTERM, SIGKILL after `daemon.stop_grace`, and its journal gets a stop entry with the reason `daemon gone`. 0: at once."),
        "launch_wait": Leaf("int", minimum=1, description="Seconds a started agent or check waits for the engine to record its process before it exits 125 without running the command."),
        "launch_grace": Leaf("int", minimum=0, description="Seconds after `daemon.launch_wait` that a run whose process was never recorded still counts as running."),
        "setup_timeout": Leaf("int", minimum=1, description="Seconds the step `setup` may run; after that its process group is killed and the step fails."),
        "output_tail_lines": Leaf("int", minimum=1, description="Lines of a failed command's output kept in its journal entry."),
        "restart_on_update": Leaf("bool", own=True),              # restart (exit 75) between steps when the base of `code_repository` moved
        "code_repository": Leaf("str", machine=True),   # the repository whose base the daemon's own code runs from (unset: never restarts)
    }),
    **CHECK_TABLES,
    "repository_defaults": Table({      # the shipped value of each key a repository may set; `repositories.<name>.<key>` wins
        "forgejo": Table({"parent_line": Leaf("str", description="The body line that names a task's epic on Forgejo, whole: {number} is the epic's number (shipped `Part of #{number}`).")}),
        "webhooks": Table({name: Leaf("bool", description=f"true: the repository's {label} webhook is on (`engine webhook on`); the daemon then polls it only every `daemon.webhook_poll_interval`.")
                           for name, label in (("github", "GitHub"), ("forgejo", "Forgejo"))}),
        "code_host": Leaf("str", description="Which code host serves the repository: `github`, `forgejo` (the Forgejo at `host_url`), or `process:<name>` (an adapter of `[adapters.<name>]`)."),
        "tracker": _text(),
        "workflows": Leaf("list", description="The workflows the daemon runs for a repository: keys of `[workflows]`, each finds its references through its `starts_from`."),
        "branch": _text(),              # the task's branch name, with {number} and {slug}
        "folder": _text(),              # the task's worktree folder name, with {number}
        "remote": _text(),              # the git remote the base is read from and branches are pushed to
        "base_order": BASE_ORDER,
        "base_date_pattern": Leaf("str", empty=True, description="A regular expression with the named groups `day`, `month` and optionally `year`: the key `name date` of `base_order` reads a branch name by it."),
        "status_prefix": _text(),       # the label prefix that encodes a status on GitHub
        "require_up_to_date": Leaf("bool", description="true: a merge needs the target's head in the head it merges; a head that lacks it is `behind` and the target is merged in again first."),
        "merge_message": Leaf("str", description="The message of a local merge commit and of a merge the engine pushes: {number} and {title} of the task."),
        "epic_branch": Leaf("bool", description="true: the tasks of an epic that is in the queue are delivered into the epic's own branch, and the epic into the target."),
        "epic_branch_name": Leaf("str", description="The name of an epic's branch: {number} and {slug} (of the title) of the epic."),
        "epic_folder": Leaf("str", description="The worktree folder of an epic's branch: a template ending with {number}, its literal start unlike any other folder's."),
        "merge_via": Leaf("str", enum=MERGE_VIA, description="How a code host merge is made: `host` (the host's merge button, the target checked after it) or `push` (the engine builds the merge commit and pushes it over the exact target head)."),
        "merge_method": _text(enum=MERGE_METHODS),
        "close_reason": _text(),        # why the engine closes a merged task (step `close task`); the tracker's own word
        "checks_from": _text(enum=CHECKS_FROM),     # where the step `checks` reads its result: codehost | command | both
        "languages": LANGUAGES,
        "setup": Leaf("str", machine=True, empty=True, description="A shell command run in the new worktree before any role (step `setup`); unset or empty: no step."),
        "live_check": LIVE_CHECK,
        "questions": QUESTIONS,
        "findings": FINDINGS,
        "cards": CARDS,
        "stack_in_epic": Leaf("bool", description="true: a member of an epic whose one undelivered member blocker has an open PR starts on that PR's branch and is retargeted onto the epic branch when the blocker merges; needs merge_method = \"merge\"."),
        "stack_on_blockers": Leaf("bool"),  # a task whose blocker has an open PR branches from it; the PR is retargeted when the blocker merges
        "wait_for_blockers": Leaf("bool"),  # a task whose blocker is open and has no PR does not start before it
        "pr_body": _text(),             # the body of the PR, with {summary} {checks} {review} {task_url} {closing} {title}
        "review_authors": Leaf("authors", description='Whose PRs `pr review` takes: "everyone" (all but me) or a list of logins; a PR that requests my review is taken whoever wrote it.'),
        "review_skip_drafts": Leaf("bool", description="true: a draft PR is not taken for review."),
        "review_reviewed_by_owner_counts": Leaf("bool", description="true: a head I reviewed by hand counts as reviewed."),
        "pr_body_check_lines": Leaf("int", minimum=1),      # the last lines of the checks output the PR body carries
        "pr_comments_on": _text(enum=PR_COMMENTS_ON),       # whose PRs the source `our PRs` finds: engine = those of branches a task of the engine works on | mine = every open PR by the user
        "merge_waits_for_threads": Leaf("bool", description="true: a task's merge waits while its PR has comment threads that need work (the `until` of the task's `merge gate` node)."),
        "reply_template": Leaf("str", description="The text of a reply in a comment thread: {text} of the role, {commit} the short sha it was pushed as."),
    }),
    "repositories": Each(Table({
        "machines": Leaf("list", empty=True, pattern=NAME_PATTERN),
        "prefer": Leaf("list", empty=True, pattern=NAME_PATTERN),
        "on": Leaf("list", empty=True, pattern=NAME_PATTERN),
        "path": Leaf("str", machine=True),
        "queue_take": Leaf("str", enum=TAKE, description="The repository's own `queue.take`."),
        "host_url": Leaf("str", machine=True, description="The Forgejo server (`https://host[:port]`) of a repository whose tracker is `forgejo:owner/name`."),
        "forgejo": Table({"parent_line": Leaf("str", description="The body line that names a task's epic on Forgejo, whole: {number} is the epic's number (shipped `Part of #{number}`).")}),
        "engine": Leaf("str", machine=True, enum=(HANDED,),   # the handover: the engine serves this repository, the old code leaves it
                       description="`new`: the engine serves this repository and the old code starts no work for it."),
        "webhooks": Table({name: Leaf("bool", description=f"true: the repository's {label} webhook is on (`engine webhook on`); the daemon then polls it only every `daemon.webhook_poll_interval`.")
                           for name, label in (("github", "GitHub"), ("forgejo", "Forgejo"))}),
        "public": Leaf("bool", description="true: everything the engine writes outside passes the forbidden-words check."),
        "tracker": _text(),
        "code_host": Leaf("str", description="Which code host serves the repository: `github`, `forgejo` (the Forgejo at `host_url`), or `process:<name>` (an adapter of `[adapters.<name>]`)."),
        "check": _text(machine=True),     # the command the step `checks` runs in the task's worktree (checks_from command | both)
        "base": Leaf("str", description="The branch the work is delivered into: a name, or a glob (`release-*`) resolved by `base_order` and `base_date_pattern`; unset: the code host's default branch (remote workflows only)."),
        "base_order": BASE_ORDER,
        "base_date_pattern": Leaf("str", empty=True, description="A regular expression with the named groups `day`, `month` and optionally `year`: the key `name date` of `base_order` reads a branch name by it."),
        "delivery": Leaf("str", machine=True, own=False),
        "merge_without_owner": Leaf("bool", machine=True, own=False),
        "token_file": Leaf("str", machine=True),
        "require_up_to_date": Leaf("bool", description="true: a merge needs the target's head in the head it merges; a head that lacks it is `behind` and the target is merged in again first."),
        "merge_message": Leaf("str", description="The message of a local merge commit and of a merge the engine pushes: {number} and {title} of the task."),
        "epic_branch": Leaf("bool", description="true: the tasks of an epic that is in the queue are delivered into the epic's own branch, and the epic into the target."),
        "epic_branch_name": Leaf("str", description="The name of an epic's branch: {number} and {slug} (of the title) of the epic."),
        "epic_folder": Leaf("str", description="The worktree folder of an epic's branch: a template ending with {number}, its literal start unlike any other folder's."),
        "merge_via": Leaf("str", enum=MERGE_VIA, description="How a code host merge is made: `host` (the host's merge button, the target checked after it) or `push` (the engine builds the merge commit and pushes it over the exact target head)."),
        "merge_method": _text(enum=MERGE_METHODS),
        "close_reason": _text(),
        "stack_in_epic": Leaf("bool", description="true: a member of an epic whose one undelivered member blocker has an open PR starts on that PR's branch and is retargeted onto the epic branch when the blocker merges; needs merge_method = \"merge\"."),
        "stack_on_blockers": Leaf("bool"),
        "wait_for_blockers": Leaf("bool"),
        "checks_from": _text(enum=CHECKS_FROM),
        "languages": LANGUAGES,
        "setup": Leaf("str", machine=True, empty=True, description="A shell command run in the new worktree before any role (step `setup`); unset or empty: no step."),
        "live_check": LIVE_CHECK,
        "questions": QUESTIONS,
        **CHECK_TABLES,
        "findings": FINDINGS,
        "cards": CARDS,
        "pr_body": _text(),
        "review_authors": Leaf("authors", description='Whose PRs `pr review` takes: "everyone" (all but me) or a list of logins; a PR that requests my review is taken whoever wrote it.'),
        "review_skip_drafts": Leaf("bool", description="true: a draft PR is not taken for review."),
        "review_reviewed_by_owner_counts": Leaf("bool", description="true: a head I reviewed by hand counts as reviewed."),
        "pr_body_check_lines": Leaf("int", minimum=1),
        "pr_comments_on": _text(enum=PR_COMMENTS_ON),
        "merge_waits_for_threads": Leaf("bool", description="true: a task's merge waits while its PR has comment threads that need work (the `until` of the task's `merge gate` node)."),
        "reply_template": Leaf("str", description="The text of a reply in a comment thread: {text} of the role, {commit} the short sha it was pushed as."),
        "status_prefix": _text(),
        "branch": _text(),
        "folder": _text(),
        "worktrees": Leaf("str", machine=True),   # the directory of the worktrees; unset: "<repository folder>-worktrees" beside it
        "remote": _text(),
        "statuses": Each(_text()),      # workflow event (queue, taken, done, ...) -> the tracker's status name
        "workflows": Each(Table({**WORKFLOW.keys, "machines": Leaf("list", empty=True, pattern=NAME_PATTERN)})),    # the repository's own value of any key of `[workflows.<name>]`, leaf by leaf
    })),
})


def _mark_own(node):
    if isinstance(node, Leaf):
        return replace(node, own=True)
    if isinstance(node, Each):
        return Each(_mark_own(node.value))
    return Table({key: _mark_own(value) for key, value in node.keys.items()})


SPEC.keys["providers"] = _mark_own(SPEC.keys["providers"])


def toml_key(segments):
    """The TOML dotted-key text of `segments`: a segment is quoted unless it is bare (`repositories."o/app.example".public`)."""
    return machine_file.key_text(segments)


def parse_key(text):
    """The segments of a TOML dotted key; ValueError when `text` is not exactly one."""
    found = machine_file.parse_key(text, 0) if isinstance(text, str) else None
    if found is None or text[found[1]:].strip() or not text.strip():
        raise ValueError(f"not a TOML key: {text!r}")
    return found[0]


def leaf_of(segments):
    """The `Leaf` of `SPEC` the segments name, or None (a table, or no such key)."""
    node = _node_of(segments)
    return node if isinstance(node, Leaf) else None


def _is_own(segments):
    leaf = leaf_of(segments)
    return bool(leaf and (leaf.machine if leaf.own is None else leaf.own))


def is_own(path):
    try:
        segments = parse_key(path)
    except ValueError:
        segments = path.split(".")
    return _is_own(segments)


def is_table(segments):
    """Whether the segments name a table of `SPEC` (a fixed table, or an `Each` and one of its entries)."""
    return isinstance(_node_of(segments), (Table, Each))


def _node_of(segments):
    node = SPEC
    for segment in segments:
        if isinstance(node, Table):
            node = node.keys.get(segment)
        elif isinstance(node, Each):
            node = node.value
        else:
            return None
        if node is None:
            return None
    return node


def moved(path):
    """The key a setting of an older layout moved to, or None."""
    parts = path.split(".")
    if parts[0] == "agent" and len(parts) == 2 and parts[1] in ("command", "chat"):
        return f"agents.hermes.{parts[1]}"
    if parts[-1] == "per_head" and "workflows" in parts:
        return ".".join(parts[:-1] + ["per.head"])
    if parts == ["daemon", "epic_refresh"]:
        return "daemon.queue_refresh"
    if parts[0] == "providers" and len(parts) == 3 and parts[2] == "profile":
        return f"agents.hermes.profiles.{parts[1]}"
    return None


def join(path, key):
    return f"{path}.{key}" if path else key


def _leaf_problem(leaf, value):
    """Why `value` does not fit `leaf`, or None."""
    if leaf.kind == "str":
        if not isinstance(value, str) or not (value or leaf.empty):
            return "must be a string" if leaf.empty else "must be a non-empty string"
        if leaf.enum and value not in leaf.enum and not (leaf.prefix and value.startswith(leaf.prefix) and len(value) > len(leaf.prefix)):
            return f"must be one of {', '.join(leaf.enum)}" + (f", or {leaf.prefix}<name>" if leaf.prefix else "")
    elif leaf.kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return "must be a whole number"
        if leaf.minimum is not None and value < leaf.minimum:
            return f"must be at least {leaf.minimum}"
        if leaf.maximum is not None and value > leaf.maximum:
            return f"must be at most {leaf.maximum}"
    elif leaf.kind == "bool":
        if not isinstance(value, bool):
            return "must be true or false"
    elif leaf.kind == "list":
        if leaf.enum:
            if not isinstance(value, list) or not all(item in leaf.enum for item in value):
                return f"must be a list of: {', '.join(leaf.enum)}"
        elif leaf.items == "list":
            if not isinstance(value, list) or not value or not all(
                    isinstance(row, list) and row and all(isinstance(key, str) and key for key in row) for row in value):
                return "must be a non-empty list of non-empty lists of strings"
        elif leaf.items == "int":
            if not isinstance(value, list) or not (value or leaf.empty) or not all(
                    isinstance(item, int) and not isinstance(item, bool) for item in value):
                return "must be a list of whole numbers"
        elif not isinstance(value, list) or not (value or leaf.empty) or not all(isinstance(item, str) and item for item in value):
            return "must be a list of strings" if leaf.empty else "must be a non-empty list of strings"
        elif leaf.max_items is not None and len(value) > leaf.max_items:
            return f"must have at most {leaf.max_items} entries"
        elif leaf.max_words is not None and any(len(item.split()) > leaf.max_words for item in value):
            return f"must have entries of at most {leaf.max_words} words"
    elif leaf.kind == "table":
        if not isinstance(value, dict):
            return "must be a table"
    elif leaf.kind == "text_or_list":
        if not (isinstance(value, str) and value) and not (isinstance(value, list) and value and all(isinstance(item, str) and item for item in value)):
            return "must be a name or a non-empty list of names"
    elif leaf.kind == "authors":
        if value != EVERYONE and not (isinstance(value, list) and value and all(isinstance(item, str) and item for item in value)):
            return f'must be "{EVERYONE}" or a non-empty list of logins'
    elif leaf.kind == "on":
        if isinstance(value, str) and value:
            return None
        ask = value.get("ask") if isinstance(value, dict) and set(value) <= {"ask", "recommended"} else None
        if not (isinstance(ask, dict) and ask and all(isinstance(key, str) and isinstance(target, str) and target
                                                      for key, target in ask.items())):
            return "must be a step name or {ask = {option = step}, recommended = option}"
        if "recommended" in value and not (isinstance(value["recommended"], str) and value["recommended"]):
            return "recommended must be the name of an option of ask"
    if leaf.pattern:
        entries = value if leaf.kind == "list" else [value]
        if any(entry and not re.fullmatch(leaf.pattern, entry) for entry in entries):
            return "must match the machine name pattern"
    return None


def flatten(table, spec, layer, file, path="", out=None, segments=None, at=()):
    """The `{path: value}` leaves of one layer's table, checked against `spec`. `segments`, when given, collects `{path: segments}`
    and refuses two different segment tuples with one dotted string (C0)."""
    out = {} if out is None else out
    segments = {} if segments is None else segments
    if not isinstance(table, dict):
        raise SettingsError(f"{file}: {path} must be a table", path or None, toml_key(at) if at else None)
    for key, value in table.items():
        here, found = join(path, key), (*at, key)
        if isinstance(spec, Each):
            sub = spec.value
        elif key in spec.keys:
            sub = spec.keys[key]
        elif moved(here):
            raise SettingsError(f"{file}: {here} moved to {moved(here)}", here, toml_key(found))
        elif here.endswith("findings.queue_at_once"):
            raise SettingsError(f"{file}: {here} is gone: whether the cards a role proposes are filed without asking is `cards.confirm` (`owner` asks, `none` files at once)", here, toml_key(found))
        else:
            raise SettingsError(f"{file}: unknown key {here}", here, toml_key(found))
        if isinstance(sub, Leaf):
            if sub.machine and layer == REPOSITORY:
                raise SettingsError(f"{file}: {here} is allowed only in the machine's {ENGINE_FILE}, not in the settings repository", here, toml_key(found))
            why = _leaf_problem(sub, value)
            if not why and here == "hub.url" and value:
                try:
                    url = urlsplit(value)
                    valid = bool(re.fullmatch(HUB_URL_PATTERN, value)) and bool(url.hostname) and not url.username and not url.password and not url.fragment
                    valid = valid and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1") and url.port is not None and 0 < url.port <= 65535))
                    if url.port is not None and not 0 < url.port <= 65535:
                        valid = False
                except ValueError:
                    valid = False
                if not valid:
                    why = "must be an https URL or an http URL on localhost with a port"
            if why:
                raise SettingsError(f"{file}: {here} {why}", here, toml_key(found))
            if segments.setdefault(here, found) != found:
                raise SettingsError(f"{file}: ambiguous key: {toml_key(segments[here])} and {toml_key(found)} are both {here}", here, toml_key(found))
            out[here] = value
        else:
            flatten(value, sub, layer, file, here, out, segments, found)
    return out


def schema():
    """The JSON Schema of one layer file, derived from `SPEC` (`settings.schema.json` is this, written out)."""
    def whole(pattern):
        # JSON Schema patterns search; `$` alone also matches before a final newline.
        return pattern + r"(?![\s\S])"

    def leaf(item):
        found = leaf_type(item)
        if item is SPEC.keys["hub"].keys["url"]:
            found["pattern"] = whole(HUB_URL_PATTERN)
        return {**found, "description": item.description} if item.description else found

    def leaf_type(item):
        if item.kind == "str":
            allowed = ({"anyOf": [{"enum": list(item.enum)}, {"pattern": f"^{re.escape(item.prefix)}."}]} if item.prefix else {"enum": list(item.enum)}) if item.enum else {}
            return {"type": "string", **({} if item.empty else {"minLength": 1}), **({"pattern": whole(("^(?:" + item.pattern[1:-1] + ")?$") if item.empty else item.pattern)} if item.pattern else {}), **allowed}
        if item.kind == "int":
            return {"type": "integer", **({"minimum": item.minimum} if item.minimum is not None else {}),
                                     **({"maximum": item.maximum} if item.maximum is not None else {})}
        if item.kind == "bool":
            return {"type": "boolean"}
        if item.kind == "list":
            inner = {"int": {"type": "integer"}, "list": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}}}
            members = {"type": "string", "enum": list(item.enum)} if item.enum else inner.get(item.items, {"type": "string", "minLength": 1, **({"pattern": whole(item.pattern)} if item.pattern else {})})
            return {"type": "array", **({} if item.empty else {"minItems": 1}),
                    **({"maxItems": item.max_items} if item.max_items is not None else {}), "items": members}
        if item.kind == "table":
            return {"type": "object"}
        if item.kind == "text_or_list":
            return {"oneOf": [{"type": "string", "minLength": 1}, {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}}]}
        if item.kind == "authors":
            return {"oneOf": [{"const": EVERYONE}, {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}}]}
        return {"oneOf": [{"type": "string", "minLength": 1},
                          {"type": "object", "required": ["ask"], "additionalProperties": False,
                           "properties": {"ask": {"type": "object", "minProperties": 1,
                                                  "additionalProperties": {"type": "string", "minLength": 1}},
                                          "recommended": {"type": "string", "minLength": 1}}}]}

    def node(item):
        if isinstance(item, Leaf):
            return leaf(item)
        if isinstance(item, Each):
            return {"type": "object", "additionalProperties": node(item.value)}
        return {"type": "object", "additionalProperties": False,
                "properties": {name: node(sub) for name, sub in item.keys.items()}}

    body = node(SPEC)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "vataga engine settings (one layer)",
            "description": "Keys marked in settings.py as machine-only are valid here but refused outside the machine's engine.toml.",
            **body}


def instruction_path(instruction, repo=None, *, shipped):
    """The file of a role's `instruction`: an absolute path as it is (`~` expanded), else in the settings repository, else the
    shipped one of that name."""
    own = Path(instruction).expanduser()
    if own.is_absolute():
        return own
    if repo is not None and (Path(repo) / instruction).is_file():
        return Path(repo) / instruction
    return Path(shipped) / instruction


def _read(path):
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as error:
        raise SettingsError(f"{path}: not valid TOML: {error}") from error


def engine_file(machine_file):
    """The machine's `engine.toml`, the file `load` reads the machine layer from and `PUT /api/queue` edits."""
    return Path(machine_file).parent / ENGINE_FILE


def settings_repo(machine_file):
    """The settings repository: `VATAGA_CONFIG`, else `config_repo` of the machine file; None when neither names one."""
    value = os.environ.get(ENV_CONFIG)
    if not value and Path(machine_file).is_file():
        value = _read(Path(machine_file)).get("config_repo")
    return Path(value).expanduser() if isinstance(value, (str, os.PathLike)) and value else None


def _drops(name):
    def write(self, *args, **kwargs):
        self.memo = None
        return getattr(dict, name)(self, *args, **kwargs)
    return write


class _Values(dict):
    """The merged values with what was derived from them (`Settings.derived`); a write drops that."""
    memo = None
    __setitem__, __delitem__, __ior__ = _drops("__setitem__"), _drops("__delitem__"), _drops("__ior__")
    pop, popitem, clear, update, setdefault = (_drops(name) for name in ("pop", "popitem", "clear", "update", "setdefault"))


class Settings:
    def __init__(self, values, files, repo, segments=None, history=None, shipped=None):
        self.shipped = shipped      # the shipped data directory this was loaded from
        self.values = _Values(values)      # {path: (value, layer)}
        self.history = history if history is not None else {path: [(layer, value)] for path, (value, layer) in values.items()}
        # {path: [(layer, value), ...]}: what every layer set, the lowest first; `values` keeps the last
        self.files = files          # {layer: the file}
        self.repo = repo
        self.segments = segments if segments is not None else {path: tuple(path.split(".")) for path in values}
        self.problems = []          # the errors of a scheme workflow after the first (which `check` raises)
        self.warnings = []          # the warnings of the scheme check: `scheme_check.Problem`s

    def derived(self, key, make):
        """`make()`, made once per `key` until `values` change: the lists ask for the same things once per row. The caller changes
        nothing of what it gets (or copies it). Of values put in place of the loaded ones nothing is kept."""
        values = self.values
        if not isinstance(values, _Values):
            return make()
        if values.memo is None:
            values.memo = {}
        if key not in values.memo:
            values.memo[key] = make()
        return values.memo[key]

    def value(self, path, default=None):
        return self.values[path][0] if path in self.values else default

    def repository_value(self, repository, key):
        """`repositories.<name>.<key>`, else the shipped `repository_defaults.<key>`."""
        return self.value(f"repositories.{repository}.{key}", self.value(f"repository_defaults.{key}"))

    def workflow_value(self, repository, workflow, key, default=None):
        """`repositories.<repository>.workflows.<workflow>.<key>`, else `workflows.<workflow>.<key>` (C5). A leaf is replaced
        whole; a table key (`per`, `on`, `passes`, `limits`) is the shipped table with the repository's leaves laid over it."""
        paths = (f"repositories.{repository}.workflows.{workflow}.{key}", f"workflows.{workflow}.{key}")
        for path in paths:
            if path in self.values:
                return self.values[path][0]
        found = {}
        for path in reversed(paths):
            found.update(self.table(path))
        return found or default

    def scheme_table(self, repository, workflow):
        """The nested table `scheme.parse` takes for a scheme workflow: the leaves of `workflows.<workflow>` overlaid, leaf by leaf, by those of
        `repositories.<repository>.workflows.<workflow>`; None when the workflow has no `nodes`. Leaves are gathered by their segments (an id holds
        spaces and `:`), and only the keys of a scheme are taken (the old `steps` keys are not)."""
        heads = [("workflows", workflow)] + ([("repositories", repository, "workflows", workflow)] if repository else [])
        table = {}
        for head in heads:
            for path, parts in self.segments.items():
                if parts[:len(head)] != head or len(parts) == len(head) or parts[len(head)] not in schemes.TOP_KEYS:
                    continue
                node = table
                for part in parts[len(head):-1]:
                    node = node.setdefault(part, {})
                node[parts[-1]] = self.values[path][0]
        return table if "nodes" in table else None

    def scheme(self, repository, workflow):
        """The `Scheme` of a scheme workflow as `repository` sees it, None when it has no `nodes`; a table `parse` refuses is a `SettingsError`."""
        def make():
            table = self.scheme_table(repository, workflow)
            if table is None:
                return None
            try:
                return schemes.parse(workflow, table)
            except schemes.SchemeError as error:
                raise self.scheme_error(error.path, error.key, error.message, repository) from error
        return self.derived(("scheme", repository, workflow), make)      # a row of a list asks for it once per task

    def scheme_error(self, path, key, message, repository=None):
        """A `SettingsError` for `key` of the scheme entry at `path` (`workflows.<w>.edges.<id>`), naming the file of the layer that holds it."""
        heads = ([f"repositories.{repository}.{path}"] if repository else []) + [path]
        held = next((p for p in (f"{head}.{key}" for head in heads) if p in self.values), None) \
            or next((p for head in heads for p in self.values if p.startswith(f"{head}.")), None)
        file = self.files[self.layer(held)] if held else self.files[MACHINE]
        return SettingsError(f"{file}: {path} {key}: {message}" + (f" (repository {repository})" if repository else ""), path, key, repository)

    def table(self, path):
        """The leaves directly under `path` (a table whose keys the owner chooses, e.g. `agents.codex.models`): `{key: value}`."""
        prefix = f"{path}."
        return dict(self.derived(("table", path), lambda: {key[len(prefix):]: value for key, (value, _) in self.values.items() if key.startswith(prefix)}))

    def layer(self, path):
        return self.values[path][1]

    def names(self, table):
        """The names under `[<table>]` (roles, providers, workflows, repositories), in first-seen order."""
        def find():
            seen = []
            for path in self.values:
                parts = self.segments[path]
                name = parts[1] if len(parts) > 1 else None
                if parts[0] == table and name not in seen:
                    seen.append(name)
            return seen
        return list(self.derived(("names", table), find))

    def where(self, path, layer=None):
        return self.files[self.layer(path) if layer is None else layer]

    def is_scheme(self, repository, workflow):
        return self.derived(("is_scheme", repository, workflow), lambda: self.scheme_table(repository, workflow) is not None)

    def fail(self, path, message, repository=None, layer=None):
        raise SettingsError(f"{self.where(path, layer)}: {path} {message}", path, toml_key(self.segments.get(path) or path.split(".")), repository)

    def check_check_templates(self):
        """The templates of a check's table hold only the fields its registry entry fills; a role names a check that exists."""
        for path in self.values:
            parts = self.segments[path]
            table = parts[2:] if parts[0] == "repositories" else parts
            entry = CHECKS.get(table[0]) if table else None
            if entry is not None and ".".join(table[1:]) in entry.TEMPLATES:
                self.check_fields(path, entry.TEMPLATES[".".join(table[1:])])
        for role in self.names("roles"):
            name = self.value(f"roles.{role}.check")
            if name and name not in CHECKS:
                self.fail(f"roles.{role}.check", f"names {name!r}, which is no result check (known: {', '.join(CHECKS)})")
            for name in self.value(f"roles.{role}.inputs", []):
                if name not in INPUTS:
                    self.fail(f"roles.{role}.inputs", f"names {name!r}, which is no input (known: {', '.join(INPUTS)})")

    def check_fields(self, path, allowed):
        """The names of the placeholders of the template at `path`, all of them in `allowed`."""
        template = self.values[path][0]
        try:
            names = {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
        except ValueError as error:
            self.fail(path, f"is not a valid template ({error}): {template!r}")
        if names - allowed:
            self.fail(path, f"has unknown placeholders {sorted(names - allowed)}; allowed: {sorted(allowed)}")
        return names

    def check_templates(self):
        """The branch and folder templates: each needs `{number}` (else tasks collide) and only its own placeholders."""
        allowed = {"branch": {"number", "slug"}, "folder": {"number"}}
        for path in list(self.values):
            head, _, rest = path.partition(".")
            key = rest.rpartition(".")[2]
            if key not in allowed or head not in ("repositories", "repository_defaults"):
                continue
            if "number" not in self.check_fields(path, allowed[key]):
                self.fail(path, f"must contain {{number}}: {self.values[path][0]!r}")

    def check_stack_in_epic(self):
        """`stack_in_epic` needs `merge_method = "merge"`: squash and rebase rewrite the blocker's commits."""
        for repository in self.names("repositories"):
            if self.repository_value(repository, "stack_in_epic") and self.repository_value(repository, "merge_method") != MERGE_METHODS[0]:   # "merge", the first of the ways
                self.fail(f"repositories.{repository}.stack_in_epic", "is true, which needs merge_method = \"merge\" (squash and rebase rewrite the blocker's commits, "
                          "so a stacked pull request conflicts after the blocker merges)", repository)

    def check_works_on(self):
        """A workflow's `works_on` is an entry of `WORKS_ON`, its `starts_from` a `SOURCES` entry that yields it, its `folder` ends with `{id}`
        and starts unlike every other workflow's folder and the repository's."""
        from . import refs
        from .works_on import SOURCES, WORKS_ON      # works_on reads settings through refs
        for repository in ["", *self.names("repositories")]:
            starts = {}
            for workflow in refs.workflow_names(self, repository):
                value = lambda key: self.workflow_value(repository, workflow, key)
                path = lambda key: (f"repositories.{repository}.workflows.{workflow}.{key}"
                                    if f"repositories.{repository}.workflows.{workflow}.{key}" in self.values else f"workflows.{workflow}.{key}")
                works_on, source = value("works_on"), value("starts_from")
                if works_on is not None and works_on not in WORKS_ON:
                    self.fail(path("works_on"), f"is {works_on!r}, which is not one of: {', '.join(WORKS_ON)}")
                if source is not None and source not in SOURCES:
                    self.fail(path("starts_from"), f"is {source!r}, which is not one of: {', '.join(SOURCES)}")
                if works_on is not None and source is not None and SOURCES[source].yields != works_on:
                    self.fail(path("starts_from"), f"names the source {source!r}, which yields {SOURCES[source].yields!r}, not {works_on!r} (works_on of {workflow})")
                if (folder := value("folder")) is not None:
                    start, found, _ = folder.partition("{id}")
                    if not found or folder != start + "{id}" or "{" in start:
                        self.fail(path("folder"), f"must be a text ending with {{id}} and no other placeholder: {folder!r}")
                    starts[workflow] = start
            self.check_enabled(repository)
            if repository:
                self.check_host(repository)
            own = (self.repository_value(repository, "folder") or "").partition("{number}")[0] if repository else ""
            for workflow, start in starts.items():
                clash = [other for other, taken in {**starts, "the repository's folder": own}.items()
                         if other != workflow and taken and (start.startswith(taken) or taken.startswith(start))]
                if clash:
                    self.fail(f"workflows.{workflow}.folder", f"starts like the folder of {clash[0]}: {start!r}")

    def check_findings(self):
        """`findings.sources` names sources of `SOURCES` that yield `finding`; `findings.outcomes.needs_owner` lists allowed outcomes only."""
        from .works_on import SOURCES
        for repository in ["", *self.names("repositories")]:
            for head in ([f"repositories.{repository}"] if repository else []) + ["repository_defaults"]:
                if (path := f"{head}.findings.sources") in self.values:
                    for source in self.values[path][0]:
                        if source not in SOURCES:
                            self.fail(path, f"names {source!r}, which is not one of: {', '.join(SOURCES)}", repository or None)
                        if SOURCES[source].yields != "finding":
                            self.fail(path, f"names {source!r}, which yields {SOURCES[source].yields!r}, not 'finding'", repository or None)
                    break
            allowed = self.repository_value(repository, "findings.outcomes.allowed") or []
            for head in ([f"repositories.{repository}"] if repository else []) + ["repository_defaults"]:
                if (path := f"{head}.findings.outcomes.needs_owner") in self.values:
                    for outcome in self.values[path][0]:
                        if outcome not in allowed:
                            self.fail(path, f"names {outcome!r}, which findings.outcomes.allowed ({', '.join(allowed)}) does not allow", repository or None)
                    break

    def check_host(self, repository):
        """Every workflow a repository runs can be served by its code host: a method its scheme (nodes and the facts it reads) and its `works_on` call
        is in the host's `supports()`; the error names the host, the workflow and the method."""
        from . import refs, scheme_check, trackers
        from .works_on import WORKS_ON
        enabled = refs.enabled(self, repository)
        if not enabled:
            return
        supported = trackers.host_supports(self, repository)
        if supported is None:
            return
        for workflow in enabled:
            needs = ([("its nodes and the facts it reads", method) for method in scheme_check.needs_host(self.scheme(repository, workflow))]
                     if self.is_scheme(repository, workflow) else [])      # a workflow with no nodes runs nothing
            works_on = WORKS_ON.get(self.workflow_value(repository, workflow, "works_on"))
            needs += [("its works_on", method) for method in (works_on.needs_host if works_on else ())]
            for why, method in needs:
                if method not in supported:
                    self.fail(f"repositories.{repository}.code_host", f"is {self.repository_value(repository, 'code_host')!r}, whose host lacks {method!r}, "
                              f"which the workflow {workflow!r} needs ({why})", repository)

    def check_enabled(self, repository):
        """Among a repository's enabled workflows at most one works on epics, at most one finds its references in each source, and its task and epic workflows read
        their base from the same place (`base_from`)."""
        from . import refs
        sources, bases = {}, {}
        on_epics = [w for w in refs.enabled(self, repository) if self.workflow_value(repository, w, "works_on") == "epic"]
        if len(on_epics) > 1:
            own = f"repositories.{repository}.workflows.{on_epics[1]}.works_on"
            self.fail(own if own in self.values else "repository_defaults.workflows",
                      f"enables {' and '.join(on_epics)} {f'for {repository}' if repository else 'by default'}, each with works_on = 'epic': "
                      "a repository runs at most one such workflow", repository or None)
        for workflow in refs.enabled(self, repository):
            source = self.workflow_value(repository, workflow, "starts_from")
            if source is not None and source in sources:
                self.fail(f"workflows.{workflow}.starts_from", f"is {source!r} like {sources[source]}: enable one of {sources[source]} and {workflow}, they find the same references")
            sources.setdefault(source, workflow)
            works_on = self.workflow_value(repository, workflow, "works_on")
            if works_on in ("task", "epic"):
                bases.setdefault(self.workflow_value(repository, workflow, "base_from", "remote"), []).append(workflow)
        if len(bases) > 1:
            self.fail(f"workflows.{next(iter(bases.values()))[0]}.base_from",
                      "differs from the base_from of the other enabled task and epic workflows: " + "; ".join(f"{base}: {', '.join(names)}" for base, names in bases.items()))

    def check_schedule(self):
        for key in ("queue.schedule", "telegram.quiet_hours"):
            for window in self.value(key, []):
                if not WINDOW.fullmatch(window) or any(int(h) > 23 or int(m) > 59 for h, m in re.findall(r"(\d\d):(\d\d)", window)):
                    self.fail(key, f"has {window!r}, which is not a window of hours and minutes like \"22:00-07:00\"")

    def check_web(self):
        for key in ("web.page", "web.api_url"):
            value = self.value(key)
            if value is not None and not value.startswith("https://"):
                self.fail(key, f"must be an https URL: {value!r}")

    def check_look(self):
        """`look.theme` is a readable theme, `look.font` one of `look.fonts`, `look.language` a language with a table."""
        from . import look      # look reads settings' files only through the machine folder
        folder = self.files[MACHINE].parent
        try:
            look.theme(self.value("look.theme"), folder)
        except ValueError as error:
            self.fail("look.theme", f"{error}")
        font = self.value("look.font")
        if font and font not in self.value("look.fonts"):
            self.fail("look.font", f"is {font!r}, which is not one of look.fonts ({', '.join(self.value('look.fonts'))})")
        language = self.value("look.language")
        if language and language not in look.languages(folder):
            self.fail("look.language", f"is {language!r}, which has no table (known: {', '.join(look.languages(folder))})")

    def check_languages(self):
        """Every value of `repository_defaults.languages.<key>` and `repositories.<name>.languages.<key>` is `\"\"` or a tag of
        `languages.names()` — the value of every layer, not only the effective one; the error names the key, the value and
        the file of the layer that holds it."""
        from . import languages      # languages reads the shipped data directory only
        known = languages.names()
        for path, layers in self.history.items():
            parts = self.segments.get(path) or tuple(path.split("."))
            if len(parts) in (3, 4) and parts[-2] == "languages" and parts[0] in ("repository_defaults", "repositories"):
                for layer, value in layers:
                    if value and value not in known:
                        self.fail(path, f"is {value!r}, which is no language tag (known: {', '.join(known)})", layer=layer)

    def check_ports(self):
        if self.value("api.port") == self.value("api.public_port"):
            self.fail("api.public_port", f"must differ from api.port ({self.value('api.port')})")

    def check_chat_send(self):
        for adapter in AGENTS:
            path = f"agents.{adapter}.chat_send"
            template = self.value(path)
            if template is None:
                continue
            try:
                names = {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
            except ValueError as error:
                self.fail(path, f"is not a valid template ({error}): {template!r}")
            if not {"session", "text"} <= names:
                self.fail(path, f"must hold the placeholders ['session', 'text']; it has {sorted(names)}")

    def check(self):
        """What refers to something else: a workflow's steps and `on`, a role's models; the templates, the schedule."""
        self.check_templates()
        self.check_check_templates()
        self.check_base_order()
        self.check_works_on()
        self.check_stack_in_epic()
        self.check_findings()
        self.check_schedule()
        self.check_web()
        self.check_look()
        self.check_languages()
        self.check_ports()
        self.check_chat_send()
        self.check_adapters()
        self.check_question_bounds()
        self.check_answered_by()
        self.check_live_check()
        self.check_surfaces()
        self.check_tools()
        from . import refs      # refs reads settings
        for repository in ["", *self.names("repositories")]:
            refs.prefixes(self, repository)
        providers = self.names("providers")
        for role in self.names("roles"):
            path = f"roles.{role}.models"
            for model in self.value(path, []):
                provider, _, name = model.partition(":")
                if not name:
                    self.fail(path, f"{model!r} is not provider:model")
                if provider not in providers:
                    self.fail(path, f"{model!r}: unknown provider {provider!r} (known: {', '.join(providers)})")
        roles = self.names("roles")
        from . import model_rules
        model_rules.check(self)
        for step in self.value("report.review_steps", []):
            if step not in roles:
                self.fail("report.review_steps", f"names {step!r}, which is not a role")
        for name, rule in self.table("report.causes").items():
            if not any(rule.keys() == keys and all(isinstance(rule[key], str) and rule[key] for key in keys) for keys in CAUSE_RULES):
                self.fail(f"report.causes.{name}", "must be {step, result}, {aborted} or {waiting_prefix}, each a non-empty string")
        for role in roles:
            path = f"roles.{role}.passes"
            for result in self.value(path, []):
                if result not in self.value(f"roles.{role}.verdicts", []):
                    self.fail(path, f"names {result!r}, which is not one of the role's verdicts")
        for workflow in self.names("workflows"):
            self.check_workflow(workflow, "")
        for repository in self.names("repositories"):
            own = {name for path, parts in self.segments.items() if parts[:2] == ("repositories", repository) and parts[2:3] == ("workflows",)
                   for name in parts[3:4]}
            for workflow in [*self.names("workflows"), *sorted(own - set(self.names("workflows")))]:
                self.check_workflow(workflow, repository)

    def check_live_check(self):
        """A `live_check.env` value is exactly `{file:PATH}`: a literal or `{env:NAME}` would put a secret in a settings file or an
        environment the roles do not own; the error names the key, never the value."""
        for path, (value, _) in self.values.items():
            parts = self.segments.get(path) or tuple(path.split("."))
            if len(parts) >= 3 and parts[-2] == "env" and (parts[-3] == "live_check" or (len(parts) >= 5 and parts[-5] == "live_check" and parts[-4] == "surfaces")):
                if not (isinstance(value, str) and LIVE_CHECK_REFERENCE.fullmatch(value)):
                    self.fail(path, "must be a reference to a file, `{file:PATH}`")

    def surface_paths(self):
        """`(path, surface, key)` of every leaf directly under a surface (`env` entries excluded) of `repository_defaults` or a repository."""
        for path in self.values:
            parts = self.segments.get(path) or tuple(path.split("."))
            head = 1 if parts[0] == "repository_defaults" else 2 if parts[0] == "repositories" else None
            if head is not None and len(parts) == head + 4 and parts[head:head + 2] == ("live_check", "surfaces"):
                yield path, parts[head + 2], parts[head + 3]

    def check_surfaces(self):
        """`stands.<s>.outputs` names, a surface's `stand`, `when`, `tools` and `instructions`; each error names the key."""
        from . import cel, journal_facts      # noqa: F401  (registers the journal facts)
        from .fact_registry import FACTS
        from .scheme_check import _walk
        for path, parts in self.segments.items():
            if parts[0] == "stands" and len(parts) == 4 and parts[2] == "outputs" and not STAND_OUTPUT_PATTERN.fullmatch(parts[3]):
                self.fail(path, f"names an output {parts[3]!r}: a name matches [a-z][a-z0-9_]*")
        stands = self.names("stands")
        for path, _name, key in self.surface_paths():
            value = self.values[path][0]
            if key == "stand" and value and value not in stands:
                self.fail(path, f"names the stand {value!r}, which is not a key of stands (known: {', '.join(stands) or 'none'})")
            elif key == "tools":
                for tool in value:
                    if tool not in TOOLS:
                        self.fail(path, f"names the tool {tool!r}, which is not one of {', '.join(TOOLS)}")
            elif key == "instructions" and value.startswith("worktree:"):
                relative = value[len("worktree:"):]
                if not relative or relative.startswith("/") or ".." in relative.replace("\\", "/").split("/"):
                    self.fail(path, "must be worktree:<relative path> without .. and not absolute")
            elif key == "when":
                try:
                    expr = cel.parse(value)
                except cel.CelError as error:
                    self.fail(path, f"is not a condition: {error}")
                for node in _walk(expr):
                    if isinstance(node, cel.Call):
                        found, given = FACTS.get(node.name), len(node.args)
                        wanted = len(found.args) if found else 0
                        what, label = node.name, f"{node.name}()"
                    elif isinstance(node, cel.Name):
                        found, given, what, label = FACTS.get(node.parts[0]), 0, node.parts[0], node.parts[0]
                        wanted = len(found.args) if found else 0
                    else:
                        continue
                    if found is None:
                        self.fail(path, f"names {what!r}, which is not a fact")
                    if found.kind != "live":
                        self.fail(path, f"names {what!r}, a journal fact: only live facts are allowed")
                    if given != wanted:
                        self.fail(path, f"calls {what!r} with {given} arguments; it takes {wanted}")

    def check_tools(self):
        """`roles.<r>.tools` and `agents.<a>.tools.<t>` name keys of `tools.TOOLS`."""
        for path, parts in self.segments.items():
            if parts[0] == "roles" and len(parts) == 3 and parts[2] == "tools":
                for tool in self.values[path][0]:
                    if tool not in TOOLS:
                        self.fail(path, f"names the tool {tool!r}, which is not one of {', '.join(TOOLS)}")
            elif parts[0] == "agents" and len(parts) == 5 and parts[2] == "tools" and parts[3] not in TOOLS:
                self.fail(path, f"names the tool {parts[3]!r}, which is not one of {', '.join(TOOLS)}")

    def check_answered_by(self):
        """`questions.answered_by` is `owner` or the name of a role of `roles.*`; the error names the path, the key and the repository."""
        from .vocabulary import OWNER
        roles = self.names("roles")
        for repository in ["", *self.names("repositories")]:
            for head in ([f"repositories.{repository}"] if repository else []) + ["repository_defaults"]:
                if (path := f"{head}.questions.answered_by") in self.values:
                    name = self.values[path][0]
                    if name != OWNER and name not in roles:
                        self.fail(path, f"names {name!r}, which is `{OWNER}` or a role of roles.* (known: {', '.join(roles)})", repository or None)
                    break

    def check_question_bounds(self):
        """The inbox's structured question: `inbox.option_id` is a regular expression, and the largest message a question can make
        (the question and every option's label and detail) stays within the 4096 characters of a Telegram message."""
        try:
            re.compile(self.value("inbox.option_id"))
        except re.error as error:
            self.fail("inbox.option_id", f"is not a regular expression ({error})")
        largest = self.value("inbox.question_max") + self.value("inbox.options_max") * (self.value("inbox.label_max") + self.value("inbox.detail_max"))
        if largest > MESSAGE_MAX:
            self.fail("inbox.question_max", f"with inbox.options_max, label_max and detail_max allows a message of {largest} characters, over the {MESSAGE_MAX} of one")

    def check_adapters(self):
        """A repository's `tracker` or `code_host` of the form `process:<name>` names an adapter that has a `command`."""
        for repository in self.names("repositories"):
            for key in ("tracker", "code_host"):
                value = self.repository_value(repository, key) or ""
                name = value.partition(":")[2] if value.startswith("process:") else None
                if name is not None and not self.value(f"adapters.{name}.command"):
                    path = f"repositories.{repository}.{key}" if f"repositories.{repository}.{key}" in self.values else f"repository_defaults.{key}"
                    self.fail(path, f"names the adapter {name!r}, which has no [adapters.{name}] command", repository)

    def wpath(self, repository, workflow, tail):
        """The path that holds the effective `<tail>` of a workflow: the repository's own, else the global one."""
        own = f"repositories.{repository}.workflows.{workflow}.{tail}"
        return own if repository and own in self.values else f"workflows.{workflow}.{tail}"

    def check_workflow(self, workflow, repository):
        """One workflow as `repository` (empty: no repository) sees it: a scheme (it has `nodes`) is checked by `check_scheme`. Any other holds
        the old `steps` leaves, which stay in `SPEC` until 48c and run nothing: the engine builds a flow from a scheme only (`run.flow_of_settings`)."""
        if self.is_scheme(repository, workflow):
            self.check_scheme(workflow, repository)

    def check_scheme(self, workflow, repository):
        """A workflow with `nodes`: not beside `steps`, and its scheme through `scheme_check.check`; the first error is raised (each names
        path, key and repository), the others are kept in `problems`, the warnings in `warnings`."""
        from . import scheme_check, trackers
        repository = repository or None
        if self.workflow_value(repository or "", workflow, "steps") is not None:
            path = self.wpath(repository or "", workflow, "steps")
            self.fail(path, "is set beside `nodes`: a workflow has `steps` or `nodes`, not both", repository)
        found = self.scheme(repository, workflow)
        from . import refs
        # the host's methods matter to a workflow the repository runs (`check_host` names the host); a disabled one is not refused for them
        supported = trackers.host_supports(self, repository) if repository and workflow in refs.enabled(self, repository) else None
        problems = scheme_check.check(found, SettingsLive(self, repository), supported)
        self.warnings += [p for p in problems if p.level == "warning"]
        errors = [self.scheme_error(p.path, p.key, p.message, repository) for p in problems if p.level == "error"]
        if errors:
            self.problems += errors[1:]
            errors[0].others = errors[1:]
            raise errors[0]

    def check_base_order(self):
        """Every key of a `base_order` is one of `targets.SORT_KEYS`; every `base_date_pattern` is a regular expression."""
        from .targets import SORT_KEYS
        for path in [p for p in self.values if p.rpartition(".")[2] in ("base_order", "base_date_pattern")]:
            value = self.values[path][0]
            if path.endswith("base_date_pattern"):
                try:
                    re.compile(value)
                except re.error as error:
                    self.fail(path, f"is not a regular expression: {error}")
                continue
            for key in (key for row in value for key in row):
                if key not in SORT_KEYS:
                    self.fail(path, f"names {key!r}: no such sort key (one of {', '.join(SORT_KEYS)})")

    def lines(self):
        return [f"{path} = {json.dumps(value)}  ({layer})" for path, (value, layer) in self.values.items()]


def is_scheme(loaded, repository, workflow):
    """Whether the workflow is a scheme (has `nodes`) as `repository` sees it."""
    return loaded.is_scheme(repository, workflow)


class SettingsLive:
    """The live settings the interpreter and the scheme check read (`replay.Live`), from a merge and the repository it is for."""

    def __init__(self, loaded, repository):
        self.loaded, self.repository = loaded, repository

    def passes(self, role):
        return frozenset(self.loaded.value(f"roles.{role}.passes", []))

    def rounds(self, role):
        return self.loaded.value(f"roles.{role}.rounds")

    def verdicts(self, role):
        return tuple(self.loaded.value(f"roles.{role}.verdicts", []))

    def writes_code(self, role):
        return bool(self.loaded.value(f"roles.{role}.writes_code", False))

    def setting(self, key):
        from .settings_view import secret
        value = self.loaded.repository_value(self.repository, key)
        return None if secret(tuple(key.split(".")), value) else value

    def setting_known(self, key):
        from .settings_view import secret
        parts = ("repository_defaults", *key.split("."))
        return leaf_of(parts) is not None and not secret(parts, None)


def repository_table(loaded, repository):
    """The nested table of a repository's settings an adapter gets in `hello`: `repository_defaults` overlaid by `repositories.<repository>`
    (as `load` merged them), nested by the keys' segments; a secret key's value is left out, a `*_file` key's path stays."""
    from .settings_view import secret      # settings_view imports this module
    table = {}
    for head, size in ((("repository_defaults",), 1), (("repositories", repository), 2)):
        for path, (value, _) in loaded.values.items():
            parts = loaded.segments.get(path) or tuple(path.split("."))
            if parts[:size] != head or len(parts) == size or secret(parts, value):
                continue
            node = table
            for part in parts[size:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value
    return table


def handed_over(loaded, repository):
    """Whether the machine's settings hand `repository` over to the engine."""
    return loaded.value(f"repositories.{repository}.engine") == HANDED


def require_handed_over(loaded, repository):
    if not handed_over(loaded, repository):
        raise NotHandedOver(f"engine: {repository} is not handed over: the old code serves it "
                            f"(set repositories.{repository}.engine = \"{HANDED}\" in {loaded.files[MACHINE]})")


def load(repository=None, machine_file=None, machine_text=None, *, shipped=None):
    """The merged settings for `repository` (None: no repository layer). With `machine_text` the machine layer is that text, not
    the file's."""
    if machine_file is None:
        machine_file = Path.home() / ".config" / "vataga" / "machine.toml"
    if shipped is None:
        raise SettingsError("settings.load needs the shipped data directory: pass shipped=")
    shipped = Path(shipped)
    machine_file = Path(machine_file)
    machine_path = engine_file(machine_file)
    if machine_text is not None:
        try:
            machine_table = tomllib.loads(machine_text)
        except tomllib.TOMLDecodeError as error:
            raise SettingsError(f"{machine_path}: not valid TOML: {error}") from error
    else:
        machine_table = _read(machine_path) if machine_path.is_file() else {}
    machine_values = flatten(machine_table, SPEC, MACHINE, machine_path)
    hub_url = machine_values.get("hub.url", "")
    repo = None if hub_url else settings_repo(machine_file)
    layers = [(SHIPPED, shipped / "defaults.toml")]
    if repository and hub_url:
        layers.append((REPOSITORY, machine_file.parent / "fleet" / f"{repository}.toml"))
    elif repository and repo is not None:
        layers.append((REPOSITORY, repo / REPOSITORY_FOLDER / f"{repository}.toml"))
    if hub_url:
        layers.append((FLEET, machine_file.parent / "fleet.toml"))
    layers.append((MACHINE, machine_path))
    values, files, segments, history = {}, {}, {}, {}
    for layer, file in layers:
        files[layer] = file
        if layer == MACHINE:
            table = machine_table
        elif file.is_file():
            table = _read(file)
        else:
            continue
        # Hub-sent repository files use fleet ownership rules, not the solo repository restriction.
        flat = flatten(table, SPEC, FLEET if hub_url and layer == REPOSITORY else layer, file, segments=segments)
        for path, value in flat.items():
            own = _is_own(segments[path])
            key = toml_key(segments[path])
            if hub_url and layer == MACHINE and not own:
                raise SettingsError(f"{file}: {path} is decided by the hub ({hub_url}); remove it from this file", path, key)
            if hub_url and layer in (FLEET, REPOSITORY) and own:
                raise SettingsError(f"{file}: {path} is this machine's own key; the hub may not send it", path, key)
            values[path] = (value, layer)
            history.setdefault(path, []).append((layer, value))
    found = Settings(values, files, repo, segments, history, shipped)
    found.check()
    return found


def machine_name(loaded):
    name = loaded.value("machine.name")
    if name:
        return name
    host = socket.gethostname().lower()
    match = re.match(r"[a-z0-9][a-z0-9-]{0,31}", host)
    return match.group() if match else "0"


def path_of(loaded, key: str, machine_file: Path) -> Path:
    path = Path(loaded.value(key)).expanduser()
    return path if path.is_absolute() else Path(machine_file).parent / path


def validate(machine_file, machine_text):
    """Raise the first `SettingsError` the machine layer `machine_text` has: as the merge without a repository, then as the merge
    of every repository it lists. `repository` of the error is the repository it failed for."""
    from .. import shipped as data
    shipped = data.DIR
    for name in load(None, machine_file, machine_text, shipped=shipped).names("repositories"):
        try:
            load(name, machine_file, machine_text, shipped=shipped)
        except SettingsError as error:
            if error.repository is None:
                error.repository = name
            raise
