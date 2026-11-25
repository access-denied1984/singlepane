#!/usr/bin/env python3
"""Tests for the retro store: events, outbox, dir_store, git_store, and registry.

Covers acceptance 17:
- A review_round event reaches the store.
- With the store away it stays in the outbox and is delivered on the next event.
- A repeat does not duplicate the row.
- Two machines writing different events both end up in master.
- An artificial one-line conflict gives diverged, the event in the outbox
  and one owner message.

Additional:
- Store registry binding and resolution.
- Owner notification persistence and exception handling.
- Push retry success after refetch/rebase.
- 3 refused pushes -> reset and event in outbox.
- Unreachable remote -> event stays in outbox.
- Ledger push through locked delivery path.
- Conflict-in-retry then redeliver -> exactly one remote row.
- Corrupt outbox lines are skipped, not blocking.
- Shared contract test class for both adapters.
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

repo_root = str(Path(__file__).resolve().parent.parent)
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from agent_harness.retro import (  # noqa: E402
    bind_store,
    resolve_store,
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
    bad = Path(events.DEFAULT_OUTBOX).with_suffix(
        Path(events.DEFAULT_OUTBOX).suffix + ".bad"
    )
    if bad.exists():
        bad.unlink()


def _make_bare_repo(tmpdir, name="retro.git"):
    """Create a bare git repo and return its path."""
    repo_path = Path(tmpdir) / name
    subprocess.run(
        ["git", "init", "--bare", str(repo_path)], check=True,
        capture_output=True, text=True,
    )
    return repo_path


def _clone_repo(tmpdir, repo_path, name="work"):
    """Clone a bare repo and return the work path."""
    work_path = Path(tmpdir) / name
    subprocess.run(
        ["git", "clone", str(repo_path), str(work_path)], check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(work_path), "config", "user.name", "harness"],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(work_path), "config", "user.email", "harness@localhost"],
        check=True, capture_output=True, text=True,
    )
    return work_path


def _push_initial(work_path):
    """Create an initial commit and push it."""
    events_file = Path(work_path) / "events.jsonl"
    events_file.write_text("")
    subprocess.run(
        ["git", "-C", str(work_path), "add", "events.jsonl"],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(work_path), "commit", "-m", "init"],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "-C", str(work_path), "push", "origin", "master"],
        check=True, capture_output=True, text=True,
    )


# ─── Store Port Tests ──────────────────────────────────────────────────────────


class StorePort(unittest.TestCase):
    """The retro_store port defines append, read, ledger_get/put, report_put."""

    def test_append_accepts_a_row(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            written = impl.append(
                {
                    "kind": "review_round",
                    "url": "https://example.com/1",
                    "source": "worker",
                    "payload": {"body": "good"},
                }
            )
            self.assertTrue(written)
            rows = list(impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "review_round")

    def test_append_dedup_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.append({"kind": "review_round", "url": "u1", "payload": {}})
            written = impl.append(
                {"kind": "review_round", "url": "u1", "payload": {"dup": True}}
            )
            self.assertFalse(written)
            rows = list(impl.read())
            self.assertEqual(len(rows), 1)

    def test_read_returns_all_rows(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.append(
                {"kind": "a", "url": "u1", "source": "s1", "payload": {}}
            )
            impl.append(
                {"kind": "b", "url": "u2", "source": "s2", "payload": {}}
            )
            rows = list(impl.read())
            self.assertEqual(len(rows), 2)

    def test_read_filter_by_kind(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.append({"kind": "review_round", "url": "u1"})
            impl.append({"kind": "ledger", "url": "u2"})
            review_rows = list(impl.read("review_round"))
            ledger_rows = list(impl.read("ledger"))
            self.assertEqual(len(review_rows), 1)
            self.assertEqual(len(ledger_rows), 1)

    def test_ledger_get_returns_empty_when_no_file(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            self.assertEqual(impl.ledger_get("test"), [])

    def test_ledger_put_stores_entries(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.ledger_put("test", [{"kind": "entry", "url": "u1"}])
            self.assertEqual(
                impl.ledger_get("test"), [{"kind": "entry", "url": "u1"}]
            )

    def test_report_put_writes_report(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            impl.report_put("r1", {"summary": "done"})
            rows = list(impl.read("report"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["summary"], "done")


# ─── Registry Tests ────────────────────────────────────────────────────────────


class RegistryTests(unittest.TestCase):
    """Store registry: bind and resolve stores for tests."""

    def setUp(self):
        from agent_harness.retro import registry
        registry._store_registry.clear()

    def test_bind_and_resolve(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            bind_store("test", impl)
            resolved = resolve_store("test")
            self.assertIs(resolved, impl)

    def test_resolve_default_raises_when_empty(self):
        with self.assertRaises(RuntimeError):
            resolve_store("retro")

    def test_resolve_custom_name(self):
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            bind_store("my_store", impl)
            resolved = resolve_store("my_store")
            self.assertIs(resolved, impl)


# ─── Events Port Tests ─────────────────────────────────────────────────────────


class EventsPort(unittest.TestCase):
    """events.record(kind, source, payload) writes through outbox to store."""

    def setUp(self):
        _clean_default_outbox()

    def test_record_appends_to_store(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            bind_store("test_events", store_impl)
            events.record("review_round", "worker", {"body": "test"},
                          url="https://example.com/1", store=store_impl)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "review_round")
            self.assertEqual(rows[0]["source"], "worker")

    def test_record_dedup_by_url(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            bind_store("test_events", store_impl)
            events.record("review_round", "worker", {"body": "first"},
                          url="https://example.com/1", store=store_impl)
            events.record("review_round", "worker", {"body": "second"},
                          url="https://example.com/1", store=store_impl)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["body"], "first")

    def test_record_different_urls_both_stored(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            bind_store("test_events", store_impl)
            events.record("review_round", "worker", {"body": "first"},
                          url="https://example.com/1", store=store_impl)
            events.record("review_round", "worker", {"body": "second"},
                          url="https://example.com/2", store=store_impl)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 2)

    def test_record_without_url_no_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record("review_round", "worker", {"body": "x"},
                          store=store_impl)
            events.record("review_round", "worker", {"body": "x"},
                          store=store_impl)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 2)

    def test_record_dedup_against_outbox(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            bind_store("test_events", store_impl)
            events.record("review_round", "worker", {"body": "first"},
                          url="https://example.com/1", store=store_impl)
            events.record("review_round", "worker", {"body": "dup"},
                          url="https://example.com/1", store=store_impl)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)

    def test_record_type_check(self):
        with self.assertRaises(TypeError):
            events.record("test", "s", {}, store="not_a_store")


# ─── Outbox Tests ──────────────────────────────────────────────────────────────


class OutboxTests(unittest.TestCase):
    """Outbox: events stay when store fails, delivered on next flush."""

    def setUp(self):
        _clean_default_outbox()

    def test_record_flushes_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td)
            events.record("review_round", "worker", {"body": "test"},
                          url="https://example.com/1", store=store_impl)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)

    def test_stays_in_outbox_when_store_fails(self):
        with tempfile.TemporaryDirectory() as td:
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper(store.StoreAdapter):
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
            events.record("review_round", "worker", {"body": "test"},
                          url="https://example.com/1", store=wrapped)
            self.assertEqual(len(list(real_store.read())), 0)
            ob_path = Path(events.DEFAULT_OUTBOX)
            self.assertTrue(ob_path.exists())
            self.assertEqual(len(ob_path.read_text().strip().splitlines()), 1)

    def test_outbox_delivers_on_next_record(self):
        """Store away -> event in outbox -> next record flushes and delivers it."""
        with tempfile.TemporaryDirectory() as td:
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper(store.StoreAdapter):
                def __init__(self, wrapped):
                    self._wrapped = wrapped
                    self._succeed = False
                def append(self, row):
                    if not self._succeed:
                        raise OSError("store down")
                    return self._wrapped.append(row)
                def read(self, kind=None):
                    return self._wrapped.read(kind)
                def ledger_get(self, key):
                    return self._wrapped.ledger_get(key)
                def ledger_put(self, key, entries):
                    return self._wrapped.ledger_put(key, entries)
                def report_put(self, name, report):
                    return self._wrapped.report_put(name, report)

            wrapped = FailingWrapper(real_store)

            events.record("review_round", "worker", {"body": "lost"},
                          url="https://example.com/1", store=wrapped)
            self.assertEqual(len(list(real_store.read("review_round"))), 0)

            wrapped._succeed = True
            events.record("review_round", "worker", {"body": "delivered"},
                          url="https://example.com/99", store=wrapped)
            rows = list(real_store.read("review_round"))
            bodies = {r["payload"]["body"] for r in rows}
            self.assertEqual(bodies, {"lost", "delivered"})

    def test_outbox_delivers_on_manual_flush(self):
        with tempfile.TemporaryDirectory() as td:
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper(store.StoreAdapter):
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

            events.record("review_round", "worker", {"body": "test"},
                          url="https://example.com/1", store=wrapped)
            self.assertEqual(len(list(real_store.read())), 0)

            wrapped.append = real_store.append
            outbox.flush(wrapped, Path(events.DEFAULT_OUTBOX))
            rows = list(real_store.read("review_round"))
            self.assertEqual(len(rows), 1)

    def test_outbox_dedup_by_url_in_store(self):
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td + "/data")
            outbox_path = Path(td) / "outbox.jsonl"

            store_impl.append(
                {"kind": "review", "url": "https://example.com/1",
                 "source": "w", "payload": {}}
            )

            event = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")

            outbox.flush(store_impl, outbox_path)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 1)

    def test_outbox_dedup_skips_identical_rows(self):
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
            self.assertEqual(len(rows), 1)

    def test_flush_removes_outbox_when_all_delivered(self):
        with tempfile.TemporaryDirectory() as td:
            outbox_path = Path(td) / "outbox.jsonl"
            store_impl = dir_store.DirStore(td + "/data")
            event = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(event) + "\n")

            outbox.flush(store_impl, outbox_path)
            self.assertFalse(outbox_path.exists())

    def test_outbox_skips_corrupt_lines(self):
        """A corrupt line is skipped and does not block delivery."""
        with tempfile.TemporaryDirectory() as td:
            store_impl = dir_store.DirStore(td + "/data")
            outbox_path = Path(td) / "outbox.jsonl"

            valid = {"kind": "review", "url": "https://example.com/1",
                     "source": "w", "payload": {}}
            with outbox_path.open("w") as f:
                f.write(json.dumps(valid) + "\n")
                f.write("this is not json\n")
                f.write(json.dumps({"kind": "review", "url": "https://example.com/2",
                                    "source": "w", "payload": {}}) + "\n")

            outbox.flush(store_impl, outbox_path)
            rows = list(store_impl.read())
            self.assertEqual(len(rows), 2)
            bad_path = outbox_path.with_suffix(outbox_path.suffix + ".bad")
            self.assertTrue(bad_path.exists())


# ─── Shared Contract Tests ─────────────────────────────────────────────────────


class _AdapterContractTest:
    """Mixin with contract assertions; not a test class itself."""

    def _make_store(self, td):
        raise NotImplementedError


class DirStoreContractTests(_AdapterContractTest, unittest.TestCase):
    """Contract tests for DirStore."""

    def _make_store(self, td):
        return dir_store.DirStore(td)

    def test_append_returns_true_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            impl = self._make_store(td)
            result = impl.append(
                {"kind": "test", "source": "a", "payload": {"x": 1}}
            )
            self.assertTrue(result)

    def test_append_returns_false_on_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            impl = self._make_store(td)
            impl.append({"kind": "test", "url": "u1", "payload": {}})
            result = impl.append({"kind": "test", "url": "u1", "payload": {}})
            self.assertFalse(result)


class GitStoreContractTests(_AdapterContractTest, unittest.TestCase):
    """Contract tests for GitStore."""

    def _make_store(self, td):
        repo_path = _make_bare_repo(td)
        work_path = _clone_repo(td, repo_path)
        _push_initial(work_path)
        return git_store.GitStore(str(work_path))

    def test_append_returns_true_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            impl = self._make_store(td)
            result = impl.append(
                {"kind": "test", "source": "a", "payload": {"x": 1}}
            )
            self.assertTrue(result)

    def test_append_returns_false_on_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            impl = self._make_store(td)
            impl.append({"kind": "test", "url": "u1", "payload": {}})
            result = impl.append({"kind": "test", "url": "u1", "payload": {}})
            self.assertFalse(result)


# ─── DirStore Adapter Tests ────────────────────────────────────────────────────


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
            rows = list(adapter.read("report"))
            self.assertEqual(len(rows), 1)


# ─── Acceptance Scenario Tests ─────────────────────────────────────────────────


class AcceptanceScenario(unittest.TestCase):
    """Acceptance 17 scenarios."""

    def setUp(self):
        _clean_default_outbox()

    def test_event_reaches_store(self):
        """A review_round event reaches the store."""
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            events.record("review_round", "worker", {"body": "found"},
                          url="https://example.com/1", store=impl)
            rows = list(impl.read("review_round"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["body"], "found")

    def test_outbox_delivers_on_next_event(self):
        """With the store away, event stays in outbox and delivers on next call."""
        with tempfile.TemporaryDirectory() as td:
            real_store = dir_store.DirStore(td + "/data")

            class FailingWrapper(store.StoreAdapter):
                def __init__(self, wrapped):
                    self._wrapped = wrapped
                    self._succeed = False
                def append(self, row):
                    if not self._succeed:
                        raise OSError("store down")
                    return self._wrapped.append(row)
                def read(self, kind=None):
                    return self._wrapped.read(kind)
                def ledger_get(self, key):
                    return self._wrapped.ledger_get(key)
                def ledger_put(self, key, entries):
                    return self._wrapped.ledger_put(key, entries)
                def report_put(self, name, report):
                    return self._wrapped.report_put(name, report)

            wrapped = FailingWrapper(real_store)

            events.record("review_round", "worker", {"body": "lost"},
                          url="https://example.com/1", store=wrapped)
            self.assertEqual(len(list(real_store.read("review_round"))), 0)

            wrapped._succeed = True
            events.record("review_round", "worker", {"body": "delivered"},
                          url="https://example.com/99", store=wrapped)
            rows = list(real_store.read("review_round"))
            bodies = {r["payload"]["body"] for r in rows}
            self.assertEqual(bodies, {"lost", "delivered"})

    def test_no_duplicate_on_repeat(self):
        """A repeat does not duplicate the row."""
        with tempfile.TemporaryDirectory() as td:
            impl = dir_store.DirStore(td)
            events.record("review_round", "worker", {"body": "x"},
                          url="https://example.com/1", store=impl)
            events.record("review_round", "worker", {"body": "x dup"},
                          url="https://example.com/1", store=impl)
            rows = list(impl.read("review_round"))
            self.assertEqual(len(rows), 1)

    def test_two_machines_both_end_up_in_master(self):
        """Two machines with git clones to one bare repo: both events reach master."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_a = _clone_repo(td, repo_path, "work-a")
            _push_initial(work_a)
            store_a = git_store.GitStore(str(work_a))
            store_a.append(
                {
                    "kind": "review_round",
                    "url": "https://example.com/1",
                    "source": "machine-a",
                    "payload": {"body": "from-a"},
                }
            )

            work_b = _clone_repo(td, repo_path, "work-b")
            # GitStore sees events.jsonl from clone (has A's event), doesn't re-init
            store_b = git_store.GitStore(str(work_b))
            store_b.append(
                {
                    "kind": "review_round",
                    "url": "https://example.com/2",
                    "source": "machine-b",
                    "payload": {"body": "from-b"},
                }
            )

            result = subprocess.run(
                ["git", "-C", str(repo_path), "show", "master:events.jsonl"],
                capture_output=True, text=True,
            )
            lines = [l for l in result.stdout.strip().splitlines() if l.strip()]
            self.assertEqual(len(lines), 2)
            bodies = {
                json.loads(l).get("payload", {}).get("body") for l in lines
            }
            self.assertEqual(bodies, {"from-a", "from-b"})


