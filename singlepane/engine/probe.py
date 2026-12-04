"""`singlepane engine role-probe`: run one role once through the agent port and print what it decided."""
import json
import time

from .adapters.hermes_agent import HermesAgent
from .agent import FINISHED
from ..settings import roles

PROMPT = """{brief}

You are run by a probe, not by a task: there is no card and no diff. Check that you can work as this role and
answer. Then write the file .singlepane/result.json in your working folder (create the folder) with exactly
{{"verdict": "<one of: {verdicts}>", "data": {{"note": "<one short sentence>"}}}} and write nothing else there."""


def brief_text(role):
    path = roles.BRIEFS / f"{role}.md"
    return path.read_text() if path.is_file() else f"You are the {role} role."


def role_effort(role):
    """The effort the shipped role settings give the role, else medium."""
    for graph in roles.shipped().values():
        if role in graph.roles and graph.roles[role].effort:
            return graph.roles[role].effort
    return "medium"


def run(role, model, folder, profile_of, effort=None, command=None, state=None, timeout=900, out=print):
    adapter = HermesAgent(profile_of=profile_of, command=command, state=state)
    verdicts = {"reviewer": "go, no_go"}.get(role, "done")
    handle = adapter.start(role, model, folder, PROMPT.format(brief=brief_text(role), verdicts=verdicts),
                           effort or role_effort(role))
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
