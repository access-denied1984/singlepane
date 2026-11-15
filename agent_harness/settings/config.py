"""The machine configuration: subscription pools, tiers and limits (`~/.config/agent-harness/machine.toml`)."""
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .governor import Limits

DEFAULT_PATH = Path.home() / ".config" / "agent-harness" / "machine.toml"
CLIENTS = {"claude", "codex"}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Pool:
    name: str
    client: str
    binary: str
    env: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Project:
    """A project this machine runs epics for; its issues are epics `<key>-<number>`."""
    name: str
    repo: str
    key: str
    target: str = "master"
    identity: str | None = None
    utc: bool = False
    detail: str = "minimal"         # owner messages: "minimal" (work) or "full" (home server)
    tracker: str = "forgejo"
    token_file: str | None = None
    ca_file: str | None = None
    notes: str | None = None        # appended to every worker brief: how to run the tests, local quirks


@dataclass(frozen=True)
class Machine:
    pools: dict
    tiers: dict
    limits: Limits
    projects: dict = field(default_factory=dict)
    owner_channel: str | None = None   # `hermes send -t` target


def expand(value):
    return str(Path(value).expanduser()) if value else value


def project_for_epic(machine, epic_id):
    key = epic_id.rsplit("-", 1)[0]
    for project in machine.projects.values():
        if project.key == key:
            return project
    raise ConfigError(f"no project with key {key} in the machine config")


def load(path=DEFAULT_PATH):
    path = Path(path).expanduser()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as error:
        raise ConfigError(f"no machine config at {path}; start from harness/machine.example.toml") from error
    pools = {}
    for name, spec in raw.get("pools", {}).items():
        client = spec.get("client")
        if client not in CLIENTS:
            raise ConfigError(f"pool {name}: client must be one of {sorted(CLIENTS)}, not {client!r}")
        pools[name] = Pool(name, client, spec.get("binary", client), dict(spec.get("env", {})))
    if not pools:
        raise ConfigError(f"{path}: no [pools]")
    limits = Limits(**{k: int(v) for k, v in raw.get("limits", {}).items()})
    projects = {}
    for name, spec in raw.get("projects", {}).items():
        if not spec.get("repo") or not spec.get("key"):
            raise ConfigError(f"project {name}: repo and key are required")
        spec = dict(spec, **{k: expand(spec.get(k)) for k in ("repo", "token_file", "ca_file")})
        projects[name] = Project(name=name, **spec)
    return Machine(pools, dict(raw.get("tiers", {})), limits, projects, raw.get("owner", {}).get("channel"))
