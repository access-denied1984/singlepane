"""`singlepane engine role-probe`: run one role once through the agent port and print what it decided."""
import json
import time

from .adapters.hermes_agent import HermesAgent
from .agent import FINISHED
from . import settings

PROMPT = """{brief}

You are run by a probe, not by a task: there is no card and no diff. Check that you can work as this role and
answer. Then write the file .singlepane/result.json in your working folder (create the folder) with exactly
{{"verdict": "<one of: {verdicts}>", "data": {{"note": "<one short sentence>"}}}} and write nothing else there."""


def brief_text(role, loaded):
    path = settings.instruction_path(loaded.value(f"roles.{role}.instruction"), loaded.repo)
    return path.read_text() if path.is_file() else f"You are the {role} role."


def run(role, model, folder, loaded, effort=None, command=None, state=None, timeout=900, out=print):
    adapter = HermesAgent(profile_of=lambda name: loaded.value(f"providers.{name}.profile") or name, command=command, state=state)
    verdicts = ", ".join(loaded.value(f"roles.{role}.verdicts", ["done"]))
    handle = adapter.start(role, model, folder, PROMPT.format(brief=brief_text(role, loaded), verdicts=verdicts),
                           effort or loaded.value(f"roles.{role}.effort", "medium"))
    out(f"agent {handle} started")
    deadline = time.monotonic() + timeout
    while adapter.poll(handle) != FINISHED:
        if time.monotonic() > deadline:
            out(f"agent {handle} still running after {timeout}s; read it later with its handle")
            return 1
        time.sleep(1)
    result = adapter.result(handle)
    out(json.dumps(result, indent=2))
    return 0 if result["verdict"] != "failed" else 1
