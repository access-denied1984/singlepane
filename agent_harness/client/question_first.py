"""UserPromptSubmit hook: a message from the user that asks a question gets a reminder to answer it first.

Agents kept acting on a question as if it were an order: they edited, merged or wrote to the tracker
while the user waited for an answer. A question mark outside links and code marks a question; the
reminder is added as context for this turn and refuses nothing. Text the client sends on its own (task
notices, system notes, command output) starts with "<" or "[" and is not a user's question.

    question_first.py   (reads the hook's JSON on stdin; Claude Code and Codex use the same fields)
"""

import json
import re
import sys

REMINDER = ("The user's message asks a question. Answer it in words first, then do what the message asks; no "
            "edits, runs, merges or external writes before the answer. Take any form, place or count the message "
            "asks for literally.")
NOT_USER = ("<", "[")
NOT_PROSE = re.compile(r"```.*?```|`[^`]*`|\S+://\S+", re.S)


def asks(prompt):
    return not prompt.lstrip().startswith(NOT_USER) and "?" in NOT_PROSE.sub(" ", prompt)


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    if isinstance(prompt, str) and asks(prompt):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": REMINDER}}))


if __name__ == "__main__":
    main()
