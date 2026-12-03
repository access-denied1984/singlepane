"""The Forgejo tracker client, and the factory that registers it under `forgejo`."""
import re
import subprocess
import urllib.parse
from pathlib import Path

from ...ports import tracker
from ...ports.tracker import Found, NotFound, TrackerError, Unknown, card_record, register
from . import workflow_data
from .forgejo_transport import ConfigurationError, Transport, read_token


NOT_PLANNED_COMMENT = "Closed as not planned."
ROLE_OWNER_WORD = "created by a role through a card edit"     # the owner-word line of a card a role created


class Forgejo(Transport):
    vets_rendered_text = False

    def __init__(self, api, token, cafile=None, order_fallback="number"):
        super().__init__(api, token, ca_file=cafile)
        self.api = self.base
        self.order_fallback = order_fallback     # how a card is ordered when the tracker gives no rank (queue.order_fallback)

    @staticmethod
    def api_from_remote(remote):
        try:
            url = urllib.parse.urlsplit(remote)
            owner, repo = url.path.strip("/").removesuffix(".git").split("/")[-2:]
        except ValueError:
            raise TrackerError("Forgejo: cannot derive the tracker API from origin; set api") from None
        return f"{url.scheme}://{url.netloc}/api/v1/repos/{owner}/{repo}"

    @classmethod
    def from_remote(cls, remote, token, cafile=None, order_fallback="number"):
        """The default API for a project without an explicit tracker endpoint."""
        return cls(cls.api_from_remote(remote), token, cafile, order_fallback)

    def configuration_failure(self, text):
        return TrackerError(self.redact(text))

    def failure(self, text, status=None):
        return TrackerError(self.redact(text), status)

    def call(self, method, path, body=None):
        return self.request(method, path, body)

    def issue(self, number):
        data = self.call("GET", f"/issues/{number}")
        return {k: data.get(k) for k in ("number", "title", "body", "state", "updated_at")}

    def status_of(self, issue):
        """The card process status of a raw issue; a flat project has none."""
        return None

    def read_card(self, number):
        """The card as `Found(record)`; `NotFound` for a 404 (or a pull request's number) only after the repository
        itself read; every other failure is `Unknown`."""
        try:
            issue = self.call("GET", f"/issues/{number}")
        except TrackerError as error:
            return self.absent(number) if error.status == 404 else Unknown(str(error))
        if not isinstance(issue, dict) or issue.get("pull_request"):
            return self.absent(number)
        try:        # only the card's own 404 is an absence: a failing dependency read says nothing about the card
            deps = [int(item["number"]) for item in self.pages(f"/issues/{number}/dependencies")]
        except (TrackerError, KeyError, TypeError, ValueError) as error:
            return Unknown(f"the dependencies of #{number} did not read: {error}")
        return Found(card_record(number, issue.get("state") or "", issue.get("title"), issue.get("body"),
                                 status=self.status_of(issue), updated=issue.get("updated_at"), depends_on=deps,
                                 created=issue.get("created_at"), order_fallback=self.order_fallback,
                                 labels=[label.get("name", "") for label in issue.get("labels") or []]))

    def absent(self, number):
        try:
            self.reachable()
        except TrackerError as error:
            return Unknown(f"#{number} is not there, but the repository does not read: {error}")
        return NotFound()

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

    def close(self, number, reason="completed"):
        """Closes the issue. Forgejo records no reason: `not_planned` is said in a comment after the close."""
        tracker.close_reason(reason)
        self.call("PATCH", f"/issues/{number}", {"state": "closed"})
        if reason == "not_planned":
            self.comment(number, NOT_PLANNED_COMMENT)

    def repository_labels(self, names):
        """The ids of existing repository labels, or a refusal before any write."""
        if not names:
            return []
        known = {label["name"]: label["id"] for label in self.pages("/labels")}
        missing = [name for name in names if name not in known]
        if missing:
            raise self.failure(f"Forgejo: the label {', '.join(missing)} does not exist; it is not created from here")
        return [known[name] for name in dict.fromkeys(names)]

    def issue_record(self, number):
        """The issue as the server has it now; a pull request or a missing number is a refusal."""
        issue = self.call("GET", f"/issues/{number}")
        if not isinstance(issue, dict) or issue.get("pull_request"):
            raise self.failure(f"Forgejo: #{number} is not an issue")
        return issue

    def create(self, title, body, epic=None, labels=(), assignee=None, status=None, blocked_by=()):
        """A new issue with its labels, assignee and blocker edges. A flat project keeps no card status and takes its
        cards by their own labels, so a card is takeable with none and a `status` is refused before any write."""
        if epic is not None:
            raise self.failure("Forgejo: there is no group of issues that holds cards; create the issue alone")
        if status is not None:
            raise self.failure(f"Forgejo: this project has no card statuses; {status!r} is not written")
        label_ids = self.repository_labels(labels)
        blockers = list(dict.fromkeys(blocked_by))
        for blocker in blockers:
            self.issue_record(blocker)
        payload = {"title": title, "body": body, "labels": label_ids}
        if assignee:
            payload["assignees"] = [assignee]
        number = self.call("POST", "/issues", payload)["number"]
        try:
            for blocker in blockers:
                self.block(blocker, number)
        except TrackerError as error:
            raise self.failure(f"Forgejo: #{number} was created but its blockers were not finished ({error})",
                               error.status) from None
        return number

    def edit(self, number, body=None, title=None):
        fields = {name: value for name, value in (("body", body), ("title", title)) if value is not None}
        if not fields:
            raise self.failure("Forgejo: an edit names a body or a title")
        self.call("PATCH", f"/issues/{number}", fields)

    def rename(self, number, title):
        self.call("PATCH", f"/issues/{number}", {"title": title})

    def assign(self, number, assignee):
        """Adds `assignee` (a login) to the issue's assignees, read back."""
        logins = [user["login"] for user in self.issue_record(number).get("assignees") or []]
        if assignee in logins:
            return
        self.call("PATCH", f"/issues/{number}", {"assignees": logins + [assignee]})
        if assignee not in [user["login"] for user in self.issue_record(number).get("assignees") or []]:
            raise self.failure(f"Forgejo: #{number} was not assigned to {assignee}; the read-back differs")

    def block(self, blocker, blocked):
        """`blocker` blocks `blocked` (Forgejo: the issue depends on it); repeating the call writes nothing."""
        if blocker == blocked:
            raise self.failure(f"Forgejo: #{blocked} cannot block itself")
        self.issue_record(blocker)
        self.issue_record(blocked)
        if blocker in self.dependencies(blocked):
            return
        owner, _, repo = re.fullmatch(r".*/repos/([^/]+/[^/]+)", self.base).group(1).partition("/")
        self.call("POST", f"/issues/{blocked}/dependencies", {"owner": owner, "repo": repo, "index": blocker})
        if blocker not in self.dependencies(blocked):
            raise self.failure(f"Forgejo: the dependency of #{blocked} on #{blocker} was accepted but is not there")

    def dependencies(self, number):
        return [int(item["number"]) for item in self.pages(f"/issues/{number}/dependencies")]


