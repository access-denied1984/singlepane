"""Keeps the stacks of a timed-out test in an xdist worker. pytest-timeout (method `thread`) writes them to the worker's
stdout, which xdist discards, and ends the process; here they go to stderr too, which reaches the console."""
import os
import sys

import pytest_timeout
from _pytest._io import TerminalWriter

_dump_stacks = pytest_timeout.dump_stacks


def dump_stacks(terminal):
    _dump_stacks(terminal)
    if os.environ.get("PYTEST_XDIST_WORKER"):
        _dump_stacks(TerminalWriter(sys.__stderr__))
        sys.__stderr__.flush()


pytest_timeout.dump_stacks = dump_stacks
