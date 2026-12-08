"""Keeps the stacks of a timed-out test's other threads in an xdist worker. pytest-timeout writes them to the worker's
stdout, which xdist discards; here they go to stderr too, which the failure report carries."""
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
