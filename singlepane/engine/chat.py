"""Chat with a task's agent: the owner's messages to the session of the task's last role (`POST /api/chat`).

The outbox is `<state>/chat/<repository>/<reference name>.jsonl`, append-only, one line per change of a message:
`{id, text, state: "queued", at}` -> `{id, state: "sending"}` -> `{id, state: "replied", reply, session}` or
`{id, state: "failed", error}`. A message is what its lines say together (the last state wins); `sending` is shown as `sent`.
Nothing else is kept: the reply is whatever the adapter's `chat_send` prints.

Who may talk when:
- `send` runs under the task's step lock (the one `run.step` holds), so a step cannot start a role between its check and the
  message being admitted. A role step of the task running: the message is queued, and flushed after the step. No session and
  no role running: `NoSession`.
- A step that decides to START a role flushes the outbox first (`run.step`); recovery of a finished role never waits, since it
  is what records the session. The daemon flushes after a task's step ends and once at start.
- `flush` takes the task's flush lock, so one process sends at a time and, whoever holds it, a `sending` message nobody sends is
  left from a crash: it is sent again (at least once). The session is read at flush time. A message that finds no session
  while no role runs is `failed` with `no agent session`.
"""
import fcntl
import os
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import agents, api_json, events, inbox, processes
from .journal import Journal, state_root

QUEUED, SENDING, REPLIED, FAILED = "queued", "sending", "replied", "failed"
NO_SESSION = "no agent session"
OPEN = (QUEUED, SENDING)
SHOWN = {SENDING: "sent"}           # the page's states: queued | sent | replied | failed


class NoSessionYet(inbox.NoSession):
    """No session is recorded and no role runs: there is nobody to talk to."""


def outbox(engine, ref):
    """The outbox of reference `ref`, read and appended like a journal."""
    box = Journal(engine.repository, ref.name(), engine.state)
    root = Path(engine.state) if engine.state is not None else state_root()
    box.path = root / "chat" / engine.repository / f"{ref.name()}.jsonl"
    return box


def outboxes(state):
    """`[(repository, name)]` that have an outbox under `state`."""
    base = (Path(state) if state is not None else state_root()) / "chat"
    return sorted((str(file.parent.relative_to(base)), file.stem) for file in base.rglob("*.jsonl"))


def fold(entries):
    """`{id: message}` in the order the messages were admitted; a message is its lines put together."""
    found = {}
    for entry in entries:
        message = found.setdefault(entry["id"], {"id": entry["id"], "text": None, "state": QUEUED, "reply": None, "session": None,
                                                 "error": None})
        message.update({key: value for key, value in entry.items() if key in message})
    return found


def chat_json(engine, ref, message):
    return {"id": message["id"], "ref": ref.text(), "workflow": ref.workflow,
            "number": api_json.number_of(engine.loaded, ref), "text": message["text"],
            "state": SHOWN.get(message["state"], message["state"]), "reply": message["reply"], "session": message["session"],
            "error": message["error"]}


def pending(engine, ref):
    """Whether the outbox of reference `ref` holds a message not yet replied or failed."""
    return any(message["state"] in OPEN for message in fold(outbox(engine, ref).read()).values())


def emit(engine, ref, message):
    """The state change as an event of the global log, after it is written; the page re-reads on connect, so a failure loses nothing."""
    try:
        events.Log(engine.state, engine.loaded.value("api.events_keep")).append("chat", {"chat": chat_json(engine, ref, message)})
    except OSError:
        pass


def record(engine, ref, box, entry):
    box.append(entry)
    emit(engine, ref, fold(box.read())[entry["id"]])


def get(engine, ref, id):
    """The message `id` of reference `ref` as `ChatJson`; `KeyError` when the task has no such message."""
    return chat_json(engine, ref, fold(outbox(engine, ref).read())[id])


def running(engine, ref):
    """Whether a role step of the task is started and unfinished: its agent runs, or ended and `run.recover` has not yet
    recorded its session. Either way nothing is sent: the session is chosen after recovery."""
    from . import daemon        # the daemon imports this module
    return bool(daemon.handles_of(inbox.journal_of(engine, ref).read()))


def send(engine, ref, text):
    """Admit the owner's `text` for the agent of reference `ref`; the reply when it is not busy, else the queued message.

    `NoSessionYet` when there is no session to talk to and no role about to record one; `inbox.AnswerError("busy")` when the
    task's step lock stays taken for `inbox.answer_wait` seconds."""
    journal = inbox.journal_of(engine, ref)
    box = outbox(engine, ref)
    message = uuid.uuid4().hex
    with inbox.step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        busy = running(engine, ref)
        if not busy:
            try:
                inbox.chat_target(engine, ref)
            except inbox.NoSession:
                raise NoSessionYet("no agent session yet") from None
        record(engine, ref, box, {"id": message, "text": text, "state": QUEUED})
    if not busy:
        flush(engine, ref)
    return get(engine, ref, message)


@contextmanager
def flushing(box):
    path = box.path.with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def run_command(engine, model, session, folder, text):
    """`(reply, error)` of one message sent through the chosen adapter's `chat_send`."""
    argv = agents.chat_argv(engine.loaded, model, session, text)
    cwd = folder if folder and Path(folder).is_dir() else None
    env = {**os.environ, **(processes.task_tmpdir(cwd) if cwd else {}), **agents.agent_env(engine.loaded, model)}
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, cwd=cwd)
    except OSError as error:
        return None, f"{argv[0]}: {error}"
    if done.returncode:
        return None, ((done.stderr or done.stdout).strip()[-300:] or f"exit code {done.returncode}")
    return reply_of(done.stdout), None


def reply_of(output):
    """What the agent said: the output without the trailing `session_id: ...` line of `hermes chat -Q`."""
    lines = output.rstrip().split("\n")
    if lines and lines[-1].startswith("session_id:"):
        lines.pop()
    return "\n".join(lines).strip()


def flush(engine, ref):
    """Send the queued (and the unfinished `sending`) messages of reference `ref`, oldest first, while no role of it runs.

    Marks each `sending`, runs the adapter's `chat_send` with the session of the last role at this moment and records `replied` or
    `failed`; the messages this call settled, as `ChatJson`."""
    box = outbox(engine, ref)
    settled = []
    with flushing(box):
        while True:
            todo = [m for m in fold(box.read()).values() if m["state"] in OPEN]
            if not todo or running(engine, ref):
                return settled
            message = todo[0]
            record(engine, ref, box, {"id": message["id"], "state": SENDING})
            try:
                model, session, folder = inbox.chat_target(engine, ref)
            except inbox.NoSession:
                record(engine, ref, box, {"id": message["id"], "state": FAILED, "error": NO_SESSION})
            except inbox.AnswerError as error:
                record(engine, ref, box, {"id": message["id"], "state": FAILED, "error": str(error)})
            else:
                answer, error = run_command(engine, model, session, folder, message["text"])
                record(engine, ref, box, {"id": message["id"], "state": FAILED, "error": error} if error is not None else
                       {"id": message["id"], "state": REPLIED, "reply": answer, "session": session})
            settled.append(get(engine, ref, message["id"]))
