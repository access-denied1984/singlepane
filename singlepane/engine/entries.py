"""What a journal entry says about who wrote it: its role and its token."""
from typing import Iterable


ORCHESTRATOR = "orchestrator"                   # the role that answers a task's questions before the owner (`questions.answered_by`)
ROLE_SOURCES = ("role", ORCHESTRATOR)           # the `source` of a role's result: the orchestrator's own says who decided


def source_of(role: str) -> str:
    """The `source` of a result of `role`: `orchestrator` for the orchestrator's (the task page and the report show who decided), else `role`."""
    return ORCHESTRATOR if role == ORCHESTRATOR else "role"


def role_of(entry: dict, roles: Iterable[str]) -> str | None:
    """The role of a journal entry: its `role` key; else, for a legacy entry whose `step` or `started` is a role name, that name; else None."""
    if isinstance(entry.get("role"), str) and entry["role"]:
        return entry["role"]
    roles = set(roles)
    return next((name for name in (entry.get("step"), entry.get("started")) if isinstance(name, str) and name in roles), None)


def token_of(entry: dict) -> str:
    """The token an entry belongs to: `""` is the main token."""
    return entry["token"] if isinstance(entry.get("token"), str) else ""


def closing_token(entry: dict) -> str:
    """The token whose question a `step` or `started` entry closes: its own, or `of`, which an owner's retry (it has no token) names."""
    return entry["of"] if isinstance(entry.get("of"), str) else token_of(entry)
