#!/usr/bin/env python3
"""The Forgejo tracker client against a recording HTTP server."""
import importlib
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.ports import tracker  # noqa: E402

REQUESTS = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        REQUESTS.append((self.command, self.path, self.headers.get("Authorization"), body))

    def do_GET(self):
        self.record()
        if self.path == "/api/v1/repos/anon/ec/issues/7":
            self.reply(200, {"number": 7, "title": "Median", "body": "card", "state": "open",
                             "updated_at": "2026-11-15T10:00:00Z", "user": {"login": "anon"}})
        else:
            self.reply(404, {"message": "not found"})

    def do_POST(self):
        self.record()
        self.reply(201, {"id": 1, "number": 12})

    def do_PATCH(self):
        self.record()
        self.reply(201, {"number": 7, "state": "closed"})


class Forgejo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        REQUESTS.clear()
        self.client = forgejo_client.Forgejo.from_remote(f"{self.base}/anon/ec.git", token="t0k")

    def test_api_url_from_the_git_remote(self):
        for remote in ("https://h:3000/anon/ec.git", "https://h:3000/anon/ec", "https://h:3000/anon/ec/"):
            self.assertEqual(forgejo_client.Forgejo.from_remote(remote, token="x").api, "https://h:3000/api/v1/repos/anon/ec")

    def test_issue(self):
        issue = self.client.issue(7)
        self.assertEqual({k: issue[k] for k in ("number", "title", "body", "state", "updated_at")},
                         {"number": 7, "title": "Median", "body": "card", "state": "open",
                          "updated_at": "2026-11-15T10:00:00Z"})
        self.assertEqual(REQUESTS[0][2], "token t0k")

    def test_comment_and_close(self):
        self.client.comment(7, "Accepted.")
        self.client.close(7)
        self.assertEqual(REQUESTS, [("POST", "/api/v1/repos/anon/ec/issues/7/comments", "token t0k",
                                     {"body": "Accepted."}),
                                    ("PATCH", "/api/v1/repos/anon/ec/issues/7", "token t0k", {"state": "closed"})])

    def test_create_and_edit(self):
        self.assertEqual(self.client.create("Median", "card"), 12)
        self.client.edit(12, "new card")
        self.assertEqual(REQUESTS, [("POST", "/api/v1/repos/anon/ec/issues", "token t0k", {"title": "Median", "body": "card"}),
                                    ("PATCH", "/api/v1/repos/anon/ec/issues/12", "token t0k", {"body": "new card"})])

    def test_errors_carry_the_status(self):
        with self.assertRaises(tracker.TrackerError) as caught:
            self.client.issue(8)
        self.assertIn("404", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class Registry(unittest.TestCase):
    def test_a_tracker_module_registers_a_new_tracker_by_name(self):
        import tempfile
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "mytracker.py"
            module.write_text("from singlepane.ports import tracker\n\n@tracker.register('mine')\n"
                              "def build(project):\n    return ('mine', project.name)\n")
            self.addCleanup(tracker.FACTORIES.pop, "mine", None)
            tracker.load_plugins([module])
            self.assertEqual(tracker.build(SimpleNamespace(name="p", tracker="mine")), ("mine", "p"))

    def test_an_unknown_tracker_names_the_known_ones(self):
        from types import SimpleNamespace
        with self.assertRaises(tracker.TrackerError) as error:
            tracker.build(SimpleNamespace(name="p", tracker="nope"))
        self.assertIn("forgejo", str(error.exception))
        self.assertIn("acmetrack", str(error.exception))



CLONE = Path(__file__).resolve().parent.parent
PLUGIN_FOLDER = CLONE / "extras" / "singlepane-acmetrack"
MARKED = "from singlepane.ports import tracker\n\n@tracker.register('acmetrack')\ndef build(project):\n    return ('{where}', project.name)\n"


class TransitionalAcmetrack(unittest.TestCase):
    """The built-in entry `acmetrack` loads the package `singlepane_acmetrack` (removed by HAR.60)."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.path, self.modules, self.factories = list(sys.path), set(sys.modules), dict(tracker.FACTORIES)
        self.addCleanup(self.restore)
        tracker.FACTORIES.pop("acmetrack", None)
        for name in [n for n in sys.modules if n == "singlepane_acmetrack" or n.startswith("singlepane_acmetrack.")]:
            del sys.modules[name]
        # the plugin folder is not importable: a run with PYTHONPATH or the extras conftest must not hide the fallback
        sys.path[:] = [entry for entry in sys.path if not (Path(entry or ".").resolve() / "singlepane_acmetrack").is_dir()]

    def restore(self):
        import shutil
        sys.path[:] = self.path
        for name in set(sys.modules) - self.modules:
            del sys.modules[name]
        tracker.FACTORIES.clear()
        tracker.FACTORIES.update(self.factories)
        shutil.rmtree(self.dir, ignore_errors=True)

    def project(self):
        from types import SimpleNamespace
        key = self.dir / "api-key"
        key.write_text("test-key-not-printed\n")
        return SimpleNamespace(name="p", tracker="acmetrack", token_file=str(key), project_id="p1", api=None, repo="/r")

    def test_a_acmetrack_project_with_no_trackers_builds_from_the_extras_folder_of_this_clone(self):
        with self.assertRaises(ImportError):
            importlib.import_module("singlepane_acmetrack")
        client = tracker.build(self.project())
        self.assertEqual(type(client).__module__, "singlepane_acmetrack.client")
        self.assertEqual(Path(sys.modules["singlepane_acmetrack"].__file__).parent, PLUGIN_FOLDER / "singlepane_acmetrack")

    def test_a_plugin_the_machine_file_lists_takes_precedence(self):
        package = self.dir / "elsewhere" / "singlepane_acmetrack"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(MARKED.format(where="listed"))
        tracker.load_plugins([package])
        self.assertEqual(tracker.build(self.project()), ("listed", "p"))
        self.assertNotIn(str(PLUGIN_FOLDER), sys.path)

    def test_an_importable_package_is_used_before_the_folder_of_the_clone(self):
        package = self.dir / "installed" / "singlepane_acmetrack"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(MARKED.format(where="installed"))
        sys.path.insert(0, str(package.parent))
        self.assertEqual(tracker.build(self.project()), ("installed", "p"))

    def test_a_listed_plugin_wins_after_the_fallback_already_loaded_the_package(self):
        self.assertEqual(type(tracker.build(self.project())).__module__, "singlepane_acmetrack.client")
        package = self.dir / "elsewhere" / "singlepane_acmetrack"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(MARKED.format(where="listed"))
        tracker.load_plugins([package])
        self.assertEqual(tracker.build(self.project()), ("listed", "p"))

    def test_a_listed_plugin_wins_after_an_importable_package_was_loaded(self):
        installed = self.dir / "installed" / "singlepane_acmetrack"
        installed.mkdir(parents=True)
        (installed / "__init__.py").write_text(MARKED.format(where="installed"))
        sys.path.insert(0, str(installed.parent))
        self.assertEqual(tracker.build(self.project()), ("installed", "p"))
        package = self.dir / "elsewhere" / "singlepane_acmetrack"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(MARKED.format(where="listed"))
        tracker.load_plugins([package])
        self.assertEqual(tracker.build(self.project()), ("listed", "p"))

    def test_a_missing_package_is_a_tracker_error_naming_it(self):
        from unittest import mock
        with mock.patch.dict(tracker.BUNDLED, {"acmetrack": self.dir / "nothing"}), self.assertRaises(tracker.TrackerError) as error:
            tracker.build(self.project())
        self.assertIn("singlepane_acmetrack", str(error.exception))


REGISTERING = "from singlepane.ports import tracker\n\n@tracker.register({name!r})\ndef build(project):\n    return ({name!r}, project.name)\n"


class Plugins(unittest.TestCase):
    """An entry of `trackers = [...]`: a `.py` file, a package directory or a dotted module name."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.path, self.modules = list(sys.path), set(sys.modules)
        self.addCleanup(self.restore)

    def restore(self):
        import shutil
        sys.path[:] = self.path
        for name in set(sys.modules) - self.modules:
            del sys.modules[name]
        shutil.rmtree(self.dir, ignore_errors=True)

    def built(self, name):
        from types import SimpleNamespace
        self.addCleanup(tracker.FACTORIES.pop, name, None)
        return tracker.build(SimpleNamespace(name="p", tracker=name))

    def test_a_dotted_module_name_is_imported(self):
        (self.dir / "acme_dotted.py").write_text(REGISTERING.format(name="dotted"))
        sys.path.insert(0, str(self.dir))
        tracker.load_plugins(["acme_dotted"])
        self.assertEqual(self.built("dotted"), ("dotted", "p"))

    def test_a_package_directory_is_imported_by_its_folder_name_from_its_parent(self):
        package = self.dir / "acme_package"
        package.mkdir()
        (package / "__init__.py").write_text(REGISTERING.format(name="packaged"))
        tracker.load_plugins([package])
        self.assertEqual(self.built("packaged"), ("packaged", "p"))
        self.assertIn(str(self.dir.resolve()), sys.path)
        self.assertIn("acme_package", sys.modules)

    def test_a_py_file_is_loaded_as_before(self):
        (self.dir / "mine.py").write_text(REGISTERING.format(name="filed"))
        tracker.load_plugins([str(self.dir / "mine.py")])
        self.assertEqual(self.built("filed"), ("filed", "p"))

    def test_anything_else_raises_a_tracker_error_naming_the_entry(self):
        (self.dir / "bare").mkdir()
        (self.dir / "notes.txt").write_text("x")
        for entry in (str(self.dir / "bare"), str(self.dir / "notes.txt"), str(self.dir / "gone.py"),
                      "no_such_module_here", "two words", "a/b"):
            with self.subTest(entry=entry), self.assertRaises(tracker.TrackerError) as error:
                tracker.load_plugins([entry])
            self.assertIn(entry, str(error.exception))
