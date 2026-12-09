"""The result check `walk`: a role that walks Gherkin scenarios and reports each `Then` step (the registry entry in `..checks`).

The entry holds everything of the walk the engine must not know: where the scenarios come from, the `{qa}` part of the
prompt, the shape of the report, and the words `no scenario` and `invalid verdict`. Its settings are the table `walk`
(`repositories.<r>.walk` wins for one repository).
"""
import string
from pathlib import Path

from ..ports import subject_id
from . import scenarios, verdict

NAME = "walk"
NONE = "no scenario"             # the role is not started: there is nothing to walk, or the scenarios cannot be read
FINDING_FIELDS = ("scenario", "step")      # the fields of a finding that its sub-task names, in this order
INVALID = "invalid verdict"      # the report does not cover the scenarios the role was started with
TEMPLATES = {"subject_tags.task": {"number"}, "subject_tags.epic": {"number"}, "preview_url": {"pr", "branch", "head"}}
SETTINGS = {
    "subject_tags": {
        "task": ("str", False, "The tag of a task's scenarios in the feature files: {number} is the task's."),
        "epic": ("str", False, "The tag of an epic's scenarios in the feature files: {number} is the epic's."),
    },
    "live_tag": ("str", False, "The tag a scenario of a feature file has besides the subject's to be walked."),
    "feature_paths": ("list", True, "Globs of the feature files, relative to the worktree."),
    "preview_url": ("str", True, "The address of the preview: {pr}, {branch} and {head}; empty: no preview."),
}
SHAPE = """The "data" of your result file reports the walk:
{"scenarios": [{"scenario": str, "steps": [{"step": str, "result": "pass"|"fail"|"not run", "evidence": str}]}], "findings": [{"title": str, "body": str, "scenario": str, "step": str}]}
It is valid when:
- every scenario above appears once, under its name;
- every `Then` step of it has a result and non-empty evidence;
- the verdict `pass` allows no step with `fail` or `not run`;
- every `Then` step with `fail` or `not run` has a finding with that `scenario` and `step`.
"""


def value(ctx, key):
    """`repositories.<r>.walk.<key>`, else `walk.<key>`."""
    return ctx.loaded.value(f"repositories.{ctx.engine.repository}.{NAME}.{key}", ctx.loaded.value(f"{NAME}.{key}"))


def feature_files(folder, patterns):
    """`({path: text}, errors)` of the files in `folder` that match `patterns`; nothing outside the folder is read."""
    root, found, errors = Path(folder).resolve(), {}, []
    for pattern in patterns:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            errors.append(f"{pattern}: a feature path stays inside the worktree")
            continue
        try:
            matches = sorted(Path(folder).glob(pattern))
        except ValueError as error:
            errors.append(f"{pattern}: not a usable pattern: {error}")
            continue
        for file in matches:
            name = file.relative_to(folder).as_posix()
            if not file.is_file():
                continue
            if not file.resolve().is_relative_to(root):
                errors.append(f"{name}: links outside the worktree")
                continue
            try:
                found[name] = file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as error:
                errors.append(f"{name}: cannot be read: {error.__class__.__name__}")
    return found, errors


def select(ctx, role, folder):
    """The scenarios `role` walks, read from the subject's body and the worktree `folder`."""
    works_on = ctx.loaded.workflow_value(ctx.engine.repository, ctx.flow.name, "works_on")
    template = value(ctx, f"subject_tags.{works_on}")       # none for what has no scenarios of its own in the feature files
    features, errors = feature_files(folder, value(ctx, "feature_paths")) if template else ({}, [])
    tag = template.format(number=subject_id(ctx.subject)) if template else ""
    found = scenarios.select(ctx.subject.body if ctx.subject else "", features, tag, value(ctx, "live_tag"))
    found.errors[:0] = errors
    return found


def refusal(ctx, selection):
    """Why the role is not started (`[]`: it is)."""
    if selection.errors or not selection.scenarios:
        return selection.errors or [f"no scenario found: none under `## QA` and none in the feature files for {ctx.ref.text()}"]
    return []


def gherkin_text(scenario):
    steps = ("\n".join(f"{'  ' if i == 0 else '    '}{line}" for i, line in enumerate(f"{step.keyword} {step.text}".split("\n")))
             for step in scenario.steps)
    return "\n".join([f"# from {scenario.source}", f"Scenario: {scenario.name}", *steps])


def preview_address(ctx):
    """`walk.preview_url` filled in, or "no preview": it is empty, or a field it names has no value yet."""
    template = value(ctx, "preview_url")
    values = {"pr": ctx.facts.pr, "branch": ctx.branch, "head": ctx.facts.head}
    named = {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
    if not template or any(values[name] is None for name in named):
        return "no preview"
    return template.format(**values)


def prompt(ctx, selection, last_checks, tail_lines):
    """The `{qa}` part: the scenarios, the last checks entry of the head (`last_checks`), the preview and the shape of the report."""
    data = last_checks.get("data") or {}
    checks = f"Checks of this head: {last_checks.get('result') or 'none recorded'}\n"
    if data.get("command"):
        lines = str(data.get("tail") or "").splitlines()
        checks += f"Command: {data['command']}\nLast lines of its output:\n" + "\n".join(lines[-tail_lines:] if tail_lines else lines) + "\n"
    text = "\n\n".join(map(gherkin_text, selection.scenarios))
    return f"\nScenarios to walk:\n\n{text}\n\n{checks}Preview: {preview_address(ctx)}\n\n{SHAPE}"


def record(selection, mask):
    """The scenarios a role is started with, as its start journals them: its report is checked against these. `mask` hides the live
    check values in the names, sources and step texts only: the keys and keywords are what `problems` reads."""
    return {"scenarios": [{"name": mask(s.name), "source": mask(s.source),
                           "steps": [{"keyword": step.keyword, "text": mask(step.text)} for step in s.steps]}
                          for s in selection.scenarios]}


def problems(verdict_word, data, journalled):
    """What makes `data` of a role that answered `verdict_word` invalid for the scenarios of a journalled `record`; [] when valid."""
    walked = [scenarios.Scenario(s["name"], s["source"], [scenarios.Step(**step) for step in s["steps"]]) for s in journalled["scenarios"]]
    return verdict.problems(verdict_word, data, walked)
