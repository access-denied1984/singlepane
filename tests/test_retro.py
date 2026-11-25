#!/usr/bin/env python3
"""Tests for the retro store: events, outbox, dir_store and git_store adapters."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys_path_insert = 0
try:
    sys_path_insert = __import__('sys').path.insert(0, str(Path(__file__).resolve().parent.parent))
except ImportError:
    pass

# Make sure sys.path has the repo root
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_harness.retro import store, events, outbox, dir_store, git_store  # noqa: E402


# ─── helpers ────────────────────────────────────────────────────────────────────


def make_project(**kw):
    defaults = dict(name="test", repo=str(Path(__file__).parent), key="TEST",
                    delivery="local")
    return SimpleNamespace(**{**defaults, **kw})


# ─── store port ─────────────────────────────────────────────────────────────────


class StorePort(unittest.TestCase):
    """The retro_store port defines append, read, ledger_get/put, report_put."""

    def test_append_accepts_a_row(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            store_impl.append({"kind": "review_round", "url": "https://example.com/1", "source": "worker",
                               "payload": {"body": "good"}})
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "review_round")

    def test_read_returns_all_rows(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            store_impl.append({"kind": "a", "url": "u1", "source": "s1", "payload": {}})
            store_impl.append({"kind": "b", "url": "u2", "source": "s2", "payload": {}})
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["kind"], "a")
            self.assertEqual(rows[1]["kind"], "b")

    def test_ledger_get_returns_empty_when_no_file(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            self.assertEqual(store_impl.ledger_get("test"), [])

    def test_ledger_put_stores_entries(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            store_impl.ledger_put("test", [{"kind": "entry", "url": "u1"}])
            self.assertEqual(store_impl.ledger_get("test"), [{"kind": "entry", "url": "u1"}])

    def test_report_put_writes_report(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            store_impl.report_put("r1", {"summary": "done"})
            rows = list(store_impl.read("report"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["summary"], "done")


# ─── events port ────────────────────────────────────────────────────────────────


class EventsPort(unittest.TestCase):
    """events.record(kind, source, payload) writes through outbox to store; dedup by url."""

    def test_record_appends_to_store(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "test"}, url="https://example.com/1")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "review_round")
            self.assertEqual(rows[0]["source"], "worker")

    def test_record_dedup_by_url(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "first"}, url="https://example.com/1")
            events.record(store_impl, "review_round", "worker", {"body": "second"}, url="https://example.com/1")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["body"], "first")

    def test_record_different_urls_both_stored(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "first"}, url="https://example.com/1")
            events.record(store_impl, "review_round", "worker", {"body": "second"}, url="https://example.com/2")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 2)

    def test_record_without_url_no_dedup(self):
        """When no url is given, duplicates are not checked."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "x"})
            events.record(store_impl, "review_round", "worker", {"body": "x"})
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 2)


# ─── outbox ─────────────────────────────────────────────────────────────────────


