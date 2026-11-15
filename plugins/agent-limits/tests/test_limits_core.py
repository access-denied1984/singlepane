#!/usr/bin/env python3
"""The backend's logic without FastAPI: harness calls, the cache, tones and short labels."""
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
import limits_core  # noqa: E402

POOLS = [{"pool": "claude-work", "five_hour": 17, "week": 64, "open": True, "reason": "ok",
          "five_hour_resets": "2026-11-15T21:39:00+00:00", "week_resets": "2026-11-15T21:00:00+00:00"},
         {"pool": "claude-personal", "five_hour": 72, "week": 10, "open": True, "reason": "ok",
          "five_hour_resets": None, "week_resets": None},
         {"pool": "codex", "five_hour": None, "week": None, "open": False, "reason": "unreadable: x",
          "five_hour_resets": None, "week_resets": None}]
EPICS = [{"id": "EC-2", "project": "ec", "phase": "WAITING_OWNER", "title": "Client", "current": "EC-7",
          "question": "Which?", "question_from": "orchestrator", "budget": None, "resets_at": None,
          "tasks": [{"id": "EC-6", "title": "A", "status": "accepted"}]}]


class Pure(unittest.TestCase):
    def test_tone(self):
        self.assertEqual([limits_core.tone(p) for p in POOLS], ["good", "warn", "bad"])
        self.assertEqual(limits_core.tone(dict(POOLS[0], week=90)), "warn")

    def test_label(self):
        self.assertEqual([limits_core.label(p["pool"]) for p in POOLS], ["W", "P", "C"])
        self.assertEqual(limits_core.label("api-spare"), "S")

    def test_payload(self):
        payload = limits_core.payload(POOLS, EPICS, updated_at=100.0, error=None, refreshing=False, now=160.0)
        self.assertEqual([(p["label"], p["tone"]) for p in payload["pools"]], [("W", "good"), ("P", "warn"), ("C", "bad")])
        self.assertEqual(payload["waiting_owner"], 1)
        self.assertEqual(payload["age_s"], 60)


class Cache(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="agent-limits-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.harness = self.dir / "harness"
        self.write_harness(POOLS, EPICS)

    def write_harness(self, pools, epics, fail=False):
        """A fake harness answering `status --json` and `epics --json` from files beside it."""
        (self.dir / "status.json").write_text(json.dumps(pools))
        (self.dir / "epics.json").write_text(json.dumps(epics))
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

    def test_refresh_reads_both_commands_without_the_launchers_python_path(self):
        os.environ["PYTHONPATH"] = "/launcher"
        self.addCleanup(os.environ.pop, "PYTHONPATH", None)
        cache = limits_core.Cache(str(self.harness))
        cache.refresh()
        self.assertEqual([p["pool"] for p in cache.pools], ["claude-work", "claude-personal", "codex"])
        self.assertEqual(cache.epics[0]["id"], "EC-2")
        self.assertIsNone(cache.error)

    def test_a_failed_refresh_keeps_the_last_data_and_reports(self):
        cache = limits_core.Cache(str(self.harness))
        cache.refresh()
        self.write_harness(POOLS, EPICS, fail=True)
        cache.refresh()
        self.assertEqual(len(cache.pools), 3)
        self.assertIn("broken", cache.error)

    def test_stale_data_refreshes_in_the_background_once(self):
        cache = limits_core.Cache(str(self.harness), pools_every=0.0)
        first = cache.snapshot()                      # nothing yet: a refresh starts
        self.assertTrue(first["refreshing"])
        for _ in range(100):
            if not cache.refreshing:
                break
            time.sleep(0.05)
        self.assertEqual(len(cache.snapshot()["pools"]), 3)


if __name__ == "__main__":
    unittest.main()
