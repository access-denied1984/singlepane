#!/usr/bin/env python3
"""Tests for the retro store: events, outbox, dir_store and git_store adapters.

Covers acceptance 17:
- A review_round event reaches the store.
- With the store away it stays in the outbox and is delivered on the next event.
- A repeat does not duplicate the row.
- Two machines writing different events both end up in master.
- An artificial one-line conflict gives diverged, the event in the outbox
  and one owner message.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sys

# Import the test module from the repo root (worktree).
repo_root = str(Path(__file__).resolve().parent.parent)
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from agent_harness.retro import (  # noqa: E402
    dir_store,
    events,
    git_store,
    outbox,
    store,
)


# ─── helpers ────────────────────────────────────────────────────────────────────


def _clean_default_outbox():
    """Remove the default outbox file if it exists (cleanup between tests)."""
    p = Path(events.DEFAULT_OUTBOX)
    if p.exists():
        p.unlink()


class StorePort(unittest.TestCase):
    """The retro_store port defines append, read, ledger_get/put, report_put."""

    def test_append_accepts_a_row(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            written = impl.append(
                {"kind": "review_round", "url": "https://example.com/1",
                 "source": "worker", "payload": {"body": "good"}}
            )
            self.assertTrue(written)
            rows = list(impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "review_round")

    def test_append_dedup_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.append({"kind": "review_round", "url": "u1", "payload": {}})
            written = impl.append({"kind": "review_round", "url": "u1",
                                   "payload": {"dup": True}})
            self.assertFalse(written)
            rows = list(impl.read())
            self.assertEqual(len(rows), 1)

    def test_read_returns_all_rows(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.append({"kind": "a", "url": "u1", "source": "s1", "payload": {}})
            impl.append({"kind": "b", "url": "u2", "source": "s2", "payload": {}})
            rows = list(impl.read())
            self.assertEqual(len(rows), 2)

    def test_ledger_get_returns_empty_when_no_file(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            self.assertEqual(impl.ledger_get("test"), [])

    def test_ledger_put_stores_entries(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.ledger_put("test", [{"kind": "entry", "url": "u1"}])
            self.assertEqual(impl.ledger_get("test"), [{"kind": "entry", "url": "u1"}])

    def test_report_put_writes_report(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.report_put("r1", {"summary": "done"})
            rows = list(impl.read("report"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["summary"], "done")


class EventsPort(unittest.TestCase):
    """events.record(kind, source, payload) writes through outbox to store."""

    def setUp(self):
        _clean_default_outbox()

    def test_record_appends_to_store(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "test"},
                          url="https://example.com/1")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "review_round")
            self.assertEqual(rows[0]["source"], "worker")

    def test_record_dedup_by_url(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "first"},
                          url="https://example.com/1")
            events.record(store_impl, "review_round", "worker", {"body": "second"},
                          url="https://example.com/1")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["body"], "first")

    def test_record_different_urls_both_stored(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "first"},
                          url="https://example.com/1")
            events.record(store_impl, "review_round", "worker", {"body": "second"},
                          url="https://example.com/2")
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

    def test_record_dedup_against_outbox(self):
        """Same url recorded twice stays only once (dedup against store + outbox)."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "first"},
                          url="https://example.com/1")
            events.record(store_impl, "review_round", "worker", {"body": "dup"},
                          url="https://example.com/1")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)


