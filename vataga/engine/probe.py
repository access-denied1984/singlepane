"""`vataga engine role-probe`: run one role once through the agent port and print what it decided."""
import json
import time

from . import agents, languages, settings, skills
from .agent import FINISHED

PROMPT = """{brief}
{languages}

You are run by a probe, not by a task: there is no card and no diff. Check that you can work as this role and
answer. Then write the file .vataga/result.json in your working folder (create the folder) with exactly
{{"verdict": "<one of: {verdicts}>", "data": {{"note": "<one short sentence>"}}}} and write nothing else there."""


def brief_text(role, loaded):
    path = settings.instruction_path(loaded.value(f"roles.{role}.instruction"), loaded.repo, shipped=loaded.shipped)
    return path.read_text() if path.is_file() else f"You are the {role} role."


def report_skills(role, model, loaded):
    """The practices the role gets and whether the agent that runs `model` has them installed: `(report line, prompt lines)`."""
    port, names = skills.connect(loaded), loaded.value(f"roles.{role}.skills", [])
    agent = agents.adapter_name(loaded, model.partition(":")[0])
    missing = port.ready(agent, names)
    shown = ", ".join(f"{name} {'MISSING' if name in missing else 'installed'}" for name in names) or "none"
    return f"skills {role} ({loaded.value('skills.adapter', 'superpowers')}, {agent}): {shown}", port.prompt(names)


def run(role, model, folder, loaded, effort=None, state=None, timeout=900, out=print):
    adapter = agents.connect(loaded, state=state)
    line, practices = report_skills(role, model, loaded)
    out(line)
    verdicts = ", ".join(loaded.value(f"roles.{role}.verdicts", ["done"]))
    handle = adapter.start(role, model, folder, PROMPT.format(brief=brief_text(role, loaded) + "\n" + practices,
                                                            languages=languages.prompt_line(loaded, None), verdicts=verdicts),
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
