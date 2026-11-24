"""The plugins call the `harness` command (from PATH), not a path inside a playbook checkout."""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(plugin, env):
    """plugin_api.py of a plugin with the gateway's web modules stubbed (they are not installed here)."""
    class Router:
        def get(self, *a, **k): return lambda f: f
        post = get
    stubs = {"fastapi": types.SimpleNamespace(APIRouter=Router, Body=lambda *a, **k: None),
             "starlette": types.ModuleType("starlette"),
             "starlette.concurrency": types.SimpleNamespace(run_in_threadpool=None)}
    folder = ROOT / "plugins" / plugin / "dashboard"
    spec = importlib.util.spec_from_file_location(f"{plugin}_api", folder / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs), mock.patch.dict("os.environ", env, clear=False), \
            mock.patch.object(sys, "path", list(sys.path)):
        for name in ("AGENT_HARNESS_BIN", "AGENT_LIMITS_HARNESS"):
            if name not in env:
                __import__("os").environ.pop(name, None)
        spec.loader.exec_module(module)
    return module


class DefaultCommand(unittest.TestCase):
    def test_agent_harness_default_is_the_command(self):
        self.assertEqual(load("agent-harness", {}).HARNESS, "harness")

    def test_agent_limits_default_is_the_command(self):
        self.assertEqual(load("agent-limits", {}).HARNESS, "harness")

    def test_env_overrides(self):
        self.assertEqual(load("agent-harness", {"AGENT_HARNESS_BIN": "/x/h"}).HARNESS, "/x/h")
        self.assertEqual(load("agent-limits", {"AGENT_LIMITS_HARNESS": "/y/h"}).HARNESS, "/y/h")

    def test_tick_runs_the_harness_command(self):
        api = load("agent-harness", {"AGENT_HARNESS_BIN": "/x/h"})
        with mock.patch.object(api.subprocess, "Popen") as popen:
            api._tick_now()
        self.assertEqual(popen.call_args.args[0], ["/x/h", "tick"])

    def test_no_playbook_path_left(self):
        for plugin in ("agent-harness", "agent-limits"):
            text = (ROOT / "plugins" / plugin / "dashboard" / "plugin_api.py").read_text()
            self.assertNotIn("agent-playbook", text)
            self.assertNotIn("on-board-done", text)


if __name__ == "__main__":
    unittest.main()
