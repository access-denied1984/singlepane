"""vataga backend helpers (stdlib only): the command the plugin calls and where the engine's local API is.

Everything is a call of the product's command (`vataga`), so the plugin holds no state of its own.
"""
import json
import os
import subprocess
from pathlib import Path

COMMAND = "vataga"
LAUNCHER_ONLY = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX")


def _env():
    return {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}


def endpoint(harness):
    """`(api, token, answer_wait)` from `<harness> engine endpoint --json` and the token file it names; RuntimeError says why not.
    A fresh CLI process each time: the plugin holds no settings schema, so a key added by a merge does not break it."""
    try:
        done = subprocess.run([harness, "engine", "endpoint", "--json"], capture_output=True, text=True, env=_env(), timeout=10)
    except subprocess.TimeoutExpired:
        raise RuntimeError("engine endpoint timed out")
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"exit {done.returncode}")
    if done.returncode or "error" in data:
        raise RuntimeError(str(data.get("error", f"exit {done.returncode}")))
    try:
        return data["api"], Path(data["token_file"]).expanduser().read_text().strip(), data.get("answer_wait", 30)
    except (KeyError, OSError) as error:
        raise RuntimeError(f"endpoint: {error}")