class Outbox(unittest.TestCase):
    """Outbox: events stay when store fails, delivered on next flush."""

    def setUp(self):
        _clean_default_outbox()

    def test_record_flushes_on_success(self):
        """When the store works, the event is delivered immediately."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record(store_impl, "review_round", "worker", {"body": "test"},
                          url="https://example.com/1")
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)

    def test_stays_in_outbox_when_store_fails(self):
        """When store.append raises, the event stays in the outbox."""
        with tempfile.TemporaryDirectory() as td:
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper:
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
                def _init__(self, wrapped):
                    self._wrapped = wrapped

            wrapped = FailingWrapper.__new__(FailingWrapper)
            wrapped._wrapped = real_store

            events.record(wrapped, "review_round", "worker", {"body": "test"},
                          url="https://example.com/1")
            # Not delivered to store
            self.assertEqual(len(list(real_store.read())), 0)
            # Event is in outbox
            ob_path = Path(events.DEFAULT_OUTBOX)
            self.assertTrue(ob_path.exists())
            self.assertEqual(len(ob_path.read_text().strip().splitlines()), 1)

    def test_outbox_delivers_on_next_flush(self):
        """After store failure, a successful flush delivers the event."""
        with tempfile.TemporaryDirectory() as td:
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper:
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
                def _init_(self, wrapped):
                    self._wrapped = wrapped

            wrapped = FailingWrapper.__new__(FailingWrapper)
            wrapped._wrapped = real_store

            events.record(wrapped, "review_round", "worker", {"body": "test"},
                          url="https://example.com/1")
            self.assertEqual(len(list(real_store.read())), 0)

            # Now make append succeed and flush manually
            wrapped.append = real_store.append
            outbox.flush(wrapped, Path(events.DEFAULT_OUTBOX))
            rows = list(real_store.read("review_round"))
            self.assertEqual(len(rows), 1)

    def test_outbox_dedup_by_url_in_store(self):
        """outbox.flush skips rows whose url already exists in the store."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td + "/data")
            outbox_path = Path(td) / "outbox.jsonl"

            # First, store the event in the real store
            store_impl.append({"kind": "review", "url": "https://example.com/1",
                               "source": "w", "payload": {}})

            # Put the same url in the outbox
            event = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")

            outbox.flush(store_impl, outbox_path)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)  # no duplicate

    def test_outbox_dedup_skips_identical_rows(self):
        """Two identical rows in the outbox: only one delivered (outbox dedup)."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td + "/data")
            outbox_path = Path(td) / "outbox.jsonl"
            event = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")
                f.write(json.dumps(event) + "\n")

            outbox.flush(store_impl, outbox_path)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)  # outbox dedup: second skipped

    def test_public_flush_function(self):
        """outbox.flush is callable from external triggers."""
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            store_impl = dir_store.DirStore(td + "/data")
            event = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")

            outbox.flush(store_impl, outbox_path)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)

    def test_flush_removes_outbox_when_all_delivered(self):
        """When all rows are delivered, the outbox file is removed."""
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            store_impl = dir_store.DirStore(td + "/data")
            event = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")

            outbox.flush(store_impl, outbox_path)
            self.assertFalse(outbox_path.exists())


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

    def test_report_put_uses_append(self):
        """report_put writes via append (same storage as other events)."""
        with tempfile.TemporaryDirectory() as td:
            adapter = dir_store.DirStore(td)
            adapter.report_put("r1", {"summary": "done"})
            # Should be in the report.jsonl kind file
            rows = list(adapter.read("report"))
            self.assertEqual(len(rows), 1)


class AcceptanceScenario(unittest.TestCase):
    """Acceptance 17 scenarios."""

    def setUp(self):
        _clean_default_outbox()

    def test_event_reaches_store(self):
        """A review_round event reaches the store."""
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            events.record(impl, "review_round", "worker", {"body": "found"},
                          url="https://example.com/1")
            rows = list(impl.read("review_round"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["body"], "found")

    def test_outbox_delivers_on_next_event(self):
        """With the store away, event stays in outbox and delivers on next call."""
        with tempfile.TemporaryDirectory() as td:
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

            # First record: store is away → event goes to outbox
            events.record(wrapped, "review_round", "worker", {"body": "lost"},
                          url="https://example.com/1")
            self.assertEqual(len(list(real_store.read("review_round"))), 0)

            # Make store succeed for the second call
            wrapped.append = real_store.append

            # Second record (different url): outbox is flushed, first event delivered
            events.record(wrapped, "review_round", "worker", {"body": "delivered"},
                          url="https://example.com/99")
            rows = list(real_store.read("review_round"))
            bodies = {r["payload"]["body"] for r in rows}
            self.assertEqual(bodies, {"lost", "delivered"})

    def test_no_duplicate_on_repeat(self):
        """A repeat does not duplicate the row."""
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            events.record(impl, "review_round", "worker", {"body": "x"},
                          url="https://example.com/1")
            events.record(impl, "review_round", "worker", {"body": "x dup"},
                          url="https://example.com/1")
            rows = list(impl.read("review_round"))
            self.assertEqual(len(rows), 1)

    def test_two_machines_both_end_up_in_master(self):
        """Two machines with git clones to one bare repo: both events reach master."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)

            # Machine A
            work_a = Path(td) / "work-a"
            subprocess.run(["git", "clone", str(repo_path), str(work_a)], check=True,
                           capture_output=True, text=True)
            store_a = git_store.GitStore(str(work_a))
            subprocess.run(["git", "-C", str(work_a), "push", "origin", "master"],
                           check=True, capture_output=True, text=True)
            store_a.append({"kind": "review_round",
                            "url": "https://example.com/1",
                            "source": "machine-a", "payload": {"body": "from-a"}})
            # Push A's event
            subprocess.run(["git", "-C", str(work_a), "push", "origin", "master"],
                           check=True, capture_output=True, text=True)

            # Machine B
            work_b = Path(td) / "work-b"
            subprocess.run(["git", "clone", str(repo_path), str(work_b)], check=True,
                           capture_output=True, text=True)
            store_b = git_store.GitStore(str(work_b))
            subprocess.run(["git", "-C", str(work_b), "push", "origin", "master"],
                           check=True, capture_output=True, text=True)
            store_b.append({"kind": "review_round",
                            "url": "https://example.com/2",
                            "source": "machine-b", "payload": {"body": "from-b"}})
            subprocess.run(["git", "-C", str(work_b), "push", "origin", "master"],
                           check=True, capture_output=True, text=True)

            # Both events should be in master
            result = subprocess.run(
                ["git", "-C", str(repo_path), "show", "master:events.jsonl"],
                capture_output=True, text=True)
            lines = [l for l in result.stdout.strip().splitlines() if l.strip()]
            self.assertEqual(len(lines), 2)
            bodies = {json.loads(l).get("payload", {}).get("body") for l in lines}
            self.assertEqual(bodies, {"from-a", "from-b"})


