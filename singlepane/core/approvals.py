"""Approvals: before an action the owner set to `ask` (controls.py), the harness pins one Yes/No question on the
corkboard (`hermes corkboard add --kind yes_no`, dedupe key `harness:<action>:<subject>`) and waits; his Yes lets
the next pass go on, No or a dismissed pin stops it. `auto` goes at once.

The answer is read from corkboard's own database (`<hermes root>/plugin-data/corkboard/data.db`, read-only): the
CLI prints no answers. A missing database or pin counts as no answer yet. A new question is also sent to the owner's channel (`notify`) with
the command that answers it.
"""
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import alarms, controls
from .language import say

DB = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "plugin-data" / "corkboard" / "data.db"


REASK_WHEN_DISMISSED = frozenset({"publish_fixes"})
"""Actions whose dismissed question is asked again instead of read as No: Dismiss only removes the card from view, and a
No here declined a whole fix run (PR #487). The same dedupe key reopens the pin on the corkboard."""


def corkboard_pin(argv):
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if done.returncode:
        why = (done.stderr or done.stdout).strip()[-200:]
        alarms.fallback(f"approval question not pinned: {argv[3] if len(argv) > 3 else argv}", why)
        alarms.report(f"approval question not pinned: {why}")
        return None
    return done.stdout


def pinned(db, key):
    """`(status, answer)` of the pin with this dedupe key, or None."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT status, answer FROM pins WHERE dedupe_key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return row


def response(key, *, db=DB):
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT answer, answer_note, answered_at, link FROM pins "
                               "WHERE dedupe_key=? AND status='done'", (key,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row if row and (row[0] or "").strip().lower() in ("yes", "no") else None


def answer(key, *, db=DB):
    row = pinned(db, key)
    if row and row[0] == "done" and (row[1] or "").strip():
        return row[1]
    return None


def ask(key, title, question, link=None, *, db=DB, pin=corkboard_pin, since=None, fresh=False):
    if not fresh:
        if since is None and answer(key, db=db) is not None:
            return
        result = response(key, db=db) if since is not None else None
        if result and result[2] and result[2] >= since:
            return
    return pin(["hermes", "corkboard", "add", title, "--kind", "yes_no", "--question", question,
                *(["--link", link] if link else []), "--dedupe-key", key])


def gate(controls_path, project, action, subject, *, title, question, link=None, db=DB, pin=corkboard_pin, notify=None,
         mode=None):
    """`go`, `wait` or `stop` for one action on one subject (a run and its commit, a PR and its head). `mode` (`ask` or
    `auto`) is the project's workflow deciding for the owner's controls."""
    loaded = controls.load(controls_path, project)
    asks = (mode or loaded["approvals"].get(action)) == "ask" \
        or (action == "publish_fixes" and loaded["policy"]["on_comment"] == "ask")   # policy: the owner decides
    if not asks:
        return "go"
    key = f"harness:{action}:{subject}"
    row = pinned(db, key)
    if row is not None and row[0] == "dismissed" and action in REASK_WHEN_DISMISSED:
        row = None
    if row is None:
        added = pin(["hermes", "corkboard", "add", title, "--kind", "yes_no", "--question", question,
                     *(["--link", link] if link else []), "--dedupe-key", key])
        found = re.match(r"pinned (\S+)", added or "")
        if notify and found:
            message = say("approval_message", head="\n".join([title, question, *([link] if link else [])]),
                          pin=found.group(1))
            message.project = project
            notify(message)
        return "wait"
    status, answer = row
    if status == "done":
        return "go" if (answer or "").strip().lower() == "yes" else "stop"
    if status == "dismissed":
        return "stop"
    return "wait"
