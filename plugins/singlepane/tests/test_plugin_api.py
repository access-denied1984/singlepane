"""plugin_api.py with the gateway's web modules stubbed: the command it calls, the routes, the tick after a change."""
import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent.parent
DASHBOARD = ROOT / "plugins" / "singlepane" / "dashboard"


def load(which=None):
    """plugin_api.py as the gateway imports it; `which` stands for shutil.which (what is on PATH)."""
    class Router:
        routes = {}

        def get(self, path, **k): return self._add("GET", path)
        def post(self, path, **k): return self._add("POST", path)

        def _add(self, method, path):
            def keep(fn):
                self.routes[(method, path)] = fn
                return fn
            return keep

    async def run_in_threadpool(fn, *args, **kw):
        return fn(*args, **kw)

    stubs = {"fastapi": types.SimpleNamespace(APIRouter=Router, Body=lambda *a, **k: None),
             "starlette": types.ModuleType("starlette"),
             "starlette.concurrency": types.SimpleNamespace(run_in_threadpool=run_in_threadpool)}
    spec = importlib.util.spec_from_file_location("singlepane_api", DASHBOARD / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    patches = [mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, "path", list(sys.path))]
    if which is not None:
        patches.append(mock.patch("shutil.which", which))
    for p in patches:
        p.start()
    try:
        # under pytest `plugins/` is on sys.path and makes `singlepane` the plugin folder; the gateway has no such entry
        for name in [n for n in sys.modules if n == "singlepane" or n.startswith("singlepane.")]:
            del sys.modules[name]
        spec.loader.exec_module(module)
    finally:
        for p in reversed(patches):
            p.stop()
    return module


class Command(unittest.TestCase):
    def test_the_command_is_singlepane_whatever_is_on_path(self):
        for which in (lambda name: f"/bin/{name}", lambda name: "/bin/harness" if name == "harness" else None, lambda name: None):
            self.assertEqual(load(which).HARNESS, "singlepane")

    def test_the_old_command_is_not_a_name_of_the_plugin(self):
        core = importlib.util.spec_from_file_location("singlepane_core_names", DASHBOARD / "singlepane_core.py")
        module = importlib.util.module_from_spec(core)
        core.loader.exec_module(module)
        self.assertEqual(module.COMMAND, "singlepane")
        self.assertFalse(hasattr(module, "COMMANDS") or hasattr(module, "resolve_command"))

    def test_every_cache_and_job_uses_that_command(self):
        api = load(lambda name: "/bin/singlepane" if name == "singlepane" else None)
        self.assertEqual((api.cache.harness, api.limits.harness, api.publishing.harness), ("singlepane",) * 3)

    def test_tick_runs_board_done(self):
        api = load(lambda name: f"/bin/{name}")
        with mock.patch.object(api.subprocess, "Popen") as popen:
            api._tick_now()
        self.assertEqual(popen.call_args.args[0], ["singlepane", "hook", "board-done"])

    def test_the_publish_endpoint_returns_before_the_publish_finishes(self):
        import os, stat, tempfile, time
        api = load(lambda name: f"/bin/{name}")
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "slow"
            script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(1.5)\nprint('pushed')\n")
            script.chmod(script.stat().st_mode | stat.S_IEXEC)
            api.publishing.harness = str(script)
            started = time.monotonic()
            answer = asyncio.run(api.publish("nt-pr9"))
            took = time.monotonic() - started
            self.assertEqual((answer["state"], answer["ok"]), ("running", True))
            self.assertLess(took, 0.7)
            self.assertEqual(asyncio.run(api.publish_status("nt-pr9"))["state"], "running")
            for _ in range(100):
                if api.publishing.status("nt-pr9")["state"] != "running":
                    break
                time.sleep(0.05)
            self.assertEqual(api.publishing.status("nt-pr9")["state"], "done")

    def test_no_playbook_path_and_no_env_var_left(self):
        text = (DASHBOARD / "plugin_api.py").read_text() + (DASHBOARD / "singlepane_core.py").read_text()
        for bad in ("agent-playbook", "on-board-done", "AGENT_HARNESS_BIN", "AGENT_LIMITS_HARNESS", "os.environ.get"):
            self.assertNotIn(bad, text)


