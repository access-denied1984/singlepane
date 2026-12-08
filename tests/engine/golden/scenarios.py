"""The scenario player: a scenario is a list of moves played against the fakes of `world.py`, and its journal is what the engine wrote."""
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from singlepane.engine import inbox, run
from singlepane.engine.journal import Journal
from tests.engine.golden import world as fakes

PREFIX = "scenario-"
UUID = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![0-9a-f])")
FOLDER = re.compile(r"\S*" + PREFIX + r"\w{8}")


@dataclass(frozen=True)
class Move:
    kind: str               # "step" (arg: how many, default 1) | "world" (arg: a function of the fake world) | "answer" (arg: (option, text))
    arg: object = None      # | "crash" (arg: where, a `crash` of the world) | "settings" (arg: a toml text)


@dataclass(frozen=True)
class Scenario:
    name: str
    workflow: str
    moves: tuple


@dataclass(frozen=True)
class Played:
    entries: list
    world: object


def run_moves(scenario, step=run.step):
    with tempfile.TemporaryDirectory(prefix=PREFIX) as folder:
        fake = fakes.build(Path(folder))
        for move in scenario.moves:
            apply(fake, move, step)
        return Played(Journal(fakes.REPOSITORY, fakes.NUMBER, Path(folder) / "state").read(), fake.world)


def apply(fake, move, step):
    engine, world = fake.engine, fake.world
    if move.kind == "step":
        for _ in range(move.arg or 1):
            step(engine, fakes.TASK)
    elif move.kind == "world":
        move.arg(world)
    elif move.kind == "answer":
        option, text = move.arg
        inbox.record(engine, fakes.TASK, option, text)
    elif move.kind == "crash":
        world.crash = move.arg
        try:
            step(engine, fakes.TASK)
        except fakes.Crash:
            pass
        else:
            raise AssertionError(f"the engine did not die at {move.arg!r}")
        finally:
            world.crash = None
    elif move.kind == "settings":
        engine.loaded = fakes.load(fake.tmp, move.arg)
    else:
        raise ValueError(f"not a move: {move.kind!r}")


def play(scenario, step=run.step):
    """The journal entries of the scenario played with `step` (`run.step` or the scheme engine's), `at` kept."""
    return run_moves(scenario, step).entries


def normalise(entries):
    """The entries with what differs from run to run replaced by placeholders: handles (numbered in order of appearance), sessions, uuid-looking values,
    the time and the scratch folder of the run."""
    handles = {}

    def clean(key, value):
        if key == "at":
            return "<at>"
        if key == "session" and isinstance(value, str):
            return "<session>"
        if key == "handle" and isinstance(value, str):
            return handles.setdefault(value, f"<handle {len(handles) + 1}>")
        if isinstance(value, dict):
            return {k: clean(k, v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(None, v) for v in value]
        if isinstance(value, str):
            return FOLDER.sub("<folder>", UUID.sub("<uuid>", value))
        return value
    return [clean(None, entry) for entry in entries]
