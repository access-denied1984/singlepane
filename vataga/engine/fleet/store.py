"""The hub's store (C4): machines, leases, the term, join codes, commands and their results.

Files under `<state>/fleet/`, one JSON file per kind, each written atomically (a temporary file in the same folder,
then `os.replace`) while `<state>/fleet/.lock` is held with `fcntl.flock`. A crash leaves the old file whole.

A join token is never stored: a machine row keeps its sha256, and `by_token` compares hashes in constant time.
Every public function takes `state` first and takes the lock itself; none calls another public one inside the lock
(flock on two descriptors of one process would wait on itself).
"""
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path

FOLDER = "fleet"


@dataclass(frozen=True)
class Machine:
    name: str
    token_sha256: str
    joined_at: str
    last_seen: str | None
    hub: bool = False
    version: str = ""
    commit: str = ""
    api_url: str = ""
    listen_url: str = ""
    slots_free: int = 0
    slots_total: int = 0
    capabilities: dict = field(default_factory=dict)
    poll_sent_at: str | None = None


@dataclass(frozen=True)
class Lease:
    reference: str
    machine: str
    term: tuple[int, str]
    since: str
    renewed: str
    releasing: str | None = None


@dataclass(frozen=True)
class Command:
    id: str
    machine: str
    kind: str
    args: dict
    at: str


@dataclass(frozen=True)
class Result:
    id: str
    outcome: str
    detail: dict
    at: str


class LeaseTaken(Exception):
    """The reference is leased to another machine."""

    def __init__(self, reference, holder):
        super().__init__(f"{reference} is leased to {holder}")
        self.reference = reference
        self.holder = holder


def folder(state):
    return Path(state) / FOLDER


@contextlib.contextmanager
def locked(state):
    root = folder(state)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield root


def read(root, name, default):
    try:
        return json.loads((root / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write(root, name, data):
    """Replace `<root>/<name>` whole: the old file stays when anything fails before the `os.replace`."""
    handle, temp = tempfile.mkstemp(dir=root, prefix=f".{name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, root / name)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


def now_text():
    return datetime.now(timezone.utc).isoformat()


def make(kind, row):
    known = {item.name for item in fields(kind)}
    return kind(**{key: value for key, value in row.items() if key in known})


def lease_of(row):
    return make(Lease, {**row, "term": tuple(row["term"])})


def lease_row(lease):
    return {**asdict(lease), "term": list(lease.term)}


# machines

def machines(state) -> dict[str, Machine]:
    with locked(state) as root:
        return {name: make(Machine, row) for name, row in read(root, "machines.json", {}).items()}


def save_machine(state, machine: Machine) -> None:
    with locked(state) as root:
        rows = read(root, "machines.json", {})
        rows[machine.name] = asdict(machine)
        write(root, "machines.json", rows)


def remove_machine(state, name: str) -> bool:
    with locked(state) as root:
        rows = read(root, "machines.json", {})
        if name not in rows:
            return False
        del rows[name]
        write(root, "machines.json", rows)
        return True


def by_token(state, token: str) -> Machine | None:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    found = None
    for machine in machines(state).values():
        if hmac.compare_digest(machine.token_sha256, digest):
            found = machine
    return found


# leases

def leases(state) -> dict[str, Lease]:
    with locked(state) as root:
        return {reference: lease_of(row) for reference, row in read(root, "leases.json", {}).items()}


def grant(state, reference, machine, term) -> Lease:
    with locked(state) as root:
        rows = read(root, "leases.json", {})
        held = rows.get(reference)
        if held is not None:
            if held["machine"] != machine:
                raise LeaseTaken(reference, held["machine"])
            return lease_of(held)
        at = now_text()
        lease = Lease(reference, machine, tuple(term), at, at)
        rows[reference] = lease_row(lease)
        write(root, "leases.json", rows)
        return lease


def renew(state, machine, references, at) -> None:
    with locked(state) as root:
        rows = read(root, "leases.json", {})
        changed = False
        for reference in references:
            row = rows.get(reference)
            if row is not None and row["machine"] == machine:
                row["renewed"] = at
                changed = True
        if changed:
            write(root, "leases.json", rows)


def set_lease(state, lease: Lease) -> None:
    with locked(state) as root:
        rows = read(root, "leases.json", {})
        rows[lease.reference] = lease_row(lease)
        write(root, "leases.json", rows)


def drop_lease(state, reference) -> Lease | None:
    with locked(state) as root:
        rows = read(root, "leases.json", {})
        row = rows.pop(reference, None)
        if row is None:
            return None
        write(root, "leases.json", rows)
        return lease_of(row)


# term

def term(state) -> tuple[int, str] | None:
    with locked(state) as root:
        row = read(root, "term.json", None)
    return None if row is None else (row["number"], row["name"])


def set_term(state, number: int, name: str, hub_url: str) -> None:
    with locked(state) as root:
        write(root, "term.json", {"number": number, "name": name, "hub_url": hub_url})


# join codes: only the sha256 of a code is kept

def code_key(code):
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def stamp(moment):
    return moment.isoformat()


def make_code(state, ttl: int, now) -> str:
    code = secrets.token_urlsafe(16)
    with locked(state) as root:
        rows = read(root, "codes.json", {})
        rows = {key: expires for key, expires in rows.items() if datetime.fromisoformat(expires) > now}
        rows[code_key(code)] = stamp(now + timedelta(seconds=ttl))
        write(root, "codes.json", rows)
    return code


def use_code(state, code: str, now) -> bool:
    key = code_key(code)
    with locked(state) as root:
        rows = read(root, "codes.json", {})
        expires = rows.pop(key, None)
        if expires is None:
            return False
        write(root, "codes.json", rows)       # used or expired, the code is gone either way
        return datetime.fromisoformat(expires) > now


# commands and results

def enqueue(state, machine, kind, args) -> Command:
    command = Command(uuid.uuid4().hex, machine, kind, args, now_text())
    with locked(state) as root:
        rows = read(root, "commands.json", [])
        rows.append(asdict(command))
        write(root, "commands.json", rows)
    from . import channel       # channel imports this module
    channel.notify(machine)
    return command


def pending(state, machine) -> list[Command]:
    with locked(state) as root:
        rows = read(root, "commands.json", [])
        done = read(root, "results.json", [])
    answered = {row["id"] for row in done}
    return [make(Command, row) for row in rows if row["machine"] == machine and row["id"] not in answered]


def record_result(state, result: Result, keep: int) -> Result:
    with locked(state) as root:
        rows = read(root, "results.json", [])
        for row in rows:
            if row["id"] == result.id:
                return make(Result, row)
        rows.append(asdict(result))
        write(root, "results.json", rows[-keep:])
        commands = read(root, "commands.json", [])
        left = [row for row in commands if row["id"] != result.id]
        if len(left) != len(commands):
            write(root, "commands.json", left)
        return result


def result_of(state, id) -> Result | None:
    with locked(state) as root:
        for row in read(root, "results.json", []):
            if row["id"] == id:
                return make(Result, row)
    return None
