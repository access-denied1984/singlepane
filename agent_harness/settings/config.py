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
class Machine:
    pools: dict
    tiers: dict
    limits: Limits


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
    return Machine(pools, dict(raw.get("tiers", {})), limits)
