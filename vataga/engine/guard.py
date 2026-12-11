"""The forbidden-words check of everything the engine writes outside, for a repository with `public = true`.

`protect(engine)` wraps the engine's tracker, code host and git so that each outside write passes the check first: a task's
status, a PR's branch, title and body, a reply in a comment thread, and the commit messages and branch of a push. The check is `core/deny_terms.find_text`
over the terms of the machine's deny list (`core/deny_terms.path`, read again at each write). A hit refuses the write
(`Forbidden`, nothing was written) and run.py then asks the owner (`<step>: forbidden word`, source `guard`). The word itself
is never repeated in a message or the journal: only what held it. A deny list that cannot be read refuses every write: without
it nothing can be said to be clean.
"""
from ..common import deny_terms

SOURCE = "guard"
ASK = "forbidden word"


class Forbidden(Exception):
    """A write was refused because its text holds a forbidden word (or the deny list is unreadable); nothing was written."""


class Guard:
    def __init__(self, terms=None):
        self.terms = terms or (lambda: deny_terms.load(deny_terms.path()))

    def check(self, what, *texts):
        try:
            terms = self.terms()
        except OSError as error:
            raise Forbidden(f"{what}: the deny list cannot be read ({error.__class__.__name__}), so nothing is written") from None
        if deny_terms.find_text("\n".join(t for t in texts if t), terms):
            raise Forbidden(f"{what} holds a forbidden word: not written")


class Wrapped:
    def __init__(self, inner, guard):
        self.inner, self.guard = inner, guard

    def __getattr__(self, name):
        return getattr(self.inner, name)


class Tracker(Wrapped):
    def set_status(self, number, event):
        self.guard.check(f"the task status {event!r}", event, getattr(self.inner, "statuses", {}).get(event, ""))
        return self.inner.set_status(number, event)

    def set_epic_status(self, id, event):
        self.guard.check(f"the epic status {event!r}", event, getattr(self.inner, "statuses", {}).get(event, ""))
        return self.inner.set_epic_status(id, event)

    def close(self, number, reason):
        self.guard.check("the closing reason", reason)
        return self.inner.close(number, reason)

    def close_epic(self, id, reason):
        self.guard.check("the closing reason", reason)
        return self.inner.close_epic(id, reason)

    def comment(self, number, text):
        self.guard.check("a comment on a task", text)
        return self.inner.comment(number, text)

    def split(self, number, tasks):
        self.guard.check("a sub-task", *(text for task in tasks for text in (task["title"], task.get("body", ""))))
        return self.inner.split(number, tasks)

    def create_task(self, title, body, labels=()):
        self.guard.check("a task", title, body, *labels)
        return self.inner.create_task(title, body, labels)


class Host(Wrapped):
    def open_pr(self, branch, base, title, body):
        self.guard.check("the PR title", title)
        self.guard.check("the PR body", body)
        self.guard.check("the PR branch", branch)
        return self.inner.open_pr(branch, base, title, body)

    def edit_pr(self, pr, body):
        self.guard.check("the PR body", body)
        return self.inner.edit_pr(pr, body)

    def post_review(self, pr, head, draft, marker):
        comments = draft.get("comments") or () if isinstance(draft, dict) else ()
        self.guard.check("the review", *([draft.get("body")] if isinstance(draft, dict) else []), *(c.get("body") for c in comments if isinstance(c, dict)))
        return self.inner.post_review(pr, head, draft, marker)

    def reply(self, pr, thread_id, body, marker):
        self.guard.check("a reply in a comment thread", body, marker)
        return self.inner.reply(pr, thread_id, body, marker)


class Git(Wrapped):
    def push(self, folder, expected_remote_head):
        self.guard.check("a commit message to push", *self.inner.outgoing(folder, expected_remote_head))
        return self.inner.push(folder, expected_remote_head)

    def push_branch(self, name, source, expected):
        self.guard.check("a commit to push", *self.inner.merge_outgoing(name, source))
        return self.inner.push_branch(name, source, expected)

    def ensure_branch(self, name, start, publish):
        if publish:
            self.guard.check("an epic branch to push", *self.inner.merge_outgoing(name, start))
        return self.inner.ensure_branch(name, start, publish)

    def push_merge(self, target, expected, new):
        self.guard.check("a merge commit to push", *self.inner.merge_outgoing(target, new))
        return self.inner.push_merge(target, expected, new)


def protect(engine, terms=None):
    """Put the check in front of the outside writes of `engine` (its ports are replaced); the engine."""
    guard = Guard(terms)
    engine.tracker, engine.host, engine.git = Tracker(engine.tracker, guard), Host(engine.host, guard), Git(engine.git, guard)
    return engine
