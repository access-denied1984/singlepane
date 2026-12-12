"""The claims file of the QA stands (C2, C3): who holds which slot of which stand.

`<machine folder>/stands.json` is read and written only here, under `fcntl.flock` of `stands.lock`, and replaced atomically. A file
that does not parse raises `StandsError`: treating it as empty would hand slots out twice."""
import fcntl
import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import settings

FILE = "stands.json"
LOCK = "stands.lock"
VERSION = 1
LAUNCH_STATE = {"up": "starting", "down": "stopping"}


class StandsError(Exception):
    pass


@dataclass(frozen=True)
class Claim:
    stand: str
    slot: int
    repository: str
    ref: str
    round: int
    state: str
    up: str | None
    down: str | None
    context: dict
    at: float


Owner = tuple[str, str, int]        # (repository, ref, round)


def folder(loaded) -> Path:
    return loaded.files[settings.MACHINE].parent


def _claim(row: dict) -> Claim:
    try:
        return Claim(row["stand"], row["slot"], row["repository"], row["ref"], row["round"], row["state"],
                     row["up"], row["down"], row["context"], row["at"])
    except (KeyError, TypeError) as error:
        raise StandsError(f"{FILE} holds a claim that cannot be read: {error!r}") from error


def _load(where: Path) -> dict:
    path = where / FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {"version": VERSION, "claims": [], "waiters": [], "notices": []}
    except OSError as error:
        raise StandsError(f"{path} cannot be read: {error}") from error
    try:
        data = json.loads(text)
    except ValueError as error:
        raise StandsError(f"{path} does not parse: {error}") from error
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or not all(isinstance(data.get(key), list) for key in ("claims", "waiters", "notices"))):
        raise StandsError(f"{path} is not a claims file of version {VERSION}")
    for row in data["claims"]:
        _claim(row)
    return data


def _save(where: Path, data: dict) -> None:
    descriptor, name = tempfile.mkstemp(prefix=FILE + ".", dir=where)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, where / FILE)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


@contextmanager
def _locked(where: Path):
    where.mkdir(parents=True, exist_ok=True)
    with open(where / LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def read(where: Path) -> list[Claim]:
    with _locked(where):
        return [_claim(row) for row in _load(where)["claims"]]


def _owned(row: dict, owner: Owner) -> bool:
    return (row["repository"], row["ref"], row["round"]) == tuple(owner)


def take(where: Path, wanted: dict[str, int], owner: Owner, context: dict[str, dict], now: float) -> list[Claim] | None:
    """One free slot (the lowest) of each wanted stand, all or nothing; the owner's own claims come back as they are."""
    with _locked(where):
        data = _load(where)
        rows = data["claims"]
        mine, fresh = [], []
        for stand, slots in wanted.items():
            own = [row for row in rows if row["stand"] == stand and _owned(row, owner)]
            if own:
                if any(row["state"] in ("stopping", "dirty") for row in own):
                    return None
                mine.extend(own)
                continue
            used = {row["slot"] for row in rows if row["stand"] == stand}
            slot = next((n for n in range(1, slots + 1) if n not in used), None)
            if slot is None:
                return None
            fresh.append({"stand": stand, "slot": slot, "repository": owner[0], "ref": owner[1], "round": owner[2],
                          "state": "starting", "up": None, "down": None, "context": dict(context.get(stand, {})),
                          "at": now})
        if fresh:
            rows.extend(fresh)
            _save(where, data)
        return [_claim(row) for row in mine + fresh]


def claims_of(where: Path, owner: Owner) -> list[Claim]:
    return [claim for claim in read(where) if (claim.repository, claim.ref, claim.round) == tuple(owner)]


def holder(where: Path, stand: str) -> str | None:
    return next((claim.ref for claim in read(where) if claim.stand == stand), None)


def _row(data: dict, stand: str, slot: int) -> dict | None:
    return next((row for row in data["claims"] if row["stand"] == stand and row["slot"] == slot), None)


def update(where: Path, stand: str, slot: int, *, owner: Owner | None = None, states: tuple[str, ...] | None = None, **fields) -> bool:
    with _locked(where):
        data = _load(where)
        row = _row(data, stand, slot)
        if row is None or (owner is not None and not _owned(row, owner)) or (states is not None and row['state'] not in states):
            return False
        unknown = set(fields) - set(row)
        if unknown:
            raise StandsError(f"a claim has no field {sorted(unknown)}")
        row.update(fields)
        _save(where, data)
        return True


def launch(where: Path, stand: str, slot: int, kind: str, start: Callable[[str], None]) -> str | None:
    """Under the lock: when the claim's state allows `kind`, a new handle is written on it and `start(handle)` is called."""
    if kind not in LAUNCH_STATE:
        raise StandsError(f"unknown launch kind {kind!r}")
    with _locked(where):
        data = _load(where)
        row = _row(data, stand, slot)
        if row is None or row["state"] != LAUNCH_STATE[kind]:
            return None
        handle = uuid.uuid4().hex
        start(handle)
        row[kind] = handle
        _save(where, data)
        return handle


def release(where: Path, stand: str, slot: int) -> None:
    with _locked(where):
        data = _load(where)
        rows = [row for row in data["claims"] if not (row["stand"] == stand and row["slot"] == slot)]
        if len(rows) != len(data["claims"]):
            data["claims"] = rows
            _save(where, data)


def add_waiter(where: Path, stand: str, repository: str, ref: str) -> None:
    with _locked(where):
        data = _load(where)
        waiter = {"stand": stand, "repository": repository, "ref": ref}
        if waiter not in data["waiters"]:
            data["waiters"].append(waiter)
            _save(where, data)


def take_waiters(where: Path, stand: str) -> list[tuple[str, str]]:
    with _locked(where):
        data = _load(where)
        taken = [(w["repository"], w["ref"]) for w in data["waiters"] if w["stand"] == stand]
        if taken:
            data["waiters"] = [w for w in data["waiters"] if w["stand"] != stand]
            _save(where, data)
        return taken
