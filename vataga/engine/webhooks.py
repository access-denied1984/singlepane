"""Webhooks: the signature of a delivery, which references an event concerns, and the repository's own hook.

A delivery reaches the daemon at `POST /api/hooks/<provider>` of the public listener (api.py), is answered 204 at once and handled
by the daemon's next pass (`Daemon.receive`, `Daemon.read_hooks`). `PROVIDERS` is the registry of the code hosts that deliver
(`github`, `forgejo`): the headers of a delivery, how its signature is checked, `events` (the registry `event name -> function(payload)
-> Concerns`: what the event is about, as numbers, branches, head commits and target branches, which the daemon matches against the
references it knows), and how the repository's hook is made. An event of no entry concerns the whole repository: one poll of it.
`engine webhook on|off|status <repository>` (`cli.py`) creates, removes or shows the hook of a repository, by the provider of its
`code_host`; the daemon never does. The module-level `valid`, `EVENTS`, `HOOK_EVENTS`, `QUIET` and the default `provider="github"` of
the functions are GitHub's.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..common import legacy
from .adapters import forgejo, github

SIGNATURE = "x-hub-signature-256"
PREFIX = "sha256="
HEADS = "refs/heads/"
DELIVERIES_KEPT = 2000          # delivery ids remembered, so a redelivery wakes nothing twice


def valid(secret, body, header):
    """Whether `header` (`X-Hub-Signature-256`) is the HMAC-SHA256 of `body` under `secret`."""
    if not secret or not isinstance(header, str) or not header.startswith(PREFIX):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header[len(PREFIX):].encode())


def secret(loaded):
    """The secret deliveries are signed with; its file (`webhooks.secret_file`) is created (mode 0600) the first time."""
    file = legacy.file(Path(loaded.value("webhooks.secret_file")).expanduser(), create=True)
    file.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return file.read_text().strip()
    with os.fdopen(descriptor, "w") as handle:
        handle.write(secrets.token_urlsafe(32) + "\n")
    return file.read_text().strip()


# ---- what an event concerns

@dataclass(frozen=True)
class Concerns:
    tasks: tuple = ()           # task (issue) numbers: the references working on them
    prs: tuple = ()             # PR numbers: the references of that PR, and the tasks whose PR it is
    branches: tuple = ()        # branches: the references whose PR is on one
    heads: tuple = ()           # commits: the references whose head is one
    targets: tuple = ()         # branches: the references that deliver into one
    epics: tuple = ()           # epic numbers: their members are read again
    dependencies: tuple = ()    # issue numbers: their blockers are read again
    discover: bool = False      # a reference may be new (a task queued, a PR opened, a mention): the sources are asked, not only the known read
    poll: bool = False          # the whole repository is polled once


def _number(found):
    return found.get("number") if isinstance(found, dict) and isinstance(found.get("number"), int) else None


def _numbers(*found):
    return tuple(number for item in found if (number := _number(item)) is not None)


def issue(payload):
    return Concerns(tasks=_numbers(payload.get("issue")), discover=True)


def sub_issue(payload):
    return Concerns(tasks=_numbers(payload.get("sub_issue"), payload.get("issue")), epics=_numbers(payload.get("parent_issue")), discover=True)


def issue_dependencies(payload):
    """A blocked-by edge was added or removed: the blocked issue's blockers are read again (the blocking one's row does not change)."""
    return Concerns(dependencies=_numbers(payload.get("blocked_issue")), discover=True)


def comment(payload):
    """A comment of an issue (a PR is one: its comment concerns the PR as well); Forgejo sends `pull_request: null` for a plain issue; a new mention may be in it."""
    found = payload.get("issue") or {}
    number = _number(found)
    return Concerns(tasks=_numbers(found), prs=(number,) if number is not None and found.get("pull_request") else (), discover=True)


def pull(payload):
    found = payload.get("pull_request") or {}
    number = _number(found) or (payload["number"] if isinstance(payload.get("number"), int) else None)
    branch = (found.get("head") or {}).get("ref")
    return Concerns(prs=(number,) if number is not None else (), branches=(branch,) if branch else (),
                    discover=payload.get("action") not in ("synchronize", "synchronized"))


def head_of(key):
    def concerns(payload):
        sha = (payload.get(key) or {}).get("head_sha")
        return Concerns(heads=(sha,) if sha else ())
    return concerns


def commit_status(payload):
    return Concerns(heads=(payload["sha"],) if payload.get("sha") else ())


def push(payload):
    ref = payload.get("ref") or ""
    return Concerns(targets=(ref[len(HEADS):],) if ref.startswith(HEADS) else ())


EVENTS = {
    "issues": issue, "sub_issues": sub_issue, "issue_dependencies": issue_dependencies, "issue_comment": comment,
    "pull_request": pull, "pull_request_review": pull, "pull_request_review_comment": pull, "pull_request_review_thread": pull,
    "check_run": head_of("check_run"), "check_suite": head_of("check_suite"), "status": commit_status,
    "push": push,
}
FORGEJO_EVENTS = {
    "issues": issue, "issue_comment": comment, "pull_request_comment": comment,
    "pull_request": pull, "pull_request_sync": pull, "pull_request_review_approved": pull, "pull_request_review_rejected": pull,
    "pull_request_review_comment": pull,
    "push": push,
}
HOOK_EVENTS = tuple(EVENTS)         # what the repository's hook is asked to send
NODE_EVENTS = ("issues", "sub_issues", "issue_dependencies")      # events that name tree nodes: the node is read, the sources are not (unless a task has no node)
QUIET = ("ping",)                   # sent by GitHub to test a hook: nothing to read


def forgejo_valid(secret, body, header):
    """Whether `header` (`X-Forgejo-Signature`) is the bare hex HMAC-SHA256 of `body` under `secret`."""
    if not secret or not isinstance(header, str) or not header:
        return False
    return hmac.compare_digest(hmac.new(secret.encode(), body, hashlib.sha256).hexdigest().encode(), header.encode())


def github_hook_body(url, key, events):
    return {"name": "web", **body_of(url, key, events)}


def forgejo_hook_body(url, key, events):
    return {"type": "forgejo", "active": True, "events": list(events), "branch_filter": "*",
            "config": {"url": url, "content_type": "json", **({"secret": key} if key else {})}}


def github_current(row, url):
    config = row.get("config") or {}
    return bool(row.get("active")) and set(row.get("events") or []) == set(HOOK_EVENTS) and config.get("content_type") == "json" \
        and config.get("insecure_ssl", "0") in ("0", 0) and config.get("url") == url


def forgejo_current(row, url):
    """Forgejo widens the events asked for (`issues` brings `issue_assign`, ...) and always adds `push`: the hook has what was asked when it has at least that."""
    config = row.get("config") or {}
    return bool(row.get("active")) and set(FORGEJO_EVENTS) <= set(row.get("events") or []) and config.get("content_type") == "json" \
        and config.get("url") == url


@dataclass(frozen=True)
class Provider:
    """A code host that delivers webhooks: the (lowercase) headers of a delivery, `valid(secret, body, signature header)`, `events` (event name ->
    function(payload) -> Concerns), the hook's create body and list path, and what finds the repository's slug and its transport."""
    signature_header: str
    event_header: str
    delivery_header: str
    valid: Callable
    events: dict
    hook_body: Callable             # (url, secret, events) -> the body that creates the hook
    hooks_path: Callable            # (slug) -> the path of the repository's hooks
    current: Callable               # (row, url) -> whether the hook is as `on` makes it
    slug_of: Callable               # (loaded, repository) -> `owner/name` on that host
    transport_of: Callable          # (loaded, repository) -> the transport to that host
    quiet: tuple = ()               # events the host sends to test a hook: nothing to read


PROVIDERS = {
    "github": Provider("x-hub-signature-256", "x-github-event", "x-github-delivery", valid, EVENTS,
                       github_hook_body, lambda slug: f"/repos/{slug}/hooks", github_current, github.slug_of, github.transport_of, QUIET),
    "forgejo": Provider("x-forgejo-signature", "x-forgejo-event-type", "x-forgejo-delivery", forgejo_valid, FORGEJO_EVENTS,
                        forgejo_hook_body, lambda slug: f"/repos/{slug}/hooks", forgejo_current, forgejo.slug_of, forgejo.transport_of),
}


def concerns(event, payload, provider="github"):
    """What `event` with `payload` is about; an event the registry does not know concerns the whole repository (one poll)."""
    found = PROVIDERS[provider]
    if event in found.quiet:
        return Concerns()
    if event not in found.events:
        return Concerns(poll=True)
    return found.events[event](payload)


def repository_of(payload):
    found = payload.get("repository")
    name = found.get("full_name") if isinstance(found, dict) else None
    return name if isinstance(name, str) else None


def matches(found, works_on, known):
    """Whether the reference `known` (the daemon's `Known`) is one `found` concerns; `works_on` is its workflow's."""
    ref, facts, pr = known.ref, known.facts, known.pr
    if works_on in ("task", "epic") and ref.id.isdigit() and int(ref.id) in found.tasks:
        return True
    if works_on == "epic" and ref.id.isdigit() and int(ref.id) in found.epics:
        return True
    if works_on == "task" and ref.id.isdigit() and int(ref.id) in found.dependencies:
        return True
    number = int(ref.id) if works_on == "pr" and ref.id.isdigit() else (pr.number if pr is not None else getattr(facts, "pr", None))
    if number is not None and number in found.prs:
        return True
    if pr is not None and pr.branch in found.branches:
        return True
    head = getattr(facts, "head", None) or (pr.head if pr is not None else None)
    if head and head in found.heads:
        return True
    target = getattr(facts, "target", "") or getattr(facts, "base", "")
    return bool(target) and target in found.targets


# ---- the deliveries seen

class Deliveries:
    """The delivery ids seen, kept in a file (one id a line) so that a redelivery wakes nothing twice, restart or not."""

    def __init__(self, path, keep=DELIVERIES_KEPT):
        self.path, self.keep, self.lock = Path(path), keep, threading.Lock()
        self.seen = OrderedDict()
        try:
            self.seen.update((line, None) for line in self.path.read_text().split("\n") if line)
        except FileNotFoundError:
            pass

    def fresh(self, delivery):
        """True the first time `delivery` is asked about (it is recorded now); a delivery with no id is always fresh."""
        if not delivery:
            return True
        with self.lock:
            if delivery in self.seen:
                return False
            self.seen[delivery] = None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if len(self.seen) > 2 * self.keep:
                while len(self.seen) > self.keep:
                    self.seen.popitem(last=False)
                self.path.write_text("".join(f"{one}\n" for one in self.seen))
            else:
                with open(self.path, "a") as handle:
                    handle.write(delivery + "\n")
            return True


# ---- the repository's hook

def provider_of(loaded, repository):
    """The provider whose hook the repository's host takes (its `code_host`); None when that host has no webhooks."""
    host = loaded.repository_value(repository, "code_host")
    return host if host in PROVIDERS else None


def connect(loaded, repository):
    """The transport of the repository's host (GitHub, or the Forgejo at its `host_url`)."""
    provider = provider_of(loaded, repository)
    if provider is None:
        raise ValueError(f"repositories.{repository}.code_host is {loaded.repository_value(repository, 'code_host')!r}: it has no webhooks")
    return PROVIDERS[provider].transport_of(loaded, repository)


def hooks_of(http, slug, provider="github"):
    return http.pages(PROVIDERS[provider].hooks_path(slug))


def ours(rows, url):
    """The hooks of the repository that deliver to `url`."""
    return [row for row in rows if (row.get("config") or {}).get("url") == url]


def body_of(url, key, events=HOOK_EVENTS):
    return {"active": True, "events": list(events), "config": {"url": url, "content_type": "json", "insecure_ssl": "0", **({"secret": key} if key else {})}}


def current(row, url, provider="github"):
    return PROVIDERS[provider].current(row, url)


def on(http, slug, url, key, provider="github"):
    """Make sure the repository has one hook to `url` with the events of the provider and the secret `key`: `created`, `updated` or `unchanged`
    (the host does not show a secret, so a hook that is otherwise right is left as it is)."""
    found_provider = PROVIDERS[provider]
    path = found_provider.hooks_path(slug)
    body = found_provider.hook_body(url, key, tuple(found_provider.events))
    found = ours(hooks_of(http, slug, provider), url)
    if not found:
        http.send("POST", path, body)
        return "created"
    first, extra = found[0], found[1:]
    for row in extra:
        http.send("DELETE", f"{path}/{row['id']}")
    if found_provider.current(first, url) and not extra:
        return "unchanged"
    if not found_provider.current(first, url):
        http.send("PATCH", f"{path}/{first['id']}", {k: v for k, v in body.items() if k not in ("name", "type")})
    return "updated"


def off(http, slug, url, provider="github"):
    """Remove the hooks of the repository that deliver to `url`: `removed`, or `absent`."""
    path = PROVIDERS[provider].hooks_path(slug)
    found = ours(hooks_of(http, slug, provider), url)
    for row in found:
        http.send("DELETE", f"{path}/{row['id']}")
    return "removed" if found else "absent"


def status(http, slug, url, provider="github"):
    """The hook of the repository that delivers to `url` (`{id, active, events, url}`), or None."""
    found = ours(hooks_of(http, slug, provider), url)
    if not found:
        return None
    row = found[0]
    return {"id": row["id"], "active": bool(row.get("active")), "events": list(row.get("events") or []), "url": url,
            "current": current(row, url, provider)}


def url_of(loaded, provider="github"):
    """Where the host delivers: `web.api_url` and the route; None when the Funnel's URL is not set."""
    base = loaded.value("web.api_url")
    return base.rstrip("/") + f"/api/hooks/{provider}" if base else None


def dump(found):
    return json.dumps(found, indent=2)
