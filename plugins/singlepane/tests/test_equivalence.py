"""The old plugins and singlepane give the same data for the same command output.

One fake command answers every call from a file beside it; the old backends (agent-harness, agent-limits) and the
new one are driven through it and their answers compared field by field.
"""
import asyncio
import importlib.util
import json
import stat
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

PLUGINS = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PLUGINS / "singlepane" / "dashboard"))
import singlepane_core as new  # noqa: E402


def load_module(path, name):
    """A dashboard module of an old plugin under a private name (the old ones are all called `*_core`)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


old_harness = load_module(PLUGINS / "agent-harness" / "dashboard" / "harness_core.py", "old_harness_core")
old_limits = load_module(PLUGINS / "agent-limits" / "dashboard" / "limits_core.py", "old_limits_core")

EPICS = [{"id": "nt-pr9", "kind": "kanban", "phase": "WAITING_OWNER", "title": "Client", "question": "Which?",
          "question_from": "worker", "tasks": []},
         {"id": "nt-1537", "kind": "kanban", "phase": "RUNNING", "title": "B", "tasks": []}]
POOLS = [{"pool": "claude-work", "five_hour": 17, "week": 64, "open": True, "reason": "ok",
          "five_hour_resets": "2026-11-15T21:39:00+00:00", "week_resets": "2026-11-15T21:00:00+00:00"},
         {"pool": "claude-personal", "five_hour": 72, "week": 10, "open": True, "reason": "ok",
          "five_hour_resets": None, "week_resets": None},
         {"pool": "codex", "five_hour": None, "week": None, "open": False, "reason": "unreadable: x",
          "five_hour_resets": None, "week_resets": None}]
CONTROLS = {"ok": True, "projects": ["a"], "queue": []}


class Fake(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="singlepane-eq-"))
        self.addCleanup(__import__("shutil").rmtree, self.dir, ignore_errors=True)
        self.command = self.dir / "cmd"
        for name, data in (("kanban", EPICS), ("status", POOLS), ("controls", CONTROLS), ("mode", {"ok": True}),
                           ("tick", {"queue": []}), ("tracker", [{"name": "1"}])):
            (self.dir / f"{name}.json").write_text(json.dumps(data))
        self.command.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
here = Path(__file__).parent
print((here / (sys.argv[1] + ".json")).read_text())
""")
        self.command.chmod(self.command.stat().st_mode | stat.S_IEXEC)
        self.cmd = str(self.command)


class SameEpics(Fake):
    def test_snapshot_is_the_same_apart_from_the_clock(self):
        a, b = old_harness.Cache(self.cmd, ttl=0).snapshot(), new.EpicsCache(self.cmd, ttl=0).snapshot()
        self.assertEqual({**a, "age_s": 0}, {**b, "age_s": 0})
        self.assertEqual([e["id"] for e in b["epics"]], ["nt-pr9", "nt-1537"])

    def test_the_payload_of_the_same_runs_is_the_same(self):
        self.assertEqual(old_harness.payload(EPICS, 100.0, None, now=130.0), new.epics_payload(EPICS, 100.0, None, now=130.0))
        self.assertEqual(old_harness.payload(None, None, "x"), new.epics_payload(None, None, "x"))

    def test_a_failed_call_reports_the_same_error_text(self):
        (self.dir / "kanban.json").unlink()
        a, b = old_harness.Cache(self.cmd, ttl=0).snapshot(), new.EpicsCache(self.cmd, ttl=0).snapshot()
        self.assertEqual((a["epics"], a["waiting_owner"]), (b["epics"], b["waiting_owner"]))
        self.assertTrue(a["error"].startswith("kanban list: ") and b["error"].startswith("kanban list: "))

    def test_query_and_act_answer_the_same(self):
        self.assertEqual(old_harness.query(self.cmd, "controls", "show"), new.query(self.cmd, "controls", "show"))
        self.assertEqual(old_harness.query(self.cmd, "nothing"), new.query(self.cmd, "nothing"))
        self.assertEqual(old_harness.act(self.cmd, "mode"), new.act(self.cmd, "mode"))
        self.assertEqual(old_harness.command(self.cmd, ["mode"]), new.command(self.cmd, ["mode"]))


