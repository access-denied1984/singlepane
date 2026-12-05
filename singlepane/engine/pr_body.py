"""The body of the engine's PR: the setting `pr_body` filled from the journal of the current head.

Fields: `{summary}` (the last worker result's `data.summary`), `{checks}` (the checks result of the head: the command, its
exit and the last `pr_body_check_lines` lines of `data.tail`), `{review}` (the reviewer's verdict on the head and its
findings that do not block), `{task_url}`, `{closing}` and `{title}`. A field with nothing to say reads `none`.
"""
import hashlib
import re

NONE = "none"
FIELDS = ("summary", "checks", "review", "task_url", "closing", "title")
PLACEHOLDER = re.compile(r"\{(" + "|".join(FIELDS) + r")\}")


def last(entries, step, head=None):
    """The latest entry of `step` (for `head` when it is given), or {}."""
    found = [e for e in entries if e.get("step") == step and (head is None or e.get("head") == head)]
    return found[-1] if found else {}


def summary_of(entries):
    text = (last(entries, "worker").get("data") or {}).get("summary")
    return text.strip() if isinstance(text, str) and text.strip() else NONE


def checks_of(entries, head, lines):
    entry = last(entries, "checks", head)
    if not entry:
        return NONE
    data = entry.get("data") or {}
    command = f"`{data['command']}`: " if data.get("command") else ""
    code = f" (exit {data['exit']})" if data.get("exit") is not None else ""
    text = f"{command}{entry.get('result')}{code}"
    tail = str(data.get("tail") or "").splitlines()[-lines:]
    return f"{text}\n```\n" + "\n".join(tail) + "\n```" if any(line.strip() for line in tail) else text


def review_of(entries, head):
    entry = last(entries, "reviewer", head)
    if not entry:
        return NONE
    notes = []
    for item in (entry.get("data") or {}).get("findings") or []:
        if not isinstance(item, dict) or item.get("severity") == "must":
            continue
        where = f" ({item['file']}:{item['line']})" if item.get("file") and item.get("line") else ""
        notes.append(f"- {item.get('severity') or 'nit'}: {item.get('summary') or ''}{where}")
    return "\n".join([str(entry.get("result")), *notes])


def local_paths_out(text, folder, home):
    """`text` without local paths: the worktree `folder` becomes `.`, the `home` folder `~`, the longest first."""
    for path, mark in sorted(((str(folder or "").rstrip("/"), "."), (str(home or "").rstrip("/"), "~")), key=lambda p: -len(p[0])):
        if path:
            text = re.sub(re.escape(path) + r"(?![\w.-])", lambda _: mark, text)
    return text


def render(template, entries, head, task, closing, lines, folder, home):
    """The PR body for `task` at `head`: no placeholder is left in it, no local path in the journal's text."""
    clean = lambda text: local_paths_out(text, folder, home)
    values = {"summary": clean(summary_of(entries)), "checks": clean(checks_of(entries, head, lines)), "review": clean(review_of(entries, head)),
              "task_url": task.url, "closing": closing or "", "title": task.title}
    return PLACEHOLDER.sub(lambda found: values[found.group(1)], template).rstrip() + "\n"


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()
