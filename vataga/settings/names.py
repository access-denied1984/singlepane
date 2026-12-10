"""The names the product answers to: the command that runs it and the machine directory it reads."""
import os
import sys
from pathlib import Path

from ..core import legacy

COMMANDS = ("vataga",)             # console scripts and hook command names
REPLACED_COMMANDS = ("harness", "singlepane")       # the command's old name: hook lines that name it are replaced, never written
ENV_PROG = "VATAGA_PROG"           # set by a wrapper that runs `python -m vataga` on behalf of a command name


def invoked(argv0=None, environ=None):
    """The command name that runs this process: the console script's name, else the wrapper's `VATAGA_PROG`, else
    `vataga` (`python -m vataga`)."""
    argv0 = sys.argv[0] if argv0 is None else argv0
    environ = os.environ if environ is None else environ
    name = Path(argv0).name if argv0 else ""
    if name in COMMANDS:
        return name
    return prog if (prog := legacy.get(environ, ENV_PROG)) in COMMANDS else COMMANDS[0]
