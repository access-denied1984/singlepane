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
DASHBOARD = ROOT / "plugins" / "vataga" / "dashboard"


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
    spec = importlib.util.spec_from_file_location("vataga_api", DASHBOARD / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    patches = [mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, "path", list(sys.path))]
    if which is not None:
        patches.append(mock.patch("shutil.which", which))
    for p in patches:
        p.start()
    try:
        # under pytest `plugins/` is on sys.path and makes `vataga` the plugin folder; the gateway has no such entry
        for name in [n for n in sys.modules if n == "vataga" or n.startswith("vataga.")]:
            del sys.modules[name]
        spec.loader.exec_module(module)
    finally:
        for p in reversed(patches):
            p.stop()
    return module


class Command(unittest.TestCase):
    def test_the_command_is_vataga_whatever_is_on_path(self):
        for which in (lambda name: f"/bin/{name}", lambda name: "/bin/harness" if name == "harness" else None, lambda name: None):
            self.assertEqual(load(which).HARNESS, "vataga")

    def test_the_old_command_is_not_a_name_of_the_plugin(self):
        core = importlib.util.spec_from_file_location("vataga_core_names", DASHBOARD / "vataga_core.py")
        module = importlib.util.module_from_spec(core)
        core.loader.exec_module(module)
        self.assertEqual(module.COMMAND, "vataga")
        self.assertFalse(hasattr(module, "COMMANDS") or hasattr(module, "resolve_command"))

    def test_the_only_route_is_the_engine_page(self):
        self.assertEqual(sorted(load(lambda name: None).router.routes), [("GET", "/page")])


def fake_cli(directory, payload, code=0):
    """A `vataga` on PATH that only answers `engine endpoint --json`."""
    import stat
    script = directory / "vataga"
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
