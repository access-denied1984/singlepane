"""The plugin's files: the manifest names, the install link, and what the desktop half calls."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
PLUGIN = ROOT / "plugins" / "singlepane"


class Manifests(unittest.TestCase):
    def test_plugin_yaml_names_singlepane(self):
        text = (PLUGIN / "plugin.yaml").read_text()
        self.assertRegex(text, r"(?m)^name: singlepane$")
        self.assertRegex(text, r"(?m)^manifest_version: 2$")

    def test_one_dashboard_and_one_desktop_entry(self):
        manifest = json.loads((PLUGIN / "dashboard" / "manifest.json").read_text())
        self.assertEqual((manifest["name"], manifest["api"]), ("singlepane", "plugin_api.py"))
        self.assertTrue((PLUGIN / "dashboard" / manifest["api"]).is_file())
        self.assertEqual([p.name for p in (PLUGIN / "desktop").iterdir()], ["plugin.js"])
        self.assertEqual([p.name for p in PLUGIN.iterdir() if p.is_dir() and p.name in ("dashboard", "desktop")].sort(), None)

    def test_register_hook_adds_the_telegram_tap_handler_only(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("singlepane_plugin", PLUGIN / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        seen = []
        self.assertIsNone(module.register(type("Ctx", (), {"register_telegram_handler": lambda self, factory: seen.append(factory)})()))
        self.assertEqual(seen, [module.taps_factory])


LINK = """
import sys
from pathlib import Path
from unittest import mock
from singlepane import cli
hermes, profiles, plugins = (Path(a) for a in sys.argv[1:4])
with mock.patch.multiple("singlepane.cli", HERMES_PLUGINS=hermes, HERMES_PROFILES=profiles):
    sys.exit(cli.link_plugins(str(plugins)))
"""


class Install(unittest.TestCase):
    """`install` links every directory of plugins/; run in a process of its own, so that this folder's own
    `singlepane` package (the plugin, which pytest imports while collecting) does not stand in for the product."""

    def link(self, tmp, plugins=ROOT / "plugins"):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        return subprocess.run([sys.executable, "-c", LINK, str(tmp / "plugins"), str(tmp / "profiles"), str(plugins)],
                              env=env, capture_output=True, text=True, cwd=tmp, timeout=60)

    def test_install_links_singlepane_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            hermes, profiles = tmp / "plugins", tmp / "profiles"
            (profiles / "p").mkdir(parents=True)
            hermes.mkdir()
            done = self.link(tmp)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((hermes / "singlepane").resolve(), (ROOT / "plugins" / "singlepane").resolve())
            self.assertEqual((profiles / "p" / "plugins" / "singlepane").resolve(), (ROOT / "plugins" / "singlepane").resolve())
            self.assertEqual(sorted(p.name for p in hermes.iterdir()), ["singlepane"])
            self.assertTrue((hermes / "singlepane" / "plugin.yaml").is_file())
            self.assertIn("linked: singlepane", done.stdout)

    def test_install_twice_leaves_the_same_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "plugins").mkdir()
            self.assertEqual(self.link(tmp).returncode, 0)
            self.assertEqual(self.link(tmp).returncode, 0)
            self.assertTrue((tmp / "plugins" / "singlepane").is_symlink())
            self.assertEqual(sorted(p.name for p in (tmp / "plugins").iterdir()), ["singlepane"])

    def test_the_default_plugins_dir_of_install_is_the_clones_plugins(self):
        code = "from singlepane import cli; print(cli.PLUGINS_DIR)"
        done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(ROOT)},
                              capture_output=True, text=True, cwd=ROOT, timeout=60)
        self.assertEqual(Path(done.stdout.strip()).resolve(), (ROOT / "plugins").resolve(), done.stderr)
        self.assertTrue((ROOT / "plugins" / "singlepane" / "plugin.yaml").is_file())


class DesktopCallsBackend(unittest.TestCase):
    """Every path the window asks the backend for is a route of plugin_api.py."""

    def test_rest_paths_are_routes(self):
        js = (PLUGIN / "desktop" / "plugin.js").read_text()
        api = (PLUGIN / "dashboard" / "plugin_api.py").read_text()
        routes = {(m, re.sub(r"\{\w+\}", "*", p)) for m, p in re.findall(r'@router\.(get|post)\("([^"]+)"', api)}
        called = set()
        for call in re.findall(r"rest\(([^)]*?)\)(?=[\s;,.}]|$)", js):
            path = re.match(r"\s*[`']([^`']+)[`']", call)
            if not path:
                continue
            method = "post" if "POST" in call else "get"
            called.add((method, re.sub(r"\$\{[^}]+\}", "*", path.group(1)).split("?")[0]))
        self.assertTrue(called)
        self.assertEqual(called - routes, set())
        for want in (("get", "/limits"), ("post", "/limits/refresh"), ("get", "/epics"), ("post", "/refresh"),
                     ("post", "/publish/*"), ("get", "/publish/*"), ("get", "/mode"), ("post", "/mode"),
                     ("get", "/controls"), ("post", "/controls"), ("post", "/switch/*"), ("get", "/queue"),
                     ("get", "/tracker/*/*")):
            self.assertIn(want, called)

    def test_the_window_names_no_old_plugin(self):
        js = (PLUGIN / "desktop" / "plugin.js").read_text()
        self.assertNotIn("agent-harness", js)
        self.assertNotIn("agent-limits", js)


if __name__ == "__main__":
    unittest.main()
