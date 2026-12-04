"""Where a stand lease the stand cannot confirm goes: the project's `stand.on_unknown` names a workflow target
(settings/workflow.py). `owner` opens an owner item of the run with the lease evidence; it closes when the stand later
confirms the release. A role target comes with the role routes: it is one more entry of `TARGETS`."""
from . import items, language
from .language import say

KINDS = {"status": "stand_item_status", "release": "stand_item_release"}


def item_id(lease):
    return f"stand:{lease['idempotency_key']}"


class OwnerRoute:
    def __init__(self, project, state_dir, run):
        self.project, self.state_dir, self.run = project, state_dir, run
        self.subject = f"run:{run['id']}"

    def text(self, key, **fields):
        return str(language.render(say(key, **fields), language.settings_of(self.project)["owner"]))

    def open(self, lease, kind, evidence):
        text = self.text(KINDS[kind], ref=self.run.get("ref") or self.run["id"], title=self.run.get("title") or "",
                         evidence=evidence)
        items.Store(self.state_dir).collect(self.subject, [dict(
            id=item_id(lease), subject=self.subject, source="stand", ref=item_id(lease), thread=None,
            author="singlepane", text=text, created_at=items.now())])

    def close(self, lease, evidence):
        store = items.Store(self.state_dir)
        try:
            data = store.read(self.subject)
        except (KeyError, ValueError):
            return
        if any(i["id"] == item_id(lease) and i["status"] == "open" for i in data["items"]):
            store.mark(self.subject, item_id(lease), "done", self.text("stand_item_closed", evidence=evidence),
                       by="action:stand")


TARGETS = {"owner": OwnerRoute}


def route_for(project, state_dir, run):
    """The route of the project's `stand.on_unknown` for the lease of `run`."""
    return TARGETS[project.workflow.stand.on_unknown](project, state_dir, run)
