"""What a journal entry says about who wrote it: its role and its token."""
from typing import Iterable


ROLE = "role"      # the `source` of a result of a role that is not the answering one


def source_of(role: str, answering: str | None = None) -> str:
    """The `source` of a result of `role`: its own name for the role that answers questions before the owner (`questions.answered_by`:
    the task page and the report show who decided), else `role`."""
    return role if answering and role == answering else ROLE


def is_role_source(entry: dict) -> bool:
    """Whether the `source` of an entry is a role's: `role`, or the name of the role it carries (the answering role's own)."""
    source = entry.get("source")
    return source == ROLE or (isinstance(source, str) and role_of(entry, [source]) == source)


def answered_by_role(entry: dict) -> bool:
    """Whether the entry is the `answer` of the role that answers questions before the owner: its `source` is that role's name."""
    return entry.get("result") == "answer" and entry.get("source") != ROLE and is_role_source(entry)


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