class Routes(unittest.TestCase):
    """Every route of the two old backends is here, plus the limits under /limits."""

    def test_the_routes(self):
        api = load(lambda name: None)
        self.assertEqual(set(api.router.routes), {
            ("GET", "/epics"), ("POST", "/refresh"), ("POST", "/publish/{run}"), ("GET", "/publish/{run}"),
            ("GET", "/queue"), ("GET", "/controls"), ("POST", "/controls"), ("POST", "/switch/{button}"),
            ("GET", "/tracker/{project}/{what}"), ("GET", "/mode"), ("POST", "/mode"),
            ("GET", "/limits"), ("POST", "/limits/refresh"), ("GET", "/history/{kind}/{project}/{ref}"),
            ("GET", "/discussion/{kind}/{project}/{ref}"), ("GET", "/page")})

    def test_epics_are_read_off_the_event_loop(self):
        source = (DASHBOARD / "plugin_api.py").read_text()
        self.assertNotIn("cache.snapshot(", source.replace("run_in_threadpool(cache.snapshot", ""))

    def test_queue_runs_tick_dry_run(self):
        api = load(lambda name: "/bin/singlepane")
        with mock.patch.object(api.core, "query", return_value=(True, {"queue": [{"ref": "a#1"}]})) as query:
            result = asyncio.run(api.router.routes[("GET", "/queue")]())
        self.assertEqual(query.call_args.args, ("singlepane", "tick", "--dry-run"))
        self.assertEqual(result, {"ok": True, "queue": [{"ref": "a#1"}]})

    def test_queue_failure_reports_an_empty_queue_and_the_error(self):
        api = load(lambda name: None)
        with mock.patch.object(api.core, "query", return_value=(False, "boom")):
            result = asyncio.run(api.queue())
        self.assertEqual(result, {"ok": False, "queue": [], "error": "boom"})

    def test_controls_and_mode_read_their_show_commands(self):
        api = load(lambda name: None)
        with mock.patch.object(api.core, "query", return_value=(True, {"x": 1})) as query:
            asyncio.run(api.get_controls())
            asyncio.run(api.mode())
        self.assertEqual([c.args for c in query.call_args_list],
                         [("singlepane", "controls", "show"), ("singlepane", "mode", "show")])

    def test_publish_refuses_a_run_that_is_not_a_pr_fix(self):
        api = load(lambda name: None)
        result = asyncio.run(api.publish("rm -rf"))
        self.assertEqual((result["ok"], result["state"]), (False, "failed"))
        self.assertEqual(asyncio.run(api.publish_status("nt-pr9"))["ok"], True)

    def test_publish_starts_the_job_and_returns(self):
        api = load(lambda name: None)
        with mock.patch.object(api.publishing, "start", return_value={"state": "running", "output": ""}) as start:
            result = asyncio.run(api.publish("nt-pr9"))
        start.assert_called_once_with("nt-pr9")
        self.assertEqual(result, {"state": "running", "output": "", "ok": True})

    def test_switch_runs_the_button_and_ticks(self):
        api = load(lambda name: None)
        with mock.patch.object(api, "_tick_now") as tick, \
                mock.patch.object(api.core, "command", return_value=(True, "done")) as cmd:
            result = asyncio.run(api.switch("stop"))
            self.assertEqual(cmd.call_args.args, ("singlepane", ["stop"], 180))
            tick.assert_called_once()
            self.assertEqual(result, {"ok": True, "output": "done"})
            tick.reset_mock()
            cmd.return_value = (False, "no")
            self.assertEqual(asyncio.run(api.switch("start")), {"ok": False, "error": "no"})
            tick.assert_not_called()
            self.assertFalse(asyncio.run(api.switch("rm"))["ok"])

    def test_tracker_lists_are_cached_and_fresh_reads_again(self):
        api = load(lambda name: None)
        with mock.patch.object(api.core, "query", return_value=(True, [{"name": "1"}])) as query:
            first = asyncio.run(api.tracker_list("acme-cc", "epics"))
            asyncio.run(api.tracker_list("acme-cc", "epics"))
            self.assertEqual(query.call_count, 1)
            asyncio.run(api.tracker_list("acme-cc", "epics", fresh=True))
            self.assertEqual(query.call_count, 2)
        self.assertEqual(first, {"ok": True, "items": [{"name": "1"}]})
        self.assertEqual(query.call_args.args, ("singlepane", "tracker", "epics", "acme-cc"))
        self.assertFalse(asyncio.run(api.tracker_list("x; rm", "epics"))["ok"])

    def test_limits_answer_with_the_command_name(self):
        api = load(lambda name: "/bin/singlepane")
        with mock.patch.object(api.limits, "snapshot", return_value={"pools": []}) as snap:
            self.assertEqual(asyncio.run(api.limits_status()), {"pools": [], "harness": "singlepane"})
            asyncio.run(api.limits_refresh())
        self.assertEqual([c.kwargs for c in snap.call_args_list], [{}, {"force": True}])

    def test_history_reads_one_page_with_the_read_only_command(self):
        api = load(lambda name: None)
        with mock.patch.object(api.core, "query", return_value=(True, {"ok": True, "events": []})) as query:
            result = asyncio.run(api.history("review", "acme-cc", "489", after="abc", limit=10, question="q:1"))
        self.assertEqual(query.call_args.args, ("singlepane", "history", "review", "acme-cc", "489", "--after=abc",
                                                "--limit=10", "--question=q:1"))
        self.assertEqual(result, {"ok": True, "events": []})

    def test_history_runs_nothing_for_a_malformed_subject_and_reports_a_failed_read(self):
        api = load(lambda name: None)
        with mock.patch.object(api.core, "query", return_value=(False, "boom")) as query:
            self.assertFalse(asyncio.run(api.history("rm", "acme-cc", "1"))["ok"])
            self.assertFalse(asyncio.run(api.history("task", "x; rm", "1"))["ok"])
            query.assert_not_called()
            self.assertEqual(asyncio.run(api.history("task", "acme-cc", "1")), {"ok": False, "error": "boom"})

    def test_history_is_a_get_route_and_no_history_route_writes(self):
        api = load(lambda name: None)
        self.assertEqual([m for m, p in api.router.routes if "history" in p], ["GET"])

    def test_discussion_asks_the_read_only_command_and_runs_nothing_for_a_malformed_subject(self):
        api = load(lambda name: None)
        draft = {"ok": True, "profile": "lead", "starter": "x"}
        with mock.patch.object(api.core, "query", return_value=(True, draft)) as query:
            self.assertEqual(asyncio.run(api.discussion("review", "acme-cc", "489")), draft)
            self.assertEqual(query.call_args.args, ("singlepane", "discussion", "review", "acme-cc", "489"))
            query.reset_mock()
            for bad in (("rm", "acme-cc", "1"), ("task", "x; rm", "1"), ("task", "acme-cc", "1a")):
                self.assertEqual(asyncio.run(api.discussion(*bad))["error"], "bad_request")
            query.assert_not_called()
        with mock.patch.object(api.core, "query", return_value=(False, "boom")):
            self.assertEqual(asyncio.run(api.discussion("task", "acme-cc", "1")), {"ok": False, "error": "boom"})

    def test_discussion_is_a_get_route_and_no_discussion_route_writes(self):
        api = load(lambda name: None)
        self.assertEqual([m for m, p in api.router.routes if "discussion" in p], ["GET"])

    def test_epics_and_refresh_answer_with_the_command_name(self):
        api = load(lambda name: None)
        with mock.patch.object(api.cache, "snapshot", return_value={"epics": []}) as snap:
            self.assertEqual(asyncio.run(api.epics()), {"epics": [], "harness": "singlepane"})
            asyncio.run(api.refresh())
        self.assertEqual([c.args for c in snap.call_args_list], [(), (True,)])


