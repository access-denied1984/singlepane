"""Store registry: bind a store by name, resolve it on demand.

Tests inject their own stores via ``bind_store(name, store)``.
Production code resolves the default store (``"retro"``) that
the harness binds before starting retro work.

Public API
----------
bind_store(name, store) – register a store instance.
resolve_store(name)     – return the bound store (``"retro"`` by default).
make_store(machine)
                          – build a GitStore or DirStore from a
                            machine config and bind it as "retro".
"""

from typing import Any

from .dir_store import DirStore
from .git_store import GitStore

_store_registry: dict[str, Any] = {}
_DEFAULT_NAME = "retro"


def bind_store(name: str, store: Any) -> None:
    """Register *store* under *name* so ``resolve_store`` can find it."""
    _store_registry[name] = store


def resolve_store(name: str | None = None) -> Any:
    """Return the store bound under *name* (defaults to ``"retro"``).

    Raises ``RuntimeError`` if no store is bound.
    """
    if name is None:
        name = _DEFAULT_NAME
    store = _store_registry.get(name)
    if store is None:
        raise RuntimeError(
            f"no store bound for {name!r}; "
            f"bind one with registry.bind_store({name!r}, <store>) first"
        )
    return store


def make_store(machine):
    """Build and bind the configured retro store."""
    from ..cli import notifier

    spec = machine.retro
    adapters = {
        "dir": lambda: DirStore(spec["path"]),
        "git": lambda: GitStore(spec["path"], owner_notify=notifier(machine)),
    }
    try:
        store = adapters[spec["type"]]()
    except KeyError as error:
        raise ValueError("retro configuration requires a type (dir or git) and path") from error
    bind_store(_DEFAULT_NAME, store)
    return store
