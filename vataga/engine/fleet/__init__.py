"""Select the daemon's fleet implementation."""
from .solo import Solo

REGISTRY = {"solo": Solo}


def kind(loaded):
    return "solo"


def connect(loaded, state, machine_file):
    return REGISTRY[kind(loaded)](loaded, state, machine_file)