class SameArguments(unittest.TestCase):
    """The buttons and forms become the same command lines."""

    def test_mode_forms(self):
        forms = [{"kind": "window", "start": "14:00", "end": "19:00", "every_min": 90, "max_active": 2, "today": True},
                 {"kind": "pause", "max_active": 1}, {"kind": "nonstop"}, {"kind": "rm -rf"},
                 {"kind": "window", "start": "14:00; x", "end": "19:00", "every_min": 90},
                 {"kind": "nonstop", "max_active": "2 --today"}, {"kind": "window", "start": "9:00", "end": "19:00", "every_min": 1}]
        for form in forms:
            with self.subTest(form=form):
                self.assertEqual(self.outcome(old_harness.mode_args, form), self.outcome(new.mode_args, form))

    def test_switches_controls_and_tracker_lists(self):
        for button in ("stop", "stop-all", "start", "rm", None):
            self.assertEqual(self.outcome(old_harness.switch_args, button), self.outcome(new.switch_args, button))
        for change in ({"jobs": {"pr_fixes": False}}, {}, {"other": 1}, "x", None, {"project": "a", "reset": ["max_active"]},
                       {"project": "a", "policy": {"priority": ["cards", "pr_fixes"]}}, {"skip": [{"project": "a", "number": 9}]}):
            self.assertEqual(self.outcome(old_harness.controls_args, change), self.outcome(new.controls_args, change))
        for project, what in (("acme-cc", "epics"), ("acme-cc", "cards"), ("x; rm", "epics"), ("acme-cc", "labels"), (None, "cards")):
            self.assertEqual(self.outcome(old_harness.tracker_args, project, what), self.outcome(new.tracker_args, project, what))

    @staticmethod
    def outcome(fn, *args):
        try:
            return ("ok", fn(*args))
        except ValueError as error:
            return ("refused", str(error))

    def test_the_constants_the_buttons_rely_on(self):
        for name in ("MODE_KINDS", "SWITCHES", "CONTROL_KEYS"):
            self.assertEqual(getattr(old_harness, name), getattr(new, name))
        self.assertEqual(old_harness.PROJECT.pattern, new.PROJECT.pattern)
        self.assertEqual(old_harness.CLOCK.pattern, new.CLOCK.pattern)


class SameLimits(Fake):
    def test_tones_and_labels_of_every_pool(self):
        for pool in POOLS + [dict(POOLS[0], week=90), {"pool": "api-spare", "open": True}]:
            self.assertEqual((old_limits.tone(pool), old_limits.label(pool["pool"])), (new.tone(pool), new.label(pool["pool"])))
        self.assertEqual((old_limits.WARN_FIVE_HOUR, old_limits.WARN_WEEK, old_limits.LABELS),
                         (new.WARN_FIVE_HOUR, new.WARN_WEEK, new.LABELS))

    def test_payload(self):
        for args in ((POOLS, 100.0, None, False, 160.0), (None, None, "status: x", True, 5.0)):
            self.assertEqual(old_limits.payload(*args[:4], now=args[4]), new.limits_payload(*args[:4], now=args[4]))

    def test_refresh_reads_the_same_pools_and_the_snapshot_agrees(self):
        a, b = old_limits.Cache(self.cmd, pools_every=0.0), new.LimitsCache(self.cmd, pools_every=0.0)
        a.refresh(), b.refresh()
        a.pools_every = b.pools_every = 1e9  # both are fresh now: a snapshot starts no background refresh
        self.assertEqual((a.pools, a.error), (b.pools, b.error))
        self.assertEqual((a.refreshing, b.refreshing), (False, False))
        self.assertEqual({**a.snapshot(), "age_s": 0}, {**b.snapshot(), "age_s": 0})
        self.assertEqual((a.refreshing, b.refreshing), (False, False))

    def test_a_failed_refresh_keeps_the_last_data_in_both(self):
        a, b = old_limits.Cache(self.cmd), new.LimitsCache(self.cmd)
        a.refresh(), b.refresh()
        (self.dir / "status.json").unlink()
        a.refresh(), b.refresh()
        self.assertEqual(a.pools, b.pools)
        self.assertTrue(a.error.startswith("status: ") and b.error.startswith("status: "))