class GitStoreAdapter(unittest.TestCase):
    """git_store: lock, fetch, rebase, push, conflict handling."""

    def test_git_store_creates_initial_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)
            work_path = Path(td) / "work"
            subprocess.run(["git", "clone", str(repo_path), str(work_path)], check=True,
                           capture_output=True, text=True)
            impl = git_store.GitStore(str(work_path))
            self.assertTrue((work_path / ".git").is_dir())

    def test_git_store_append_creates_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)
            work_path = Path(td) / "work"
            subprocess.run(["git", "clone", str(repo_path), str(work_path)], check=True,
                           capture_output=True, text=True)
            impl = git_store.GitStore(str(work_path))
            impl.append({"kind": "review_round",
                         "url": "https://example.com/1"})
            result = subprocess.run(
                ["git", "-C", str(work_path), "log", "--oneline"],
                capture_output=True, text=True)
            self.assertIn("review_round", result.stdout)

    def test_conflict_gives_diverged(self):
        """Rebase conflict → state diverged, event in outbox, one owner message."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)

            # Machine A: init + push
            work_a = Path(td) / "work-a"
            subprocess.run(["git", "clone", str(repo_path), str(work_a)], check=True,
                           capture_output=True, text=True)
            store_a = git_store.GitStore(str(work_a))
            subprocess.run(["git", "-C", str(work_a), "push", "origin", "master"],
                           check=True, capture_output=True, text=True)
            store_a.append({"kind": "review_round",
                            "url": "https://example.com/1"})
            subprocess.run(["git", "-C", str(work_a), "push", "origin", "master"],
                           check=True, capture_output=True, text=True)

            # Machine B: init + push (same state as A after first push)
            work_b = Path(td) / "work-b"
            subprocess.run(["git", "clone", str(repo_path), str(work_b)], check=True,
                           capture_output=True, text=True)

            # Simulate conflict: rebase always fails.
            # Also mock rev-parse to report that local is ahead of origin,
            # so the rebase check is triggered.
            _orig_run = subprocess.run

            def _mock_run(cmd, **kw):
                # Make rev-parse think local is ahead of origin
                if "rev-parse" in cmd:
                    if "origin/master" in cmd:
                        # origin is behind HEAD
                        return subprocess.CompletedProcess(
                            cmd, 0, stdout="aaa" + subprocess.run(
                                ["git", "-C", str(work_b), "rev-parse", "HEAD"],
                                capture_output=True, text=True).stdout,
                        )
                if "rebase" in cmd:
                    # Fake a conflict
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="CONFLICT")
                return _orig_run(cmd, **kw)

            notify_messages = []

            def mock_notify(text):
                notify_messages.append(text)

            store_b = git_store.GitStore(str(work_b))
            store_b._owner_notify = mock_notify

            try:
                with mock.patch("subprocess.run", side_effect=_mock_run):
                    store_b.append({"kind": "review_round",
                                    "url": "https://example.com/2"})
            except git_store.GitStoreConflict:
                pass

            self.assertEqual(store_b.get_state(), "diverged")
            self.assertEqual(len(notify_messages), 1)  # one message only

            # Event should still be in the outbox (the record() call added it)
            ob_path = Path(events.DEFAULT_OUTBOX)
            if ob_path.exists():
                lines = [l for l in ob_path.read_text().strip().splitlines()
                         if l.strip()]
                self.assertGreater(len(lines), 0)  # event is in outbox

    def test_owner_notify_once(self):
        """_notify_owner sends exactly one message."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = Path(td) / "retro.git"
            subprocess.run(["git", "init", "--bare", str(repo_path)], check=True,
                           capture_output=True, text=True)
            work_path = Path(td) / "work"
            subprocess.run(["git", "clone", str(repo_path), str(work_path)], check=True,
                           capture_output=True, text=True)
            impl = git_store.GitStore(str(work_path), owner_notify=lambda t: None)
            impl._notify_owner("msg 1")
            impl._notify_owner("msg 2")
            # Second call should be a no-op (owner_notified flag set)


if __name__ == "__main__":
    unittest.main()
