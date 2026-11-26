"""Resolve adapter entry points and construct adapters from settings."""
from importlib.metadata import entry_points
from pathlib import Path


class SecretReader:
    def read(self, name: str) -> str:
        return Path(name).expanduser().read_text(encoding="utf-8").strip()


class Registry:
    def resolve(self, port, setting):
        if isinstance(setting, str):
            name, settings = setting, {}
        elif isinstance(setting, dict):
            settings = dict(setting)
            name = settings.pop("adapter", None)
        else:
            raise ValueError(f"invalid adapter setting for {port!r}")
        if not isinstance(name, str) or not name:
            raise ValueError(f"invalid adapter name for {port!r}")
        return name, settings

    def build(self, port, setting, secrets):
        name, settings = self.resolve(port, setting)
        key = f"{port}.{name}"
        matches = list(entry_points(group="harness.adapters", name=key))
        if not matches:
            raise ValueError(f"unknown adapter {key!r}")
        if len(matches) != 1:
            raise ValueError(f"multiple adapters registered as {key!r}")
        return matches[0].load()(settings, secrets)
