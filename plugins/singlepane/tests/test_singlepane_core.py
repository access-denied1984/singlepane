#!/usr/bin/env python3
"""The epics, controls and mode half of the backend without FastAPI: the command call, the short cache, errors."""
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))
import singlepane_core as harness_core  # noqa: E402

EPICS = [{"id": "nt-pr9", "kind": "kanban", "phase": "WAITING_OWNER", "title": "Client", "question": "Which?",
          "question_from": "worker", "tasks": []},
         {"id": "nt-1537", "kind": "kanban", "phase": "RUNNING", "title": "B", "tasks": []}]


class Cache(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-harness-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.harness = self.dir / "harness"
        self.write_harness(EPICS)

    def write_harness(self, runs, fail=False):
        (self.dir / "kanban.json").write_text(json.dumps(list(runs)))
        (self.dir / "fail").write_text("1" if fail else "")
        self.harness.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
here = Path(__file__).parent
if "/launcher" in os.environ.get("PYTHONPATH", ""):
    sys.exit("PYTHONPATH leaked")
if (here / "fail").read_text():
    sys.exit("harness: broken")
print((here / (sys.argv[1] + ".json")).read_text())
""")
        self.harness.chmod(self.harness.stat().st_mode | stat.S_IEXEC)

    def test_snapshot_reads_runs_without_the_launchers_python_path_and_counts_waiting(self):
        os.environ["PYTHONPATH"] = "/launcher"
        self.addCleanup(os.environ.pop, "PYTHONPATH", None)
        snap = harness_core.EpicsCache(str(self.harness)).snapshot()
        self.assertEqual([e["id"] for e in snap["epics"]], ["nt-pr9", "nt-1537"])
        self.assertEqual((snap["waiting_owner"], snap["error"]), (1, None))

    def test_the_cache_holds_for_the_ttl_and_force_skips_it(self):
        cache = harness_core.EpicsCache(str(self.harness), ttl=60)
        self.assertEqual(len(cache.snapshot()["epics"]), 2)
        self.write_harness(EPICS[:1])
        self.assertEqual(len(cache.snapshot()["epics"]), 2)               # still cached
        self.assertEqual(len(cache.snapshot(force=True)["epics"]), 1)     # a card that cannot find its epic

    def test_a_failed_call_keeps_the_last_data_and_reports(self):
        cache = harness_core.EpicsCache(str(self.harness), ttl=0)
        cache.snapshot()
        self.write_harness(EPICS, fail=True)
        snap = cache.snapshot()
        self.assertEqual(len(snap["epics"]), 2)
        self.assertIn("broken", snap["error"])


class NeverBlocks(unittest.TestCase):
    """The gateway's event loop calls snapshot(): a slow harness must never hold it (a loop that misses three
    liveness probes gets the whole gateway killed, and every running worker with it)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-harness-slow-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.harness = self.dir / "harness"
        self.harness.write_text(f"""#!{sys.executable}
import sys, time
from pathlib import Path
time.sleep(float(Path(__file__).with_name("delay").read_text()))
print('[{{"id": "nt-1", "phase": "RUN", "tasks": []}}]')
""")
        self.harness.chmod(self.harness.stat().st_mode | stat.S_IEXEC)
        (self.dir / "delay").write_text("0")

    def test_a_refresh_under_way_does_not_hold_a_second_caller_who_has_data(self):
        import threading
        import time
        cache = harness_core.EpicsCache(str(self.harness), ttl=0)
        cache.snapshot()                                   # first data
        (self.dir / "delay").write_text("1.5")
        first = threading.Thread(target=cache.snapshot)
        first.start()
        time.sleep(0.3)                                    # the refresh is running
        started = time.monotonic()
        snap = cache.snapshot()
        self.assertLess(time.monotonic() - started, 0.5)   # answered from the last data, not queued behind it
        self.assertEqual([e["id"] for e in snap["epics"]], ["nt-1"])
        first.join()

    def test_the_endpoints_run_the_snapshot_off_the_event_loop(self):
        source = (Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py").read_text()
        self.assertNotIn("cache.snapshot(", source.replace("run_in_threadpool(cache.snapshot", ""))


class Publish(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-harness-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.harness = self.dir / "harness"

    def script(self, body):
        self.harness.write_text(f"#!{sys.executable}\nimport sys, time\n{body}\n")
        self.harness.chmod(self.harness.stat().st_mode | stat.S_IEXEC)

    def wait(self, jobs, run):
        for _ in range(100):
            state = jobs.status(run)
            if state["state"] != "running":
                return state
            time.sleep(0.05)
        self.fail("publish never finished")

    def test_start_returns_at_once_while_the_harness_keeps_running(self):
        self.script("time.sleep(1); print('pushed')")
        jobs = harness_core.Publish(str(self.harness))
        started = time.monotonic()
        self.assertEqual(jobs.start("nt-pr9")["state"], "running")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(jobs.status("nt-pr9")["state"], "running")
        done = self.wait(jobs, "nt-pr9")
        self.assertEqual((done["state"], done["output"]), ("done", "pushed"))

    def test_a_second_press_while_running_does_not_start_a_second_publish(self):
        self.script("time.sleep(0.5); open(sys.argv[0] + '.log', 'a').write('x')")
        jobs = harness_core.Publish(str(self.harness))
        jobs.start("nt-pr9")
        jobs.start("nt-pr9")
        self.wait(jobs, "nt-pr9")
        self.assertEqual(Path(str(self.harness) + ".log").read_text(), "x")

    def test_a_failed_publish_reports_its_output(self):
        self.script("print('boom'); sys.exit(3)")
        jobs = harness_core.Publish(str(self.harness))
        jobs.start("nt-pr9")
        done = self.wait(jobs, "nt-pr9")
        self.assertEqual((done["state"], done["output"]), ("failed", "boom"))

    def test_an_unknown_run_is_idle(self):
        self.assertEqual(harness_core.Publish("x").status("nt-pr1")["state"], "idle")


class ModeForm(unittest.TestCase):
    """The mode panel's form becomes `harness mode set` arguments; anything else is refused before a call."""

    def test_a_window_with_today(self):
        args = harness_core.mode_args({"kind": "window", "start": "14:00", "end": "19:00", "every_min": 90,
                                       "max_active": 2, "today": True})
        self.assertEqual(args, ["mode", "set", "window", "--max-active", "2", "--start", "14:00", "--end", "19:00",
                                "--every", "90", "--today"])

    def test_nonstop_and_pause_need_no_times(self):
        self.assertEqual(harness_core.mode_args({"kind": "pause", "max_active": 1}),
                         ["mode", "set", "pause", "--max-active", "1"])

    def test_unknown_or_malformed_values_are_refused(self):
        for bad in ({"kind": "rm -rf"}, {"kind": "window", "start": "14:00; x", "end": "19:00", "every_min": 90},
                    {"kind": "nonstop", "max_active": "2 --today"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                harness_core.mode_args(bad)


class Controls(unittest.TestCase):
    """The tab's buttons become harness arguments; anything else is refused before a call."""

    def test_switches_are_the_three_buttons(self):
        self.assertEqual(harness_core.switch_args("stop"), ["stop"])
        with self.assertRaises(ValueError):
            harness_core.switch_args("rm")

    def test_a_controls_change_is_one_json_argument_of_known_keys(self):
        args = harness_core.controls_args({"jobs": {"pr_fixes": False}})
        self.assertEqual(args[:2], ["controls", "set"])
        self.assertEqual(json.loads(args[2]), {"jobs": {"pr_fixes": False}})
        for bad in ({}, {"other": 1}, "x", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                harness_core.controls_args(bad)

    def test_project_capacity_controls_reach_cli(self):
        for change in ({'project': 'a', 'max_active': 1},
                       {'project': 'a', 'policy': {'priority': ['cards', 'pr_fixes']}},
                       {'project': 'a', 'reset': ['max_active', 'policy.priority']}):
            self.assertEqual(json.loads(harness_core.controls_args(change)[2]), change)

    def test_a_project_change_and_a_reset_pass_unchanged(self):
        for change in ({'project': 'a', 'approvals': {'open_pr': 'auto'}},
                       {'project': 'a', 'jobs': {'pr_fixes': False}},
                       {'project': 'a', 'reset': ['approvals.open_pr']}):
            args = harness_core.controls_args(change)
            self.assertEqual(args[:2], ['controls', 'set'])
            self.assertEqual(json.loads(args[2]), change)
        with self.assertRaises(ValueError):
            harness_core.controls_args({'project': 'a', 'unknown': 1})

    def test_the_picker_reads_epics_or_cards_of_a_named_project(self):
        self.assertEqual(harness_core.tracker_args("acme-cc", "epics"), ["tracker", "epics", "acme-cc"])
        for project, what in (("x; rm", "epics"), ("acme-cc", "labels")):
            with self.subTest(project=project, what=what), self.assertRaises(ValueError):
                harness_core.tracker_args(project, what)

    def test_history_args_are_a_read_only_command_with_every_value_checked(self):
        args = harness_core.history_args("review", "acme-cc", "489", after="abc-_9", limit="25", question="harness:post_review:489@aa")
        self.assertEqual(args, ["history", "review", "acme-cc", "489", "--after=abc-_9", "--limit=25",
                                "--question=harness:post_review:489@aa"])
        self.assertEqual(harness_core.history_args("task", "acme-cc", "7"), ["history", "task", "acme-cc", "7"])
        for bad in (("rm", "acme-cc", "1"), ("task", "x; rm", "1"), ("task", "acme-cc", "1a"),
                    ("task", "acme-cc", "-1"), ("task", "acme-cc", "1", "a b"), ("task", "acme-cc", "1", None, "0"),
                    ("task", "acme-cc", "1", None, "x"), ("task", "acme-cc", "1", None, None, "x" * 400),
                    ("task", "acme-cc", "1", None, None, "a\nb")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                harness_core.history_args(*bad)

    def test_discussion_args_are_a_read_only_command_with_every_value_checked(self):
        self.assertEqual(harness_core.discussion_args("review", "acme-cc", "489"), ["discussion", "review", "acme-cc", "489"])
        for bad in (("rm", "acme-cc", "1"), ("task", "x; rm", "1"), ("task", "acme-cc", "1a"), ("task", "acme-cc", "-1")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                harness_core.discussion_args(*bad)


if __name__ == "__main__":
    unittest.main()
