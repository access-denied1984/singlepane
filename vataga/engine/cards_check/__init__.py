"""The result check `cards`: a role that cuts a card into parts (or refuses to) and reports the parts (the registry entry in `..checks`).

There is nothing to choose before the role starts, so `select` gives an empty selection: the start journals a `check` and `problems` reads the answer.
"""
NAME = "cards"
NONE = "no cards"                # never returned by `select`: the role is always started
INVALID = "invalid result"       # the answer does not keep to the shape of the parts
SETTINGS = {}
TEMPLATES = {}
CUTTING = ("split", "remainder")


def select(ctx, role, folder):
    return {}


def refusal(ctx, selection):
    return []


def prompt(ctx, selection, last_checks, tail_lines):
    return ""


def record(selection, mask):
    return {}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _needs(parts):
    """What is wrong with the `needs` of the parts: not integers, out of the list, itself, a cycle."""
    found, graph = [], {}
    for i, one in enumerate(parts):
        needs = one.get("needs", [])
        if not isinstance(needs, list) or not all(isinstance(n, int) and not isinstance(n, bool) for n in needs):
            found.append(f"part {i}: needs is a list of integers, the 0-based indices of the parts it waits for")
            continue
        bad = [n for n in needs if not 0 <= n < len(parts) or n == i]
        if bad:
            found.append(f"part {i}: needs {bad} name no other part of the list")
            continue
        graph[i] = needs
    if not found:
        state = {}

        def cyclic(node):
            if state.get(node) == 1:
                return True
            if state.get(node) == 2:
                return False
            state[node] = 1
            if any(cyclic(n) for n in graph[node]):
                return True
            state[node] = 2
            return False

        if any(cyclic(i) for i in graph):
            found.append("needs of the parts make a cycle")
    return found


def problems(verdict, data, record):
    """What makes `data` of a role that answered `verdict` invalid; [] when valid."""
    data = data if isinstance(data, dict) else {}
    if verdict == "refuse":
        return [] if _text(data.get("reason")) else ["refuse: data.reason is the reason, a text that is not empty"]
    if verdict not in CUTTING:
        return []
    parts = data.get("tasks")
    if not isinstance(parts, list):
        return [f"{verdict}: data.tasks is the list of the parts"]
    least = 2 if verdict == "split" else 1
    found = [f"{verdict}: data.tasks holds at least {least} part{'s' if least > 1 else ''}"] if len(parts) < least else []
    for i, one in enumerate(parts):
        if not isinstance(one, dict):
            found.append(f"part {i}: an object with title, body and result")
        else:
            found += [f"part {i}: {key} is a text that is not empty" for key in ("title", "body", "result") if not _text(one.get(key))]
    if found:
        return found
    if verdict == "remainder":
        return [f"part {i}: a remainder's part has no needs" for i, one in enumerate(parts) if "needs" in one]
    return _needs(parts)
