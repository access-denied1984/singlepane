#!/usr/bin/env python3
"""Output hook: output_gate.py <claude|codex>, the hook's JSON on stdin, limits in output_gate.json next to it.

PreToolUse:Read: a file longer than read_chars characters read without `limit` is refused (exit 2, hint on
stderr). PostToolUse:Bash: output longer than bash_chars characters goes whole to a file in the agent's
temporary directory; the model gets its start, its end and the path. Claude receives the cut output in
updatedToolOutput, Codex as a block decision carrying it in `reason`.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, cast

SETTINGS = Path(__file__).resolve().with_name("output_gate.json")
WHOLE_READ = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".ipynb"})
STDERR_SHARE = 3


def as_dict(value: Any) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def limits() -> dict[str, int]:
    found = as_dict(json.loads(SETTINGS.read_text(encoding="utf-8")))
    return {key: int(found[key]) for key in ("read_chars", "bash_chars")}


def read_refusal(tool_input: dict[str, Any], limit: int) -> str | None:
    path = Path(str(tool_input.get("file_path") or ""))
    if tool_input.get("limit") is not None or path.suffix.lower() in WHOLE_READ:
        return None
    try:
        if path.stat().st_size <= limit:
            return None
        with path.open(encoding="utf-8", errors="replace") as stream:
            length = len(stream.read(limit + 1))
    except OSError:
        return None
    if length <= limit:
        return None
    return (f"output_gate: {path} is longer than {limit} characters. Read what you need: Read with offset/limit, "
            f"grep -n for a word, sed -n 'A,Bp'.")


def cut(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    half = budget // 2
    return f"{text[:half]}\n… [{len(text) - 2 * half} characters skipped] …\n{text[len(text) - half:]}"


def spill(text: str) -> Path | None:
    folder = Path(os.environ.get("CLAUDE_CODE_TMPDIR") or tempfile.gettempdir()) / "output-gate"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), suffix=".txt", dir=folder)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
    except OSError as exc:
        print(f"output_gate: output not saved to {folder} ({exc}), left uncut", file=sys.stderr)
        return None
    return Path(name)


def note(length: int, limit: int, path: Path) -> str:
    return (f"\n[output_gate: output of {length} characters cut to {limit}; whole: {path}; "
            f"read it with grep -n or sed -n 'A,Bp']")


def claude_output(response: dict[str, Any], limit: int) -> dict[str, Any] | None:
    stdout, stderr = str(response.get("stdout") or ""), str(response.get("stderr") or "")
    length = len(stdout) + len(stderr)
    if length <= limit or response.get("isImage"):
        return None
    path = spill(stdout + (f"\n--- stderr ---\n{stderr}" if stderr else ""))
    if path is None:
        return None
    err_budget = min(len(stderr), limit // STDERR_SHARE)
    updated = dict(response, stdout=cut(stdout, limit - err_budget) + note(length, limit, path),
                   stderr=cut(stderr, err_budget))
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": updated}}


def response_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    found = as_dict(response)
    parts = [str(found[key]) for key in ("stdout", "output", "stderr") if isinstance(found.get(key), str) and found[key]]
    return "\n".join(parts) if parts else json.dumps(response, ensure_ascii=False)


def codex_output(response: Any, limit: int) -> dict[str, Any] | None:
    text = response_text(response)
    if len(text) <= limit:
        return None
    path = spill(text)
    if path is None:
        return None
    return {"decision": "block", "reason": cut(text, limit) + note(len(text), limit, path)}


AGENTS: dict[str, Callable[[Any, int], dict[str, Any] | None]] = {
    "claude": lambda response, limit: claude_output(as_dict(response), limit), "codex": codex_output}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in AGENTS:
        print(f"output_gate: the agent is one of {', '.join(AGENTS)}", file=sys.stderr)
        return 1
    try:
        payload = as_dict(json.load(sys.stdin))
        found = limits()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"output_gate: input or {SETTINGS.name} not parsed ({type(exc).__name__}), skipped", file=sys.stderr)
        return 0
    tool, event = payload.get("tool_name"), payload.get("hook_event_name")
    if event == "PreToolUse" and tool == "Read":
        refusal = read_refusal(as_dict(payload.get("tool_input")), found["read_chars"])
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return 2
    elif event == "PostToolUse" and tool == "Bash":
        output = AGENTS[argv[1]](payload.get("tool_response"), found["bash_chars"])
        if output is not None:
            print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