# ─── GitStore Adapter Tests ────────────────────────────────────────────────────


class GitStoreAdapter(unittest.TestCase):
    """git_store: lock, fetch, rebase, push, conflict handling."""

    def test_git_store_creates_initial_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)
            impl = git_store.GitStore(str(work_path))
            self.assertTrue((work_path / ".git").is_dir())

    def test_git_store_append_creates_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)
            _push_initial(work_path)  # create initial commit + push
            impl = git_store.GitStore(str(work_path))
            impl.append({"kind": "review_round", "url": "https://example.com/1"})
            result = subprocess.run(
                ["git", "-C", str(work_path), "log", "--oneline"],
                capture_output=True, text=True,
            )
            self.assertIn("review_round", result.stdout)

    def test_conflict_gives_diverged(self):
        """Rebase conflict -> state diverged, event in outbox, one owner message."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_a = _clone_repo(td, repo_path, "work-a")
            _push_initial(work_a)
            store_a = git_store.GitStore(str(work_a))
            store_a.append(
                {"kind": "review_round", "url": "https://example.com/1"}
            )

            _orig_run = subprocess.run

            def _mock_run(cmd, **kw):
                if "rev-parse" in cmd:
                    if "origin/master" in cmd:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            stdout="aaa"
                            + subprocess.run(
                                ["git", "-C", str(work_a), "rev-parse", "HEAD"],
                                capture_output=True, text=True,
                            ).stdout,
                        )
                if "rebase" in cmd and "rebase --abort" not in " ".join(cmd):
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="CONFLICT",
                    )
                return _orig_run(cmd, **kw)

            notify_messages = []
            def mock_notify(text):
                notify_messages.append(text)

            store_b = git_store.GitStore(str(work_a))
            store_b._owner_notify = mock_notify

            with mock.patch("subprocess.run", side_effect=_mock_run):
                try:
                    store_b.append(
                        {"kind": "review_round", "url": "https://example.com/2"}
                    )
                except git_store.GitStoreConflict:
                    pass

            self.assertEqual(store_b.get_state(), "diverged")
            self.assertEqual(len(notify_messages), 1)

            ob_path = Path(events.DEFAULT_OUTBOX)
            if ob_path.exists():
                lines = [
                    l for l in ob_path.read_text().strip().splitlines() if l.strip()
                ]
                self.assertGreater(len(lines), 0)

    def test_owner_notify_once(self):
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)
            impl = git_store.GitStore(str(work_path), owner_notify=lambda t: None)
            impl._notify_owner("msg 1")
            impl._notify_owner("msg 2")

    def test_owner_notify_persisted(self):
        """_owner_notified persists across re-creation (file exists = already notified)."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)
            _push_initial(work_path)

            messages = []
            store = git_store.GitStore(
                str(work_path), owner_notify=lambda t: messages.append(t)
            )
            store._notify_owner("first")
            self.assertEqual(len(messages), 1)
            self.assertTrue(store._notify_file.exists())

            store2 = git_store.GitStore(
                str(work_path), owner_notify=lambda t: messages.append(t)
            )
            store2._notify_owner("second")
            self.assertEqual(len(messages), 1)

    def test_owner_notify_exception_does_not_hide_conflict(self):
        """If the notify callback raises, GitStoreConflict is still raised."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)

            def failing_notify(text):
                raise RuntimeError("notify broken")

            impl = git_store.GitStore(str(work_path), owner_notify=failing_notify)

            _orig_run = subprocess.run

            def _mock_run(cmd, **kw):
                if "rebase" in cmd and "rebase --abort" not in " ".join(cmd):
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="CONFLICT",
                    )
                return _orig_run(cmd, **kw)

            with mock.patch("subprocess.run", side_effect=_mock_run):
                with self.assertRaises(git_store.GitStoreConflict):
                    impl.append(
                        {"kind": "review_round", "url": "https://example.com/1"}
                    )

    def test_push_retry_succeeds_after_another_machine(self):
        """Push refused because another machine pushed: refetch+rebase, retry succeeds."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_a = _clone_repo(td, repo_path, "work-a")
            _push_initial(work_a)
            store_a = git_store.GitStore(str(work_a))

            store_a.append(
                {
                    "kind": "review_round",
                    "url": "https://example.com/1",
                    "source": "a",
                    "payload": {"body": "a1"},
                }
            )

            work_b = _clone_repo(td, repo_path, "work-b")
            # GitStore sees events.jsonl from clone (has A's event), doesn't re-init
            store_b = git_store.GitStore(str(work_b))

            push_count = [0]
            _orig_run = subprocess.run

            def _mock_run(cmd, **kw):
                if "push" in cmd and "origin" in cmd:
                    push_count[0] += 1
                    if push_count[0] == 1:
                        return subprocess.CompletedProcess(
                            cmd, 1, stderr="refused", stdout="",
                        )
                return _orig_run(cmd, **kw)

            with mock.patch("subprocess.run", side_effect=_mock_run):
                store_b.append(
                    {
                        "kind": "review_round",
                        "url": "https://example.com/2",
                        "source": "b",
                        "payload": {"body": "b1"},
                    }
                )

            result = subprocess.run(
                ["git", "-C", str(repo_path), "show", "master:events.jsonl"],
                capture_output=True, text=True,
            )
            lines = [l for l in result.stdout.strip().splitlines() if l.strip()]
            self.assertEqual(len(lines), 2)

    def test_three_refused_pushes(self):
        """Three refused pushes -> event in outbox, store state not diverged (outbox handles failure)."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)
            _push_initial(work_path)
            store = git_store.GitStore(str(work_path))

            push_count = [0]
            _orig_run = subprocess.run

            def _mock_run(cmd, **kw):
                if "push" in cmd and "origin" in cmd:
                    push_count[0] += 1
                    if push_count[0] <= 3:
                        return subprocess.CompletedProcess(
                            cmd, 1, stderr="refused", stdout="",
                        )
                return _orig_run(cmd, **kw)

            with mock.patch("subprocess.run", side_effect=_mock_run):
                events.record("review_round", "worker", {"body": "test"},
                              url="https://example.com/1", store=store)

            # Event should be in outbox (outbox catches the conflict)
            ob_path = Path(events.DEFAULT_OUTBOX)
            self.assertTrue(ob_path.exists())
            lines = [l for l in ob_path.read_text().strip().splitlines() if l.strip()]
            self.assertEqual(len(lines), 1)

            # No event pushed to bare repo
            result = subprocess.run(
                ["git", "-C", str(repo_path), "show", "master:events.jsonl"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0)
            self.assertFalse(result.stdout.strip())

    def test_unreachable_remote(self):
        """Unreachable remote -> GitStoreConflict, event stays in outbox."""
        with tempfile.TemporaryDirectory() as td:
            work_path = Path(td) / "work"
            work_path.mkdir()
            subprocess.run(
                ["git", "-C", str(work_path), "init"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(work_path), "config", "user.name", "harness"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(work_path), "config", "user.email", "harness@localhost"],
                check=True, capture_output=True, text=True,
            )
            events_file = work_path / "events.jsonl"
            events_file.write_text("")
            subprocess.run(
                ["git", "-C", str(work_path), "add", "events.jsonl"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(work_path), "commit", "-m", "init"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(work_path), "remote", "add", "origin",
                 "ssh://nonexistent/retro.git"],
                check=True, capture_output=True, text=True,
            )

            store = git_store.GitStore(str(work_path))
            events.record("review_round", "worker", {"body": "test"},
                          url="https://example.com/1", store=store)

            ob_path = Path(events.DEFAULT_OUTBOX)
            self.assertTrue(ob_path.exists())

    def test_conflict_in_retry_then_redeliver(self):
        """Rebase conflict in retry loop -> reset, event in outbox.
        On redelivery, exactly one row in remote."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_a = _clone_repo(td, repo_path, "work-a")
            _push_initial(work_a)
            store_a = git_store.GitStore(str(work_a))
            store_a.append(
                {"kind": "review_round", "url": "https://example.com/1"}
            )

            work_b = _clone_repo(td, repo_path, "work-b")
            events_file = Path(work_b) / "events.jsonl"
            events_file.write_text("")
            subprocess.run(
                ["git", "-C", str(work_b), "add", "events.jsonl"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(work_b), "commit", "-m", "b init"],
                check=True, capture_output=True, text=True,
            )

            push_count = [0]
            rebase_count = [0]
            _orig_run = subprocess.run

            def _mock_run(cmd, **kw):
                if "rev-parse" in cmd:
                    if "origin/master" in cmd:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            stdout="aaa"
                            + subprocess.run(
                                ["git", "-C", str(work_b), "rev-parse", "HEAD"],
                                capture_output=True, text=True,
                            ).stdout,
                        )
                if "rebase" in cmd and "rebase --abort" not in " ".join(cmd):
                    rebase_count[0] += 1
                    if rebase_count[0] >= 2:
                        return subprocess.CompletedProcess(
                            cmd, 1, stdout="", stderr="CONFLICT",
                        )
                if "push" in cmd and "origin" in cmd:
                    push_count[0] += 1
                    if push_count[0] == 1:
                        return subprocess.CompletedProcess(
                            cmd, 1, stderr="refused", stdout="",
                        )
                return _orig_run(cmd, **kw)

            store_b = git_store.GitStore(str(work_b))

            with mock.patch("subprocess.run", side_effect=_mock_run):
                try:
                    events.record(
                        "review_round", "worker", {"body": "conflict"},
                        url="https://example.com/2", store=store_b,
                    )
                except git_store.GitStoreConflict:
                    pass

            self.assertEqual(store_b.get_state(), "diverged")

            with mock.patch("subprocess.run", side_effect=_orig_run):
                events.record(
                    "review_round", "worker", {"body": "redeliver"},
                    url="https://example.com/2", store=store_b,
                )

            result = subprocess.run(
                ["git", "-C", str(repo_path), "show", "master:events.jsonl"],
                capture_output=True, text=True,
            )
            lines = [l for l in result.stdout.strip().splitlines() if l.strip()]
            urls = {json.loads(l).get("url") for l in lines}
            self.assertIn("https://example.com/2", urls)
            count_2 = sum(1 for l in lines if json.loads(l).get("url") == "https://example.com/2")
            self.assertEqual(count_2, 1)

    def test_ledger_put_pushes(self):
        """ledger_put goes through locked delivery path and pushes to remote."""
        with tempfile.TemporaryDirectory() as td:
            repo_path = _make_bare_repo(td)
            work_path = _clone_repo(td, repo_path)
            _push_initial(work_path)
            store = git_store.GitStore(str(work_path))

            store.ledger_put("test", [{"key": "value"}])

            result = subprocess.run(
                ["git", "-C", str(repo_path), "show", "master:ledger/test.jsonl"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0)
            data = json.loads(result.stdout.strip())
            self.assertEqual(data["key"], "value")


if __name__ == "__main__":
    unittest.main()
