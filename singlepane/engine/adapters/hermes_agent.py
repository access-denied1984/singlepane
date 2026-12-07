"""The `Agent` port on Hermes: one `hermes chat` process per role, apart from the engine (singlepane/engine/processes.py)."""
import tomllib
from pathlib import Path

from .. import processes

DEFAULTS = Path(__file__).resolve().parents[1] / "defaults.toml"


def default_command():
    with DEFAULTS.open("rb") as handle:
        return tomllib.load(handle)["agents"]["hermes"]["command"]


def session_of(lines):
    """The session id of the stream: the last event that names one (the `init` event may carry it empty)."""
    session = None
    for event in processes.json_events(lines):
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session = event["session_id"]
    return session


def usage_of(lines):
    """Hermes reports no token usage."""
    return None


class HermesAgent(processes.ProcessAgent):
    def __init__(self, profile_of=lambda provider: provider, command=None, state=None, **options):
        """`profile_of(provider)` is the Hermes profile of a provider; `command` is the command line as settings data
        (default: `engine/defaults.toml`)."""
        super().__init__(command or default_command(), session_of, usage_of, state=state,
                         context=lambda provider: {"profile": profile_of(provider)}, **options)


def connect(loaded, state=None):
    profiles = loaded.table("agents.hermes.profiles")
    return HermesAgent(profile_of=lambda provider: profiles.get(provider, provider),
                       command=loaded.value("agents.hermes.command"), state=state,
                       writes_code=lambda role: bool(loaded.value(f"roles.{role}.writes_code", False)),
                       launch_wait=loaded.value("daemon.launch_wait", processes.LAUNCH_WAIT),
                       launch_grace=loaded.value("daemon.launch_grace", processes.LAUNCH_GRACE))