class HandlerCallsTick(unittest.TestCase):
    """POST /controls and POST /mode call ``_tick_now`` after a successful change, and not after a failed one."""

    def setUp(self):
        self.api = load(lambda name: None)

    def run_handler(self, handler, form, ok):
        with mock.patch.object(self.api, "_tick_now") as tick, \
                mock.patch.object(self.api.core, "command", return_value=(ok, "out")) as cmd, \
                mock.patch.object(self.api.core, "query", return_value=(True, {})):
            result = asyncio.run(handler(form))
        return tick, cmd, result

    def test_set_controls_ticks_on_success_only(self):
        tick, _, _ = self.run_handler(self.api.set_controls, {"jobs": {"tick": True}}, True)
        tick.assert_called_once()
        tick, _, result = self.run_handler(self.api.set_controls, {"jobs": {"tick": True}}, False)
        tick.assert_not_called()
        self.assertEqual(result, {"ok": False, "error": "out"})

    def test_set_mode_ticks_on_success_only(self):
        tick, _, _ = self.run_handler(self.api.set_mode, {"kind": "nonstop"}, True)
        tick.assert_called_once()
        tick, _, _ = self.run_handler(self.api.set_mode, {"kind": "nonstop"}, False)
        tick.assert_not_called()

    def test_a_project_change_reaches_the_command_and_an_unknown_key_runs_nothing(self):
        change = {"project": "a", "reset": ["approvals.open_pr"]}
        _, cmd, _ = self.run_handler(self.api.set_controls, change, True)
        args = cmd.call_args.args[1]
        self.assertEqual((args[:2], json.loads(args[2])), (["controls", "set"], change))
        _, cmd, result = self.run_handler(self.api.set_controls, {"project": "a", "other": 1}, True)
        self.assertFalse(result["ok"])
        cmd.assert_not_called()

    def test_a_malformed_mode_runs_nothing(self):
        tick, cmd, result = self.run_handler(self.api.set_mode, {"kind": "rm -rf"}, True)
        self.assertFalse(result["ok"])
        cmd.assert_not_called()
        tick.assert_not_called()


