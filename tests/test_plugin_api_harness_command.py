"""The plugins call the ``harness`` command (from PATH), not a path inside a playbook checkout."""
import asyncio
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(plugin):
    """plugin_api.py of a plugin with the gateway's web modules stubbed (not installed here).

    Provides a working async run_in_threadpool that calls the function directly
    (no thread pool), so handlers can be called with asyncio.run().
    """
    class Router:
        def get(self, *a, **k): return lambda f: f
        post = get

    async def run_in_threadpool(fn, *args, **kw):
        """Direct-call stub: no thread pool, returns the function result."""
        return fn(*args, **kw)

    stubs = {"fastapi": types.SimpleNamespace(APIRouter=Router, Body=lambda *a, **k: None),
             "starlette": types.ModuleType("starlette"),
             "starlette.concurrency": types.SimpleNamespace(run_in_threadpool=run_in_threadpool)}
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
    """POST /controls and POST /mode call ``_tick_now`` after a successful change.

    Behavioural tests: patch ``_tick_now``, call the async handler with
    ``asyncio.run``, assert it was called.  ``run_in_threadpool`` is provided
    by the loader stub (calls the function directly).
    """

    def test_set_controls_calls_tick_now(self):
        """POST /controls calls _tick_now on success."""
        api = load("agent-harness")
        with mock.patch.object(api, "_tick_now") as tick_mock, \
                mock.patch.object(api.harness_core, "command") as cmd_mock, \
                mock.patch.object(api.harness_core, "query") as query_mock:
            cmd_mock.return_value = (True, "ok")
            query_mock.return_value = (True, {"controls": {}})
            asyncio.run(api.set_controls({"jobs": {"tick": True}}))
            tick_mock.assert_called_once()

    def test_set_controls_no_tick_on_failure(self):
        """POST /controls does not call _tick_now when the command fails."""
        api = load("agent-harness")
        with mock.patch.object(api, "_tick_now") as tick_mock, \
                mock.patch.object(api.harness_core, "command") as cmd_mock:
            cmd_mock.return_value = (False, "error")
            asyncio.run(api.set_controls({"jobs": {"tick": True}}))
            tick_mock.assert_not_called()

    def test_set_controls_passes_project_and_reset_to_the_command(self):
        """POST /controls with project and reset runs `controls set` with that change; an unknown key runs nothing."""
        api = load("agent-harness")
        change = {"project": "a", "reset": ["approvals.open_pr"]}
        with mock.patch.object(api, "_tick_now"), \
                mock.patch.object(api.harness_core, "command") as cmd_mock, \
                mock.patch.object(api.harness_core, "query") as query_mock:
            cmd_mock.return_value = (True, "ok")
            query_mock.return_value = (True, {})
            asyncio.run(api.set_controls(change))
            args = cmd_mock.call_args.args[1]
            self.assertEqual(args[:2], ["controls", "set"])
            self.assertEqual(__import__("json").loads(args[2]), change)
            cmd_mock.reset_mock()
            result = asyncio.run(api.set_controls({"project": "a", "other": 1}))
            self.assertFalse(result["ok"])
            cmd_mock.assert_not_called()

    def test_set_mode_calls_tick_now(self):
        """POST /mode calls _tick_now on success."""
        api = load("agent-harness")
        with mock.patch.object(api, "_tick_now") as tick_mock, \
                mock.patch.object(api.harness_core, "command") as cmd_mock, \
                mock.patch.object(api.harness_core, "query") as query_mock:
            cmd_mock.return_value = (True, "ok")
            query_mock.return_value = (True, {"mode": {"kind": "nonstop"}})
            asyncio.run(api.set_mode({"kind": "nonstop"}))
            tick_mock.assert_called_once()

    def test_set_mode_no_tick_on_failure(self):
        """POST /mode does not call _tick_now when the command fails."""
        api = load("agent-harness")
        with mock.patch.object(api, "_tick_now") as tick_mock, \
                mock.patch.object(api.harness_core, "command") as cmd_mock:
            cmd_mock.return_value = (False, "error")
            asyncio.run(api.set_mode({"kind": "nonstop"}))
            tick_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