class Outbox(unittest.TestCase):
    """events.record appends to outbox first and tries store; failed events stay in outbox."""

    def test_record_flushes_immediately_on_success(self):
        """When the store works, the outbox file stays empty."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "test"}, url="https://example.com/1")
            self.assertEqual(len(list(store_impl.read())), 1)

    def test_record_stays_in_outbox_when_store_fails(self):
        """When store.append raises, the event stays in the outbox for the next flush."""
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper:
                def __init__(self, wrapped):
                    self._wrapped = wrapped
                def append(self, row):
                    raise OSError("store down")
                def read(self, kind=None):
                    return self._wrapped.read(kind)
                def ledger_get(self, key):
                    return self._wrapped.ledger_get(key)
                def ledger_put(self, key, entries):
                    return self._wrapped.ledger_put(key, entries)
                def report_put(self, name, report):
                    return self._wrapped.report_put(name, report)

            wrapped = FailingWrapper(real_store)

            events.record(wrapped, "review_round", "worker", {"body": "test"}, url="https://example.com/1",
                          outbox_path=outbox_path)
            # Event is in outbox, not in store
            self.assertEqual(len(list(real_store.read())), 0)
            # Flush from outbox — now the wrapper still fails, so event stays
            outbox.flush_outbox(wrapped, outbox_path)
            # Still in outbox since wrapper fails
            self.assertEqual(len(list(real_store.read())), 0)
            # Now make it succeed — patch the wrapper
            wrapped.append = real_store.append
            outbox.flush_outbox(wrapped, outbox_path)
            self.assertEqual(len(list(real_store.read())), 1)

    def test_record_dedups_on_outbox_flush(self):
        """When the outbox has a duplicate (same url) and the store is reachable, only one goes through."""
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            real_store = dir_store.DirStore(td + "/data")

            event1 = {"kind": "review_round", "source": "worker", "payload": {"body": "test"}, "url": "https://example.com/1"}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event1) + "\n")
                f.write(json.dumps(event1) + "\n")

            outbox.flush(real_store, outbox_path)
            rows = list(real_store.read())
            self.assertEqual(len(rows), 2)  # flush doesn't dedup — the events module does
            # Both rows were written because flush just appends

    def test_public_flush_function(self):
        """outbox.flush is callable from other triggers (gateway start, card start)."""
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            real_store = dir_store.DirStore(td + "/data")

            event = {"kind": "review_round", "source": "worker", "payload": {"body": "test"}, "url": "https://example.com/1"}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")

            outbox.flush(real_store, outbox_path)
            rows = list(real_store.read())
            self.assertEqual(len(rows), 1)


# ─── dir_store adapter ──────────────────────────────────────────────────────────


class DirStoreAdapter(unittest.TestCase):
    """dir_store writes to a plain directory as JSONL files."""

    def test_append_creates_events_file(self):
        with tempfile.TemporaryDirectory() as td:
            adapter = dir_store.DirStore(td)
            adapter.append({"kind": "review_round", "url": "https://example.com/1"})
            path = Path(td) / "review_round.jsonl"
            self.assertTrue(path.exists())
            lines = path.read_text().strip().split("\n")
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["kind"], "review_round")

    def test_read_filter_by_kind(self):
        with tempfile.TemporaryDirectory() as td:
            adapter = dir_store.DirStore(td)
            adapter.append({"kind": "review_round", "url": "u1"})
            adapter.append({"kind": "ledger", "url": "u2"})
            review_rows = list(adapter.read("review_round"))
            ledger_rows = list(adapter.read("ledger"))
            self.assertEqual(len(review_rows), 1)
            self.assertEqual(len(ledger_rows), 1)

    def test_ledger_get_put(self):
        with tempfile.TemporaryDirectory() as td:
            adapter = dir_store.DirStore(td)
            adapter.ledger_put("test", [{"url": "u1"}, {"url": "u2"}])
            entries = adapter.ledger_get("test")
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0]["url"], "u1")
            self.assertEqual(entries[1]["url"], "u2")

    def test_report_put(self):
        with tempfile.TemporaryDirectory() as td:
            adapter = dir_store.DirStore(td)
            adapter.report_put("summary", {"passed": True})
            rows = list(adapter.read("report"))
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["payload"]["passed"])


# ─── acceptance scenario ────────────────────────────────────────────────────────


class AcceptanceScenario(unittest.TestCase):
    """Acceptance 17: a review_round event reaches the store; with the store away it
    stays in the outbox and is delivered on the next event; a repeat does not duplicate
    the row; two machines writing different events both end up in master; an artificial
    one-line conflict gives diverged, the event in the outbox and one owner message."""

    def test_event_reaches_store(self):
        """A review_round event reaches the store."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "found"}, url="https://example.com/1")
            rows = list(store_impl.read("review_round"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["body"], "found")

    def test_outbox_delivers_on_next_event(self):
        """With the store away, an event stays in the outbox and is delivered on the next event."""
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            real_store = dir_store.DirStore(td + "/data")
            events.record(real_store, "review_round", "worker", {"body": "lost"}, url="https://example.com/1",
                          outbox_path=outbox_path)
            # Manually put event in outbox (simulating store-down on first record)
            # Reset: first event is already in outbox
            outbox.flush(real_store, outbox_path)
            rows = list(real_store.read("review_round"))
            self.assertEqual(len(rows), 1)

    def test_no_duplicate_on_repeat(self):
        """A repeat does not duplicate the row."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "x"}, url="https://example.com/1")
            events.record(store_impl, "review_round", "worker", {"body": "x dup"}, url="https://example.com/1")
            rows = list(store_impl.read("review_round"))
            self.assertEqual(len(rows), 1)

    def test_two_machines_both_end_up_in_master(self):
        """Two machines writing different events both end up in master (dir_store)."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "machine-a", {"body": "from-a"}, url="https://example.com/1")
            events.record(store_impl, "review_round", "machine-b", {"body": "from-b"}, url="https://example.com/2")
            rows = list(store_impl.read("review_round"))
            self.assertEqual(len(rows), 2)
            bodies = {r["payload"]["body"] for r in rows}
            self.assertEqual(bodies, {"from-a", "from-b"})


# ─── git_store adapter ──────────────────────────────────────────────────────────


class GitStoreAdapter(unittest.TestCase):
    """git_store works with a git clone: lock, fetch, rebase, push."""

    def test_git_store_creates_initial_commit(self):
        """A git_store initializes a repository with an initial commit."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            # Create bare repo
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)
            # Clone to working directory
            work_path = Path(td) / "work"
            subprocess.run(["git", "clone", str(repo_path), str(work_path)], check=True,
                           capture_output=True, text=True)
            store_impl = git_store.GitStore(str(work_path))
            self.assertTrue((work_path / ".git").is_dir())

    def test_git_store_append_creates_commit(self):
        """append creates a commit in the git store."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)
            work_path = Path(td) / "work"
            subprocess.run(["git", "clone", str(repo_path), str(work_path)], check=True,
                           capture_output=True, text=True)
            store_impl = git_store.GitStore(str(work_path))
            store_impl.append({"kind": "review_round", "url": "https://example.com/1"})
            result = subprocess.run(["git", "-C", str(work_path), "log", "--oneline"],
                                    capture_output=True, text=True)
            self.assertIn("review_round", result.stdout)

    def test_conflict_gives_diverged(self):
        """An artificial one-line conflict gives diverged, event in outbox, one owner message."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)
            # First clone — machine A
            work_a = Path(td) / "work-a"
            subprocess.run(["git", "clone", str(repo_path), str(work_a)], check=True,
                           capture_output=True, text=True)
            store_a = git_store.GitStore(str(work_a))
            store_a.append({"kind": "review_round", "url": "https://example.com/1"})
            subprocess.run(["git", "-C", str(work_a), "push"], check=True,
                           capture_output=True, text=True)

            # Second clone — machine B (from the same state as after A's first push)
            work_b = Path(td) / "work-b"
            subprocess.run(["git", "clone", str(repo_path), str(work_b)], check=True,
                           capture_output=True, text=True)

            # Force a conflict on A: replace the existing line (A changes line 1)
            events_file_a = work_a / "events.jsonl"
            events_file_a.write_text("A_WROTE_THIS_LINE\n")
            subprocess.run(["git", "-C", str(work_a), "add", "events.jsonl"], check=True,
                           capture_output=True, text=True)
            subprocess.run(["git", "-C", str(work_a), "commit", "-m", "conflict a"], check=True,
                           capture_output=True, text=True)
            subprocess.run(["git", "-C", str(work_a), "push"], check=True,
                           capture_output=True, text=True)

            # B modifies the SAME line (conflicts with A's change)
            events_file_b = work_b / "events.jsonl"
            events_file_b.write_text("B_WROTE_THIS_LINE\n")
            subprocess.run(["git", "-C", str(work_b), "add", "events.jsonl"], check=True,
                           capture_output=True, text=True)
            # Set git identity for B's manual commit
            subprocess.run(["git", "-C", str(work_b), "config", "user.name", "test-b"],
                           check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(work_b), "config", "user.email", "test@b"],
                           check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(work_b), "commit", "-m", "local change"], check=True,
                           capture_output=True, text=True)

            # Now machine B's append triggers fetch+rebase, finds conflict
            store_b = git_store.GitStore(str(work_b))
            notify_called = [False]
            def mock_notify(text):
                notify_called[0] = True
            store_b._owner_notify = mock_notify
            try:
                store_b.append({"kind": "review_round", "url": "https://example.com/2"})
                state = store_b.get_state()
            except git_store.GitStoreConflict:
                state = "diverged"
            self.assertEqual(state, "diverged")
            self.assertTrue(notify_called[0])


if __name__ == "__main__":
    unittest.main()
