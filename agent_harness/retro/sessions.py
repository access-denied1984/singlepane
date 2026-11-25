"""Reads the owner's messages and the reports of reviewer roles from Claude Code and Codex session journals.

For a project without pull requests the owner is the reviewer: corrections arrive as messages in agent
sessions. Each owner message is kept with the end of the agent's message before it, so the retro can tell
a correction from an assignment. A reviewer role's report is kept whole. Every row has a stable `url`,
which the ledger records cite like a comment URL. A resumed or forked session copies earlier messages into
its own journal, so the key names the message, not the session: Claude's message `uuid` or background
agent id; for Codex, the time and a hash of the text.

Claude: `<projects>/<prefix>*/*.jsonl`, one file per session; subagent journals live in subfolders and are
not read. Codex: `<sessions>/**/*.jsonl`; sessions spawned as subagents are skipped, a session whose first
message starts a role run ("Ты исполняешь роль 'x'", "You run the role 'x'") yields that role's report.
"""

import hashlib
import json
import re
import sqlite3
from pathlib import Path

PREVIOUS = 1500
BODY = 4000
ROLE_START = re.compile(r"(?:Ты исполняешь роль|You run the role) '([\w-]+)'")
NOT_OWNER = ("<", "Caveat:", "[Request interrupted", "# AGENTS.md instructions", "Stop hook feedback",
             "Another Claude session sent a message", "[SYSTEM NOTIFICATION",
             "This session is being continued from a previous conversation")
# A background agent's report arrives later as a notification naming its task id.
NOTICE = re.compile(r"<task-id>([\w-]+)</task-id>.*?<result>(.*?)</result>", re.S)


