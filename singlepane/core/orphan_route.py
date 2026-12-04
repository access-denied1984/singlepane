"""Where a run goes that is not cleaned up by itself: the project's `orphans.on_unsafe` names a workflow target
(settings/workflow.py). It receives the reasons (a failed safety check of a deleted card, the `ask` setting, a run end
that kept failing) and nothing is deleted for it. `owner` opens an owner item of the run; `orchestrator` creates a board
task for the orchestrator's profile. A target is one more entry of `TARGETS`; a second call with the same run is the
same item or task, never another one."""
import json

from . import items, language
from .language import say


def reasons_text(reasons):
    return "; ".join(reasons)


class OwnerRoute:
    def __init__(self, project, state_dir, run, pick=None):
        self.project, self.state_dir, self.run = project, state_dir, run

    def open(self, reasons):
        subject = f"run:{self.run['id']}"
        item = f"orphan:{self.run['id']}"
        text = str(language.render(say("orphan_item", ref=self.run.get("ref") or self.run["id"],
                                       title=self.run.get("title") or "", reasons=reasons_text(reasons)),
                                   language.settings_of(self.project)["owner"]))
        items.Store(self.state_dir).collect(subject, [dict(
            id=item, subject=subject, source="orphan", ref=item, thread=None, author="singlepane", text=text,
            created_at=items.now())])


class OrchestratorRoute:
    """A board task for the orchestrator: the run, what holds it back and the worktree and branch that were kept."""

    def __init__(self, project, state_dir, run, pick=None):
        self.project, self.run, self.pick = project, run, pick

    def open(self, reasons):
        from pathlib import Path
        from . import kanban_run
        project, run = self.project, self.run
        profile = kanban_run.role_profile(project, run, "orchestrator", self.pick)
        if profile is None:
            raise kanban_run.KanbanError(f"{run['id']}: no profile can run the orchestrator for the run that was not cleaned up")
        workspace = run["worktree"] if run.get("worktree") and Path(run["worktree"]).exists() else project.repo
        body = "\n".join([
            f"Repository worktree: {workspace}. Follow AGENTS.md in that directory and the guides its code guide table lists.",
            "",
            f"The run {run['id']} ({run.get('ref') or '-'} {run.get('title') or ''}) was not cleaned up and nothing was deleted.",
            f"Branch: {run.get('branch') or '-'}. Reasons:",
            *[f"- {reason}" for reason in reasons],
            "",
            "## Who does what",
            f"- {profile}: orchestrator, follow {kanban_run.brief_file(kanban_run.graph_of(project).roles['orchestrator'])}, "
            "its section \"On the Hermes Kanban board\" included.",
            "Your name is the Assignee of your task context: do the role listed for it.",
            "",
            *kanban_run.language_lines(project),
            "## How to work",
            "- Decide whether the work is kept or removed by hand, and say so in the summary of the verdict `accept`.",
        ])
        kanban_run.kanban(
            "create", f"{run['ref']} orchestrator: the run {run['id']} was not cleaned up", "--body", body,
            "--assignee", profile, "--workspace", f"dir:{workspace}", "--completion-contract", "local-only",
            "--max-runtime", "1h", "--max-retries", str(project.workflow.limits.board.max_retries),
            "--idempotency-key", f"harness:{run['id']}:orphan:{kanban_run.run_head(run)}", "--json")


TARGETS = {"owner": OwnerRoute, "orchestrator": OrchestratorRoute}


def route(project, state_dir, run, reasons, pick=None):
    """Hands the run to the project's `orphans.on_unsafe` target; the record on the run says where it went and why."""
    from . import kanban_run
    target = project.workflow.orphans.on_unsafe
    TARGETS[target](project, state_dir, run, pick).open(reasons)
    kanban_run.write(state_dir, run, orphan={"state": "routed", "target": target, "reasons": list(reasons)})
