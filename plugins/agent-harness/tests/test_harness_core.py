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

EPICS = [{"id": "EC-2", "phase": "WAITING_OWNER", "title": "Client", "current": "EC-7", "question": "Which?",
          "question_from": "orchestrator", "tasks": [{"id": "EC-6", "title": "A", "status": "accepted"}]},
         {"id": "EC-3", "phase": "RUN", "title": "B", "tasks": []}]


class Cache(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-harness-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.harness = self.dir / "harness"
        self.write_harness(EPICS)

    def write_harness(self, epics, fail=False, runs=()):
        (self.dir / "epics.json").write_text(json.dumps(epics))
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

    def test_snapshot_reads_epics_without_the_launchers_python_path_and_counts_waiting(self):
        os.environ["PYTHONPATH"] = "/launcher"
        self.addCleanup(os.environ.pop, "PYTHONPATH", None)
        snap = harness_core.Cache(str(self.harness)).snapshot()
        self.assertEqual([e["id"] for e in snap["epics"]], ["EC-2", "EC-3"])
        self.assertEqual((snap["waiting_owner"], snap["error"]), (1, None))

    def test_kanban_runs_come_before_the_old_epics(self):
        self.write_harness(EPICS, runs=[{"id": "nt-pr9", "kind": "kanban", "phase": "WAITING_OWNER", "tasks": []}])
        snap = harness_core.Cache(str(self.harness)).snapshot()
        self.assertEqual([e["id"] for e in snap["epics"]], ["nt-pr9", "EC-2", "EC-3"])
        self.assertEqual(snap["waiting_owner"], 2)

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


if __name__ == "__main__":
    unittest.main()
