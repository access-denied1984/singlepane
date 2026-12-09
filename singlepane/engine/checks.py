"""The registry of result checks: `roles.<r>.check = "<name>"` names the entry that reads what the role gives back.

An entry is a module with `NAME`, `NONE` (the verdict of a role that is not started), `INVALID` (the verdict of a report that fails the
check), `FINDING_FIELDS` (the string fields of a finding that the task made of it names), `SETTINGS` (its table, named as the check: `name: (kind, empty, description)` or a sub-table), `TEMPLATES` (the settings that hold `{fields}`, and which), and the functions `select(ctx, role, folder)`,
`refusal(ctx, selection)` (the reasons not to start; `[]` starts), `prompt(ctx, selection, last_checks, tail_lines)`,
`record(selection, mask)` (what the start journals) and `problems(verdict, data, record)`. The engine calls these, never a module by name.
"""
from . import walk

CHECKS = {walk.NAME: walk}