def records(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield number, record


def texts(content, kinds=("text",)):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(part.get("text", "") for part in content
                     if isinstance(part, dict) and part.get("type") in kinds and part.get("text"))


def owner_text(text):
    text = text.strip()
    return "" if not text or text.startswith(NOT_OWNER) else text


def notified(text, background, session, at):
    """Reports of background agents whose completion notice is in `text`."""
    for agent, report in NOTICE.findall(text):
        if agent in background:
            yield {"kind": "role", "url": f"role:claude:{agent}", "client": "claude", "session": session,
                   "at": at, "role": background.pop(agent), "body": report.strip()[:BODY * 2]}


def claude_session(path):
    """Owner messages and role reports of one Claude Code session."""
    session, previous, roles, background = path.stem, "", {}, {}
    for _, record in records(path):
        if record.get("isSidechain") or record.get("isMeta"):
            continue
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        content = message.get("content")
        attachment = record.get("attachment") if isinstance(record.get("attachment"), dict) else {}
        if record.get("type") == "attachment" and attachment.get("type") == "queued_command":
            yield from notified(texts(attachment.get("prompt")), background, session, record.get("timestamp"))
            continue
        if record.get("type") == "assistant":
            said = texts(content)
            if said.strip():
                previous = said
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("name") in ("Agent", "Task"):
                    role = (part.get("input") or {}).get("subagent_type")
                    if role:
                        roles[part.get("id")] = role
        elif record.get("type") == "user":
            launched = record.get("toolUseResult") if isinstance(record.get("toolUseResult"), dict) else {}
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_result" and part.get("tool_use_id") in roles:
                    role = roles[part["tool_use_id"]]
                    if launched.get("isAsync") and launched.get("agentId"):
                        background[launched["agentId"]] = role  # the report comes later in a notification
                        continue
                    report = texts(part.get("content")) if not isinstance(part.get("content"), str) else part["content"]
                    if report.strip():
                        yield {"kind": "role", "url": f"role:claude:{record.get('uuid')}",
                               "client": "claude", "session": session, "at": record.get("timestamp"),
                               "role": role, "body": report[:BODY * 2]}
            text = texts(content)
            yield from notified(text, background, session, record.get("timestamp"))
            text = owner_text(text)
            if text:
                yield {"kind": "owner", "url": f"session:claude:{record.get('uuid')}",
                       "client": "claude", "session": session, "at": record.get("timestamp"),
                       "cwd": record.get("cwd"), "entrypoint": record.get("entrypoint"),
                       "previous": previous[-PREVIOUS:], "body": text[:BODY]}
                previous = ""


def codex_key(record, text):
    return f"{record.get('timestamp')}:{hashlib.sha1(text[:BODY].encode()).hexdigest()[:12]}"


def codex_session(path, cwd_prefix):
    """Owner messages of one Codex session, or the report of the role it ran."""
    session, previous, role, report, started = path.stem, "", None, None, None
    for _, record in records(path):
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if record.get("type") == "session_meta":
            source = payload.get("source")
            if isinstance(source, dict) and "subagent" in source:
                return
            if not str(payload.get("cwd") or "").startswith(cwd_prefix):
                return
            session = payload.get("id") or session
            continue
        if record.get("type") != "response_item" or payload.get("type") != "message":
            continue
        if payload.get("role") == "assistant":
            said = texts(payload.get("content"), ("output_text",))
            if said.strip():
                previous = said
                report = (record.get("timestamp"), said)
        elif payload.get("role") == "user":
            text = owner_text(texts(payload.get("content"), ("input_text",)))
            if not text:
                continue
            found = ROLE_START.match(text)
            if found and started is None:
                role = found.group(1)
            if role:
                started = True
                continue
            yield {"kind": "owner", "url": f"session:codex:{codex_key(record, text)}", "client": "codex",
                   "session": session, "at": record.get("timestamp"), "previous": previous[-PREVIOUS:],
                   "body": text[:BODY]}
            previous = ""
            started = True
    if role and report:
        at, said = report
        yield {"kind": "role", "url": f"role:codex:{session}", "client": "codex", "session": session,
               "at": at, "role": role, "body": said[:BODY * 2]}


# Hermes sessions the owner writes in; webhook, oneshot, cron and subagent sessions carry prompts of other programs.
HERMES_OWNER_SOURCES = ("cli", "tui", "desktop", "telegram")


def hermes_session(database, session):
    """Owner messages of one Hermes session, read from the profile's `state.db` (nothing when it is not there)."""
    path = Path(database).expanduser()
    if not path.is_file():
        return
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return
    try:
        found = db.execute("SELECT source, cwd FROM sessions WHERE id = ?", (session,)).fetchone()
        if not found or found[0] not in HERMES_OWNER_SOURCES:
            return
        previous = ""
        for number, role, content, at, summary in db.execute(
                "SELECT id, role, content, timestamp, _compressed_summary FROM messages "
                "WHERE session_id = ? AND active = 1 ORDER BY id", (session,)):
            if summary:
                continue
            if role == "assistant":
                if (content or "").strip():
                    previous = content
            elif role == "user":
                text = owner_text(content or "")
                if text:
                    yield {"kind": "owner", "url": f"session:hermes:{session}:{number}", "client": "hermes",
                           "session": session, "at": at, "cwd": found[1], "previous": previous[-PREVIOUS:],
                           "body": text[:BODY]}
                previous = ""
    except sqlite3.Error:
        return
    finally:
        db.close()


def session_rows(source, since=None):
    """Rows of every journal changed at or after `since` (a POSIX time), oldest journal first."""
    paths = []
    if source.get("claude_projects"):
        root = Path(source["claude_projects"]).expanduser()
        paths += [("claude", p) for d in sorted(root.glob(source["claude_prefix"] + "*")) for p in d.glob("*.jsonl")]
    if source.get("codex_sessions"):
        root = Path(source["codex_sessions"]).expanduser()
        paths += [("codex", p) for p in root.glob("**/*.jsonl")]
    paths = [(c, p) for c, p in paths if since is None or p.stat().st_mtime >= since]
    for client, path in sorted(paths, key=lambda item: item[1].stat().st_mtime):
        rows = claude_session(path) if client == "claude" else codex_session(path, source.get("codex_cwd", "/"))
        yield from rows
