"""Stop hook for Claude Code and Codex: a desktop notification only when the agent marked the task done.

    singlepane hook notify-done <client name>

The marker is a line consisting of exactly "✅ DONE" in the last assistant message (the rule is in the
playbook's personal/rules.md). Turns that end on "waiting for server/CI/answer" have no marker and stay
silent. Both clients pass `last_assistant_message`; the transcript is a fallback in Claude Code's format.
Every turn also records the owner's messages of the session journal (`transcript_path`) as `owner_correction`
events: see `owner_corrections`.
"""
import json
import subprocess
import sys

from . import owner_corrections

MARKER = "✅ DONE"


def last_text(event):
    text = event.get("last_assistant_message")
    if isinstance(text, str):
        return text
    path = event.get("transcript_path")
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        msg = entry.get("message") or {}
        if entry.get("type") != "assistant" or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        parts = [b.get("text", "") for b in content or [] if b.get("type") == "text"]
        if parts:
            return "\n".join(parts)
    return ""


def main(argv):
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    client = argv[0] if argv else "Agent"
    if any(line.strip() == MARKER for line in last_text(event).splitlines()):
        subprocess.run(["notify-send", client, f"{client}: задача сделана"], check=False)
    owner_corrections.bind_store()
    owner_corrections.from_transcript(client.lower(), event)
