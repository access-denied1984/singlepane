"""The Forgejo tracker client, and the factory that registers it under `forgejo`."""
import re
import subprocess
import urllib.parse
from pathlib import Path

from ...ports.tracker import SplitRefused, TrackerError, register
from . import workflow_data
from .forgejo_transport import ConfigurationError, Transport, read_token


class Forgejo(Transport):
    vets_rendered_text = False

    def __init__(self, api, token, cafile=None):
        super().__init__(api, token, ca_file=cafile)
        self.api = self.base

    @staticmethod
    def api_from_remote(remote):
        try:
            url = urllib.parse.urlsplit(remote)
            owner, repo = url.path.strip("/").removesuffix(".git").split("/")[-2:]
        except ValueError:
            raise TrackerError("Forgejo: cannot derive the tracker API from origin; set api") from None
        return f"{url.scheme}://{url.netloc}/api/v1/repos/{owner}/{repo}"

    @classmethod
    def from_remote(cls, remote, token, cafile=None):
        """The default API for a project without an explicit tracker endpoint."""
        return cls(cls.api_from_remote(remote), token, cafile)

    def configuration_failure(self, text):
        return TrackerError(self.redact(text))

    def failure(self, text, status=None):
        return TrackerError(self.redact(text), status)

    def call(self, method, path, body=None):
        return self.request(method, path, body)

    def issue(self, number):
        data = self.call("GET", f"/issues/{number}")
        return {k: data.get(k) for k in ("number", "title", "body", "state", "updated_at")}

    def container(self, number):
        raise TrackerError("Forgejo has no group of issues that holds cards; start a single issue")

    members = container

    def reachable(self):
        """Reads the repository record (GET /repos/<owner>/<repo>): the API answers and the token is accepted."""
        self.call("GET", "")

    def labelled(self, names):
        return set()        # the queue takes Forgejo cards by their own labels already

    def notifications(self):
        return []           # not read from Forgejo: its comments come with the repository's PRs

    def comment(self, number, text):
        return self.call("POST", f"/issues/{number}/comments", {"body": text})

    def find_action(self, kind, key, card=None):
        marker = f"<!-- harness:{key} -->"
        if kind == "tracker_task":
            records = self.pages("/issues", {"state": "all", "type": "issues"})
            for record in records:
                if not record.get("pull_request") and marker in (record.get("body") or ""):
                    return {"result": str(record["number"])}
        elif kind == "tracker_comment":
            records = self.pages("/issues/comments")
            for record in records:
                if marker in (record.get("body") or ""):
                    return {"result": record["html_url"]}
        else:
            raise TrackerError(f"unknown action {kind!r}")
        return None

    def close(self, number):
        self.call("PATCH", f"/issues/{number}", {"state": "closed"})

    def create(self, title, body):
        return self.call("POST", "/issues", {"title": title, "body": body})["number"]

    def edit(self, number, body):
        self.call("PATCH", f"/issues/{number}", {"body": body})

    def rename(self, number, title):
        self.call("PATCH", f"/issues/{number}", {"title": title})


