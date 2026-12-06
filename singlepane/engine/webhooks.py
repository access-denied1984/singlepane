"""GitHub webhooks: the signature of a delivery, which references an event concerns, and the repository's own hook.

A delivery reaches the daemon at `POST /api/hooks/github` of the public listener (api.py), is answered 204 at once and handled
by the daemon's next pass (`Daemon.receive`, `Daemon.read_hooks`). `EVENTS` is the registry `event name -> function(payload) ->
Concerns`: what the event is about, as numbers, branches, head commits and target branches, which the daemon matches against the
references it knows. An event of no entry concerns the whole repository: one poll of it. `engine webhook on|off|status <repository>`
(`cli.py`) creates, removes or shows the hook of a repository; the daemon never does.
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

from .adapters import github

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
    file = Path(loaded.value("webhooks.secret_file")).expanduser()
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
    discover: bool = False      # a reference may be new (a task queued, a PR opened, a mention): the sources are asked, not only the known read
    poll: bool = False          # the whole repository is polled once


def _number(found):
    return found.get("number") if isinstance(found, dict) and isinstance(found.get("number"), int) else None


def _numbers(*found):
    return tuple(number for item in found if (number := _number(item)) is not None)


def issue(payload):
    return Concerns(tasks=_numbers(payload.get("issue")), discover=True)


def sub_issue(payload):
    return Concerns(tasks=_numbers(payload.get("parent_issue"), payload.get("sub_issue"), payload.get("issue")), discover=True)


def comment(payload):
    """A comment of an issue (a PR is one: its comment concerns the PR as well); a new mention may be in it."""
    found = payload.get("issue") or {}
    number = _number(found)
    return Concerns(tasks=_numbers(found), prs=(number,) if number is not None and "pull_request" in found else (), discover=True)


def pull(payload):
    found = payload.get("pull_request") or {}
    number = _number(found) or (payload["number"] if isinstance(payload.get("number"), int) else None)
    branch = (found.get("head") or {}).get("ref")
    return Concerns(prs=(number,) if number is not None else (), branches=(branch,) if branch else (), discover=payload.get("action") != "synchronize")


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
    "issues": issue, "sub_issues": sub_issue, "issue_comment": comment,
    "pull_request": pull, "pull_request_review": pull, "pull_request_review_comment": pull, "pull_request_review_thread": pull,
    "check_run": head_of("check_run"), "check_suite": head_of("check_suite"), "status": commit_status,
    "push": push,
}
HOOK_EVENTS = tuple(EVENTS)         # what the repository's hook is asked to send
QUIET = ("ping",)                   # sent by GitHub to test a hook: nothing to read


def concerns(event, payload):
    """What `event` with `payload` is about; an event the registry does not know concerns the whole repository (one poll)."""
    if event in QUIET:
        return Concerns()
    if event not in EVENTS:
        return Concerns(poll=True)
    return EVENTS[event](payload)


def repository_of(payload):
    found = payload.get("repository")
    name = found.get("full_name") if isinstance(found, dict) else None
    return name if isinstance(name, str) else None


def matches(found, works_on, known):
    """Whether the reference `known` (the daemon's `Known`) is one `found` concerns; `works_on` is its workflow's."""
    ref, facts, pr = known.ref, known.facts, known.pr
    if works_on in ("task", "epic") and ref.id.isdigit() and int(ref.id) in found.tasks:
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

def connect(loaded, repository):
    """The transport of the repository's GitHub."""
    return github.transport_of(loaded, repository)


def hooks_of(http, slug):
    return http.pages(f"/repos/{slug}/hooks")


def ours(rows, url):
    """The hooks of the repository that deliver to `url`."""
    return [row for row in rows if (row.get("config") or {}).get("url") == url]


def body_of(url, key, events=HOOK_EVENTS):
    return {"active": True, "events": list(events), "config": {"url": url, "content_type": "json", "insecure_ssl": "0", **({"secret": key} if key else {})}}


def current(row, url):
    config = row.get("config") or {}
    return bool(row.get("active")) and list(row.get("events") or []) == list(HOOK_EVENTS) and config.get("content_type") == "json" \
        and config.get("insecure_ssl", "0") in ("0", 0) and config.get("url") == url


def on(http, slug, url, key):
    """Make sure the repository has one hook to `url` with the events of `HOOK_EVENTS` and the secret `key`: `created`, `updated` or `unchanged`
    (GitHub does not show a secret, so a hook that is otherwise right is left as it is)."""
    found = ours(hooks_of(http, slug), url)
    if not found:
        http.send("POST", f"/repos/{slug}/hooks", {"name": "web", **body_of(url, key)})
        return "created"
    first, extra = found[0], found[1:]
    for row in extra:
        http.send("DELETE", f"/repos/{slug}/hooks/{row['id']}")
    if current(first, url) and not extra:
        return "unchanged"
    if not current(first, url):
        http.send("PATCH", f"/repos/{slug}/hooks/{first['id']}", body_of(url, key))
    return "updated"


def off(http, slug, url):
    """Remove the hooks of the repository that deliver to `url`: `removed`, or `absent`."""
    found = ours(hooks_of(http, slug), url)
    for row in found:
        http.send("DELETE", f"/repos/{slug}/hooks/{row['id']}")
    return "removed" if found else "absent"


def status(http, slug, url):
    """The hook of the repository that delivers to `url` (`{id, active, events, url}`), or None."""
    found = ours(hooks_of(http, slug), url)
    if not found:
        return None
    row = found[0]
    return {"id": row["id"], "active": bool(row.get("active")), "events": list(row.get("events") or []), "url": url,
            "current": current(row, url)}


def url_of(loaded):
    """Where GitHub delivers: `web.api_url` and the route; None when the Funnel's URL is not set."""
    base = loaded.value("web.api_url")
    return base.rstrip("/") + "/api/hooks/github" if base else None


def dump(found):
    return json.dumps(found, indent=2)