if __name__ == "__main__":
    unittest.main()


def fake_cli(directory, payload, code=0):
    """A `singlepane` on PATH that only answers `engine endpoint --json`."""
    import os
    import stat
    script = directory / "singlepane"
    script.write_text("#!/bin/sh\n[ \"$1 $2 $3\" = \"engine endpoint --json\" ] || exit 9\n"
                      f"echo '{json.dumps(payload)}'\nexit {code}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return directory


class PageUsesEndpoint(unittest.TestCase):
    def test_plugin_page_uses_endpoint(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "api.token").write_text("s3cret\n")
            bin_dir = fake_cli(tmp, {"api": "http://127.0.0.1:9555", "token_file": str(tmp / "api.token")})
            api = load(lambda name: None)
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
                result = asyncio.run(api.router.routes[("GET", "/page")]())
        self.assertEqual(result, {"url": "http://127.0.0.1:9555/#auth=s3cret"})
        self.assertNotIn("settings", vars(api))
        self.assertNotIn("engine_api", vars(api))

    def test_page_reports_the_cli_error(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = fake_cli(Path(tmp), {"error": "bad settings"}, 1)
            api = load(lambda name: None)
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
                result = asyncio.run(api.router.routes[("GET", "/page")]())
        self.assertEqual(result, {"url": None, "error": "bad settings"})

    def test_page_after_new_setting_key(self):
        """A plugin process started before `defaults.toml` gained a key: the CLI (a fresh process) answers, the plugin
        holds no settings schema of its own."""
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "api.token").write_text("t\n")
            api = load(lambda name: None)       # started now
            bin_dir = fake_cli(tmp, {"api": "http://127.0.0.1:1", "token_file": str(tmp / "api.token")})   # the key came later
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
                result = asyncio.run(api.router.routes[("GET", "/page")]())
        self.assertEqual(result, {"url": "http://127.0.0.1:1/#auth=t"})
