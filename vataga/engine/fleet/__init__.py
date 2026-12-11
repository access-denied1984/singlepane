"""Select the daemon's fleet implementation."""
from .runner import Runner
from .solo import Solo

REGISTRY = {"solo": Solo, "runner": Runner}


def kind(loaded):
    return "runner" if loaded.value("hub.url") else "solo"


def connect(loaded, state, machine_file):
    return REGISTRY[kind(loaded)](loaded, state, machine_file)
