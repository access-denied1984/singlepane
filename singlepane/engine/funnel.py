"""The Tailscale Funnel that carries the public listener to the internet: the `tailscale` command lines and the daemon's
reconcile on start. `run` is any `run(argv) -> subprocess.CompletedProcess`; `execute` is the real one."""
import subprocess

ACTIONS = ("on", "off", "status")
TIMEOUT = 30        # seconds a `tailscale` command may take


def argv(action, loaded):
    port = loaded.value("funnel.port")
    if action == "on":
        return ["tailscale", "funnel", "--bg", f"--https={port}", f"http://127.0.0.1:{loaded.value('api.public_port')}"]
    if action == "off":
        return ["tailscale", "funnel", f"--https={port}", "off"]
    if action == "status":
        return ["tailscale", "funnel", "status"]
    raise ValueError(f"unknown funnel action {action!r}; known: {', '.join(ACTIONS)}")


def execute(command):
    return subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT)


def reconcile(loaded, run=execute):
    """Make the Funnel what `funnel.enabled` says: on, else off. Returns the result of `run`."""
    return run(argv("on" if loaded.value("funnel.enabled") else "off", loaded))
