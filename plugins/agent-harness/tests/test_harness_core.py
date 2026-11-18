#!/usr/bin/env python3
"""The backend's logic without FastAPI: the harness call, the short cache, errors."""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))
import harness_core  # noqa: E402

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
if "PYTHONPATH" in os.environ:
    sys.exit("PYTHONPATH leaked")
if (here / "fail").read_text():
    sys.exit("harness: broken")
print((here / (sys.argv[1] + ".json")).read_text())
""")
        self.harness.chmod(self.harness.stat().st_mode | stat.S_IEXEC)

    def test_snapshot_reads_runs_without_the_launchers_python_path_and_counts_waiting(self):
        os.environ["PYTHONPATH"] = "/launcher"
        self.addCleanup(os.environ.pop, "PYTHONPATH", None)
        snap = harness_core.Cache(str(self.harness)).snapshot()
        self.assertEqual([e["id"] for e in snap["epics"]], ["nt-pr9", "nt-1537"])
        self.assertEqual((snap["waiting_owner"], snap["error"]), (1, None))

    def test_the_cache_holds_for_the_ttl_and_force_skips_it(self):
        cache = harness_core.Cache(str(self.harness), ttl=60)
        self.assertEqual(len(cache.snapshot()["epics"]), 2)
        self.write_harness(EPICS[:1])
        self.assertEqual(len(cache.snapshot()["epics"]), 2)               # still cached
        self.assertEqual(len(cache.snapshot(force=True)["epics"]), 1)     # a card that cannot find its epic

    def test_a_failed_call_keeps_the_last_data_and_reports(self):
        cache = harness_core.Cache(str(self.harness), ttl=0)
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
        cache = harness_core.Cache(str(self.harness), ttl=0)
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


if __name__ == "__main__":
    unittest.main()
