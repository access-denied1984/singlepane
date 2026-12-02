"""The names the product answers to: the command that runs it and the machine directory it reads."""
import os
import sys
from pathlib import Path

COMMANDS = ("singlepane",)             # console scripts and hook command names
REPLACED_COMMANDS = ("harness",)       # the command's old name: hook lines that name it are replaced, never written
ENV_PROG = "SINGLEPANE_PROG"           # set by a wrapper that runs `python -m singlepane` on behalf of a command name


def invoked(argv0=None, environ=None):
    """The command name that runs this process: the console script's name, else the wrapper's `SINGLEPANE_PROG`, else
    `singlepane` (`python -m singlepane`)."""
    argv0 = sys.argv[0] if argv0 is None else argv0
    environ = os.environ if environ is None else environ
    name = Path(argv0).name if argv0 else ""
    if name in COMMANDS:
        return name
    return environ.get(ENV_PROG) if environ.get(ENV_PROG) in COMMANDS else COMMANDS[0]
