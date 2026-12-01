"""The Python API projects import: `from singlepane.api import …`. Only these names are public; the modules behind
them may move.

`forgejo_transport`, `workflow_data`, `Issues`, `Refused`, `ClaimLost`, `Neighbours`, `Task`, `Workflow`,
`header_field` and `batch_delivery` serve a project's tracker command; `shell_command` (`PYTHON`,
`PYTHON_VALUE_OPTIONS`, `SHELLS`, `UNDER_XARGS`, `Refused`, `positional`, `walk_command`, `walk_text`) serves a
project's own command-gate hook.

`load_config(path=None)` reads the machine configuration (the machine file, with the shared settings of the config
repository below it) and returns the machine; `path` defaults to the machine file of this user. `build_tracker(project)`
returns the tracker client of one of that machine's projects (`machine.projects[name]`). Operator snippets use these two
instead of the modules behind them. `agent_harness.api` is the same module under the old name.
"""
from .adapters.forgejo import forgejo_transport, workflow_data
from .adapters.forgejo.forgejo_issues import Issues, Refused
from .adapters.forgejo.forgejo_relations import ClaimLost
from .adapters.forgejo.forgejo_workflow import Neighbours, Task, Workflow, header_field
from .client import shell_command
from .core import batch_delivery
from .ports import tracker as _tracker
from .settings import config as _config


def load_config(path=None):
    """The machine configuration at `path` (default: the user's machine file) as `settings.config.Machine`."""
    return _config.load(path)


def build_tracker(project):
    """The tracker client of `project` (a project of the loaded machine)."""
    return _tracker.build(project)


__all__ = ["forgejo_transport", "workflow_data", "Issues", "Refused", "ClaimLost", "Neighbours", "Task", "Workflow",
           "header_field", "batch_delivery", "shell_command", "load_config", "build_tracker"]