class WorkflowForgejo(Forgejo):
    """Forgejo of a project whose card process is data (a structured `[statuses]` table).

    The process is run by `workflow()`; the ordinary write calls that would go around it (`close`, `create`, `edit`,
    `rename`) are refused, a comment cannot forge the journal markers, and `set_status(number, status)` (the move of
    a run's card) goes through the workflow's guards."""

    vets_rendered_text = True       # its workflow hands every text it renders to `vet` before its first request
    vet = None                      # set by the guard of a public tracker: `vet(fields)` raises to stop the write

    def __init__(self, api, token, cafile, statuses, repo_path=None, order_fallback="number"):
        super().__init__(api, token, cafile, order_fallback)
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

    def status_of(self, issue):
        statuses = self.workflow().task_of(issue).statuses
        return ", ".join(statuses) or None

    def around(self, what):
        raise TrackerError(f"{what} would go around the card process of this project; use workflow() "
                           "(set_status, claim, release, set_body, create, rename)")

    def card_flow(self):
        """The workflow with the modules the repository's module labels name (the writes of a card check them)."""
        flow = self.workflow()
        scope = flow.form.module_scope
        flow.modules.update({name.removeprefix(scope): label.get("description") or ""
                             for name, label in flow.issues.labels().items() if name.startswith(scope)})
        return flow

    def refused(self, text):
        return TrackerError(self.redact(text))

    def titled(self, flow, title, task_id=None):
        """`(id, name)` of a card title; a title with no ID, or another ID than `task_id`, is refused."""
        found = flow.title_re.fullmatch(title)
        if found is None:
            raise self.refused(f"a card title is «{flow.form.id_pattern}{flow.form.title_separator}name», not {title!r}")
        if task_id is not None and found.group("id") != task_id:
            raise self.refused(f"the title keeps the card ID {task_id}, not {found.group('id')}")
        try:
            name = flow.check_name(found.group("name"))
        except TrackerError as error:       # the workflow's own refusal of a name it would not write
            raise self.refused(str(error)) from None
        return found.group("id"), name

    def create(self, title, body, epic=None, labels=(), assignee=None, status=None, blocked_by=()):
        """A card made through the workflow: the title carries the ID, `labels` are module labels (the module name
        or its full label) and other existing repository labels, `status` is the card status (the takeable one when
        none is named), the body gets the no-executor line, the owner-word line says a role made it. The workflow
        checks everything before its first write; an assignee is added after the card exists, and a failure
        there names the card."""
        flow = self.card_flow()
        task_id, name = self.titled(flow, title)
        scope = flow.form.module_scope
        modules = [label.removeprefix(scope) for label in labels if label.startswith(scope) or label in flow.modules]
        others = [label for label in labels if not (label.startswith(scope) or label in flow.modules)]
        text = flow.with_executor(body, None)
        made = flow.create(task_id, name, status or flow.takeable_status, text, modules, parent=epic,
                           blocked_by=[f"#{n}" for n in blocked_by], owner_word=ROLE_OWNER_WORD, extra_labels=others)
        if assignee:
            try:
                self.assign(made.number, assignee)
            except TrackerError as error:
                raise self.refused(f"#{made.number} was created but not assigned to {assignee} ({error})") from None
        return made.number

    def edit(self, number, body=None, title=None):
        """The body, the title or both; both are checked before the first write, and a title refused after the body
        was written says so."""
        if body is None and title is None:
            raise self.refused("an edit names a body or a title")
        flow = self.workflow()
        card = flow.task(int(number))
        name = self.titled(flow, title, card.task_id)[1] if title is not None else None
        if body is not None:
            flow.set_body(card.number, body)
        if name is not None:
            try:
                flow.rename(card.number, name)
            except TrackerError as error:
                what = "the body of #{} was written but the title was not ({})" if body is not None else "{}{}"
                raise self.refused(what.format(card.number, error)) from None

    def rename(self, number, title):
        self.edit(number, title=title)

    def close(self, number, reason="completed"):
        """The card moves to the closing status of its reason: `completed` is the merged status, `not_planned` the
        one other closing status (none or several: refused before any write)."""
        tracker.close_reason(reason)
        flow = self.workflow()
        if reason == "completed":
            status = flow.done_status
        else:
            others = sorted(self.statuses.closing - {flow.done_status})
            if len(others) != 1:
                raise self.refused(f"not_planned needs exactly one closing status besides {flow.done_status}; "
                                   f"this project has {len(others)}")
            status = others[0]
        flow.set_status(int(number), status)

    def block(self, blocker, blocked):
        self.workflow().block(int(blocked), int(blocker))

    def comment(self, number, text):
        form = self.statuses.form
        if text.lstrip().startswith((form.claim_prefix.strip(), form.release_prefix.strip(), form.owner_word_prefix.strip())):
            self.around(f"a comment that starts like a journal marker on #{number}")
        return super().comment(number, text)

    def set_status(self, number, status):
        self.workflow().set_status(int(number), status)

    def status(self, number):
        """The one status the card shows (a fresh read), None when it shows none or several."""
        shown = self.workflow().task(int(number)).statuses
        return shown[0] if len(shown) == 1 else None

    def planning_port(self, project):
        from ...core.checkpoint import reader
        from .forgejo_plan import ForgejoPort
        return ForgejoPort(self.workflow(batch_probe=self.batch_probe(project)), watch=project.skip_labels,
                           checkpoint_passed=reader(project),
                           order_fallback=project.workflow.limits.queue.order_fallback)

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
    order_fallback = project.workflow.limits.queue.order_fallback
    if workflow_data.is_structured(project.statuses):
        def make(api):
            return WorkflowForgejo(api, token, project.ca_file, project.statuses, project.repo, order_fallback)
    else:
        def make(api):
            return Forgejo(api, token, project.ca_file, order_fallback)
    if project.api:
        return make(project.api)
    try:
        remote = subprocess.run(["git", "-C", project.repo, "remote", "get-url", "origin"], check=True,
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise TrackerError(f"project {project.name}: cannot read origin; set the Forgejo api") from None
    return make(Forgejo.api_from_remote(remote))
