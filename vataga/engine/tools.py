"""The tools a role may be given besides its model (`roles.<r>.tools`, `live_check.surfaces.<f>.tools`)."""
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

TOOLS: dict[str, str] = {"browser": "drives a web browser"}     # name -> description; the only code-side list

FILE = "tools.json"      # <state>/tools.json: {"<adapter>/<tool>": {"ready": bool, "at": float}}


def needed(loaded, role: str, surfaces: list[str], repository: str) -> list[str]:
    """The tools of `roles.<role>.tools` and of the named surfaces of `repository`, sorted, each once."""
    found = set(loaded.value(f"roles.{role}.tools", []))
    for surface in surfaces:
        found.update(loaded.repository_value(repository, f"live_check.surfaces.{surface}.tools") or [])
    return sorted(found)


def configured(loaded) -> list[tuple[str, str]]:
    """Every `(adapter, tool)` the settings give an `agents.<a>.tools.<t>` table."""
    found = []
    for path in loaded.values:
        parts = loaded.segments[path]
        if len(parts) == 5 and parts[0] == "agents" and parts[2] == "tools" and (parts[1], parts[3]) not in found:
            found.append((parts[1], parts[3]))
    return found


def args(loaded, adapter: str, tools: list[str]) -> list[str]:
    """The `args` of each tool for `adapter`, concatenated in the order of `tools`, the words `{folder}` etc. not replaced."""
    return [word for tool in tools for word in loaded.value(f"agents.{adapter}.tools.{tool}.args", [])]


def install(loaded, adapter: str, tool: str) -> str:
    return loaded.value(f"agents.{adapter}.tools.{tool}.install", "")


def _answers(state: Path) -> dict:
    try:
        found = json.loads((Path(state) / FILE).read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def ready(loaded, adapter: str, tool: str, now: float, state: Path) -> bool:
    """True when the tool's `check` exits 0; an answer younger than `tools.check_ttl` seconds in `<state>/tools.json` is reused."""
    key = f"{adapter}/{tool}"
    answers = _answers(state)
    kept = answers.get(key)
    if isinstance(kept, dict) and isinstance(kept.get("at"), (int, float)) and 0 <= now - kept["at"] < loaded.value("tools.check_ttl"):
        return bool(kept.get("ready"))
    command = loaded.value(f"agents.{adapter}.tools.{tool}.check")
    try:
        found = bool(command) and subprocess.run(shlex.split(command), timeout=loaded.value("tools.check_timeout"), stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (subprocess.TimeoutExpired, OSError, ValueError):
        found = False
    answers[key] = {"ready": found, "at": now}
    Path(state).mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=state, delete=False) as out:
        json.dump(answers, out)
    os.replace(out.name, Path(state) / FILE)
    return found


def lacking(loaded, tools: list[str], now: float, state: Path) -> Callable[[str], str | None]:
    """`lacks(model)`: `no tool <t>` for the first tool the model's adapter has no entry for or has not ready, else None."""
    from . import agents

    def lacks(model):
        adapter = agents.adapter_name(loaded, model.partition(":")[0])
        for tool in tools:
            has = any(parts[:4] == ("agents", adapter, "tools", tool) for parts in loaded.segments.values())
            if not has or not ready(loaded, adapter, tool, now, state):
                return f"no tool {tool}"
        return None
    return lacks


def pick(engine, role: str, tools: list[str], now: float) -> str:
    """`ok` when the role has a model with the tools, `no tool` when every model is out for a missing tool or a ban, else `closed`."""
    from . import journal, providers
    state = Path(engine.state) if engine.state is not None else journal.state_root()
    chosen = engine.choose(role, engine.loaded, engine.now(), lacks=lacking(engine.loaded, tools, now, state))
    if not isinstance(chosen, providers.Wait):
        return "ok"
    reasons = [reason.partition(": ")[2] for reason in chosen.reasons]
    return "no tool" if reasons and all(reason == "banned" or reason.startswith("no tool ") for reason in reasons) else "closed"
