"""The plugins call the `harness` command (from PATH), not a path inside a playbook checkout."""
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(plugin):
    """plugin_api.py of a plugin with the gateway's web modules stubbed (not installed here)."""
    class Router:
        def get(self, *a, **k): return lambda f: f
        post = get
    stubs = {"fastapi": types.SimpleNamespace(APIRouter=Router, Body=lambda *a, **k: None),
             "starlette": types.ModuleType("starlette"),
             "starlette.concurrency": types.SimpleNamespace(run_in_threadpool=None)}
    folder = ROOT / "plugins" / plugin / "dashboard"
    spec = __import__("importlib").util.spec_from_file_location(f"{plugin}_api", folder / "plugin_api.py")
    module = __import__("importlib").util.module_from_spec(spec)
    with mock.patch.dict(__import__("sys").modules, stubs), \
            mock.patch.object(__import__("sys"), "path", list(__import__("sys").path)):
        spec.loader.exec_module(module)
    return module


class DefaultCommand(unittest.TestCase):
    def test_agent_harness_default_is_the_command(self):
        self.assertEqual(load("agent-harness").HARNESS, "harness")

    def test_agent_limits_default_is_the_command(self):
        self.assertEqual(load("agent-limits").HARNESS, "harness")

    def test_tick_runs_board_done(self):
        api = load("agent-harness")
        with mock.patch.object(api.subprocess, "Popen") as popen:
            api._tick_now()
        self.assertEqual(popen.call_args.args[0], ["harness", "hook", "board-done"])

    def test_no_playbook_path_left(self):
        for plugin in ("agent-harness", "agent-limits"):
            text = (ROOT / "plugins" / plugin / "dashboard" / "plugin_api.py").read_text()
            self.assertNotIn("agent-playbook", text)
            self.assertNotIn("on-board-done", text)
            self.assertNotIn("AGENT_HARNESS_BIN", text)
            self.assertNotIn("AGENT_LIMITS_HARNESS", text)

    def test_no_env_var_fallback(self):
        """Both plugins use HARNESS = \"harness\", not os.environ.get(...)."""
        for plugin in ("agent-harness", "agent-limits"):
            text = (ROOT / "plugins" / plugin / "dashboard" / "plugin_api.py").read_text()
            self.assertNotIn("os.environ.get", text)


class HandlerCallsTick(unittest.TestCase):
    """POST /controls and POST /mode call ``_tick_now`` after a successful change."""

    def test_set_controls_calls_tick_now(self):
        """POST /controls calls _tick_now on success."""
        api = load("agent-harness")
        import inspect
        source = inspect.getsource(api.set_controls)
        self.assertIn("_tick_now()", source)
        lines = source.split("\n")
        tick_idx = None
        cmd_idx = None
        for i, line in enumerate(lines):
            if "_tick_now()" in line:
                tick_idx = i
            if "harness_core.command" in line:
                cmd_idx = i
        self.assertIsNotNone(tick_idx, "_tick_now() not found in set_controls")
        self.assertIsNotNone(cmd_idx, "command call not found in set_controls")
        self.assertGreater(tick_idx, cmd_idx, "_tick_now() must come after the command")

    def test_set_mode_calls_tick_now(self):
        """POST /mode calls _tick_now on success."""
        api = load("agent-harness")
        import inspect
        source = inspect.getsource(api.set_mode)
        self.assertIn("_tick_now()", source)
        lines = source.split("\n")
        tick_idx = None
        cmd_idx = None
        for i, line in enumerate(lines):
            if "_tick_now()" in line:
                tick_idx = i
            if "harness_core.command" in line:
                cmd_idx = i
        self.assertIsNotNone(tick_idx, "_tick_now() not found in set_mode")
        self.assertIsNotNone(cmd_idx, "command call not found in set_mode")
        self.assertGreater(tick_idx, cmd_idx, "_tick_now() must come after the command")


if __name__ == "__main__":
    unittest.main()
