"""Store registry: bind a store by name, resolve it on demand.

Tests inject their own stores via ``bind_store(name, store)``.
Production code resolves the default store (``"retro"``) that
the harness binds before starting retro work.

Public API
----------
bind_store(name, store) – register a store instance.
resolve_store(name)     – return the bound store (``"retro"`` by default).
"""

from typing import Any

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