class SameRoutes(Fake):
    """The old plugins' routes and singlepane's answer the same for the same command output."""

    @staticmethod
    def load(plugin_dir, module_name, which=None):
        class Router:
            routes = {}

            def get(self, path, **k): return self._add(path)
            def post(self, path, **k): return self._add(path)

            def _add(self, path):
                def keep(fn):
                    self.routes.setdefault(fn.__name__, fn)
                    return fn
                return keep

        async def run_in_threadpool(fn, *args, **kw):
            return fn(*args, **kw)

        stubs = {"fastapi": types.SimpleNamespace(APIRouter=Router, Body=lambda *a, **k: None),
                 "starlette": types.ModuleType("starlette"),
                 "starlette.concurrency": types.SimpleNamespace(run_in_threadpool=run_in_threadpool)}
        folder = PLUGINS / plugin_dir / "dashboard"
        spec = importlib.util.spec_from_file_location(module_name, folder / "plugin_api.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, "path", list(sys.path)):
            if which:
                with mock.patch("shutil.which", which):
                    spec.loader.exec_module(module)
            else:
                spec.loader.exec_module(module)
        return module

    def setUp(self):
        super().setUp()
        self.old_h = self.load("agent-harness", "old_h_api")
        self.old_l = self.load("agent-limits", "old_l_api")
        self.new = self.load("singlepane", "new_api", which=lambda name: None)
        for module in (self.old_h, self.old_l, self.new):
            module.HARNESS = self.cmd
        for module in (self.old_h, self.old_l):
            module.cache = type(module.cache)(self.cmd, **({"ttl": 0} if module is self.old_h else {"pools_every": 0.0}))
        self.old_h.publishing = old_harness.Publish(self.cmd)
        self.new.cache, self.new.limits = new.EpicsCache(self.cmd, ttl=0), new.LimitsCache(self.cmd, pools_every=0.0)
        self.new.publishing = new.Publish(self.cmd)

    def drop_clock(self, answer):
        return {k: v for k, v in answer.items() if k not in ("age_s", "harness")}

    def test_epics(self):
        a = asyncio.run(self.old_h.epics())
        b = asyncio.run(self.new.epics())
        self.assertEqual(self.drop_clock(a), self.drop_clock(b))

    def test_queue_controls_and_mode(self):
        for name, args in (("queue", ()), ("get_controls", ()), ("mode", ())):
            with self.subTest(route=name):
                self.assertEqual(asyncio.run(getattr(self.old_h, name)(*args)), asyncio.run(getattr(self.new, name)(*args)))

    def test_tracker_lists(self):
        for what in ("epics", "cards", "labels"):
            with self.subTest(what=what):
                self.old_h._picker.clear(), self.new._picker.clear()
                self.assertEqual(asyncio.run(self.old_h.tracker_list("acme-cc", what)),
                                 asyncio.run(self.new.tracker_list("acme-cc", what)))

    def test_refusals_of_publish_switch_controls_and_mode(self):
        cases = ((("publish", "rm -rf"), {}), (("switch", "rm"), {}), (("set_controls", {"other": 1}), {}),
                 (("set_mode", {"kind": "rm -rf"}), {}))
        for (name, arg), _ in cases:
            with self.subTest(route=name):
                self.assertEqual(asyncio.run(getattr(self.old_h, name)(arg)), asyncio.run(getattr(self.new, name)(arg)))

    def test_limits_window_data_under_the_new_route_equals_the_old_status_route(self):
        old = asyncio.run(self.old_l.status())
        new_answer = asyncio.run(self.new.limits_status())
        self.assertEqual(sorted(old), sorted(new_answer))
        for _ in range(100):
            if not (self.old_l.cache.refreshing or self.new.limits.refreshing):
                break
            time.sleep(0.05)
        old, new_answer = asyncio.run(self.old_l.status()), asyncio.run(self.new.limits_status())
        self.assertEqual(self.drop_clock(old) | {"refreshing": 0}, self.drop_clock(new_answer) | {"refreshing": 0})
        self.assertEqual([p["label"] for p in new_answer["pools"]], ["W", "P", "C"])


if __name__ == "__main__":
    unittest.main()