class WorkflowForgejo(Forgejo):
    """Forgejo of a project whose card process is data (a structured `[statuses]` table).

    The process is run by `workflow()`; the ordinary write calls that would go around it (`close`, `create`, `edit`,
    `rename`) are refused, a comment cannot forge the journal markers, and `set_status(number, status)` (the move of
    a run's card) goes through the workflow's guards."""

    vets_rendered_text = True       # its workflow hands every text it renders to `vet` before its first request
    vet = None                      # set by the guard of a public tracker: `vet(fields)` raises to stop the write

    def __init__(self, api, token, cafile, statuses, repo_path=None):
        super().__init__(api, token, cafile)
        try:
            self.statuses = workflow_data.parse_statuses(statuses)
        except workflow_data.StatusesError as error:
            raise TrackerError(str(error)) from None
        self.repo_path = repo_path

    def workflow(self, modules=None, cache=None, batch_probe=None):
        from .forgejo_issues import Issues
        from .forgejo_workflow import Workflow
        found = re.fullmatch(r"(?P<server>.+)/api/v1/repos/(?P<repo>[^/]+/[^/]+)", self.base)
        if found is None:
            raise TrackerError(f"Forgejo: {self.base} is not <server>/api/v1/repos/<owner>/<repo>")
        template = Path(self.repo_path) / self.statuses.form.template if self.repo_path else None
        return Workflow(Issues(self, found.group("server"), found.group("repo"), cache=cache), self.statuses,
                        modules=modules, template=template, batch_probe=batch_probe,
                        vet=self.vet)

    def around(self, what):
        raise TrackerError(f"{what} would go around the card process of this project; use workflow() "
                           "(set_status, claim, release, set_body, create, rename)")

    def close(self, number):
        self.around(f"close #{number}")

    def create(self, title, body):
        self.around(f"create {title!r}")

    def edit(self, number, body):
        self.around(f"edit #{number}")

    def rename(self, number, title):
        self.around(f"rename #{number}")

    def comment(self, number, text):
        form = self.statuses.form
        if text.lstrip().startswith((form.claim_prefix.strip(), form.release_prefix.strip(), form.owner_word_prefix.strip())):
            self.around(f"a comment that starts like a journal marker on #{number}")
        return super().comment(number, text)

    def set_status(self, number, status):
        self.workflow().set_status(int(number), status)

    OWNER_WORD = "{ref}: too big for one PR, split by the architect role (the harness rule for a card the worker cannot finish)"

    def split_card(self, number, title, body, cards, key):
        """The split of card `number` through the card process: its body (and title), then each new card made as a
        card of the same epic, in the takeable status, blocked by `number` and the cards it names. A card already
        made for `key` is found by its marker in the issues and reused; the relations of a found card are made again
        (a made edge is a no-op), so a pass that died halfway is finished, not repeated."""
        from .forgejo_issues import Refused
        flow = self.workflow()
        try:
            task = flow.task(int(number))
            flow.modules = {module: "" for module in task.modules}        # the new cards are of the same modules
            flow.set_body(task.number, body)
            if title:
                flow.rename(task.number, title)
            made = []
            ids = self.next_ids(flow, task)
            for index, card in enumerate(cards, 1):
                found = self.find_action("tracker_task", f"{key}:{index}")
                if found is not None:
                    made.append(int(found["result"]))
                else:
                    text = f"{card['body'].rstrip()}\n\n<!-- harness:{key}:{index} -->"
                    blockers = [task.number, *(made[position - 1] for position in card["blocked_by"])]
                    made.append(flow.create(
                        next(ids), card["title"], flow.takeable_status, text, task.modules,
                        parent=f"#{task.parent}" if task.parent is not None else None,
                        blocked_by=[f"#{blocker}" for blocker in blockers],
                        owner_word=self.OWNER_WORD.format(ref=task.reference)).number)
                self.relate(flow, task, made[-1], [task.number, *(made[p - 1] for p in card["blocked_by"])])
            return made
        except Refused as refusal:
            raise SplitRefused(str(refusal)) from None

    def next_ids(self, flow, task):
        """The IDs after the highest one of the narrowed card's series (`ACME-12` gives `ACME-13`, `ACME-14`...)."""
        series = re.fullmatch(r"(?P<head>.*?)(?P<number>[0-9]+)", task.task_id or "")
        if series is None:
            raise SplitRefused(f"#{task.number}: its ID {task.task_id!r} does not end with a number, so the IDs of new "
                               "cards cannot be derived")
        head, width = series.group("head"), len(series.group("number"))
        used = [int(found.group("number")) for other in flow.tasks()
                if (found := re.fullmatch(rf"{re.escape(head)}(?P<number>[0-9]+)", other.task_id or ""))]
        return (f"{head}{value:0{width}d}" for value in range(max(used) + 1, max(used) + 1000))

    def relate(self, flow, task, number, blockers):
        """The parent and blocker edges of a new card, each made only when it is missing."""
        relations = flow.relations
        if task.parent is not None and number not in relations.dependencies_of(task.parent):
            relations.edge(task.parent, number, True)
        for blocker in blockers:
            relations.add_blocker(number, blocker)

    def planning_port(self, project):
        from ...core.checkpoint import reader
        from .forgejo_plan import ForgejoPort
        return ForgejoPort(self.workflow(batch_probe=self.batch_probe(project)), watch=project.skip_labels,
                           checkpoint_passed=reader(project))

    def handoff_port(self, project):
        from ...core.checkpoint import reader
        from .forgejo_local import ForgejoBatch
        return ForgejoBatch(self.workflow(batch_probe=self.batch_probe(project)), checkpoint_passed=reader(project))

    def batch_probe(self, project):
        """`probe(flow, task, tasks)`: whether the card's work is in the batch branch of its epic, asked of the project's
        repository; a project with no local repository has no card in a batch."""
        from ...core import batch_delivery

        def probe(flow, task, tasks=None):
            epic = flow.epic_of(task, tasks)
            if epic is None or task.task_id is None or not project.repo:
                return False
            return batch_delivery.in_batch(project.repo, flow.batch_branch(epic), project.target,
                                           f"{task.task_id} #{task.number}")
        return probe


@register("forgejo")
def _forgejo(project):
    if not project.token_file:
        raise TrackerError(f"project {project.name}: token_file is required")
    try:
        token = read_token(Path(project.token_file))
    except ConfigurationError as error:
        raise TrackerError(error.message) from None
    if workflow_data.is_structured(project.statuses):
        def make(api):
            return WorkflowForgejo(api, token, project.ca_file, project.statuses, project.repo)
    else:
        def make(api):
            return Forgejo(api, token, project.ca_file)
    if project.api:
        return make(project.api)
    try:
        remote = subprocess.run(["git", "-C", project.repo, "remote", "get-url", "origin"], check=True,
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise TrackerError(f"project {project.name}: cannot read origin; set the Forgejo api") from None
    return make(Forgejo.api_from_remote(remote))
