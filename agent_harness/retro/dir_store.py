"""Plain-directory adapter for the retro store.

Events are stored as ``<kind>.jsonl`` files under a directory.  Each line
is a JSON object.  Ledger data goes into a ``ledger/<key>.jsonl`` file
(one line per entry).  Reports are stored as event rows via ``append``.

This adapter is used by tests and by a machine without a remote.
"""

import json
from pathlib import Path

from .store import StoreAdapter


class DirStore(StoreAdapter):
    """A store backed by a plain directory with JSONL files."""

    def __init__(self, root):
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    # ── append ──────────────────────────────────────────────────────────────

    def append(self, row):
        """Append *row* to the events file for its ``kind``.

        Returns True if written, False if a row with the same ``url``
        already exists.
        """
        kind = row.get("kind", "events")
        path = self._root / f"{kind}.jsonl"
        url = row.get("url")
        # Dedup check
        if url is not None:
            if path.exists():
                for line in path.read_text().splitlines():
                    line = line.strip()
                    if line:
                        try:
                            if json.loads(line).get("url") == url:
                                return False
                        except (json.JSONDecodeError, ValueError):
                            pass
        with path.open("a") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True

    # ── ledger ──────────────────────────────────────────────────────────────

    def ledger_get(self, key):
        """Return the list of entries stored under *key*."""
        path = self._root / "ledger" / f"{key}.jsonl"
        if not path.exists():
            return []
        result = []
        with path.open("r") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    result.append(json.loads(line))
        return result

    def ledger_put(self, key, entries):
        """Store *entries* under *key*, replacing any previous value."""
        ledger_dir = self._root / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        path = ledger_dir / f"{key}.jsonl"
        with path.open("w") as fh:
            for entry in entries:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # ── reports ─────────────────────────────────────────────────────────────

    def report_put(self, name, report):
        """Store a single report named *name* as an event row."""
        row = {"kind": "report", "name": name, "payload": report}
        self.append(row)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _read_lines(self, path):
        if not path.exists():
            return
        with path.open("r") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)

    # ── overridden read to include reports directory ──────────────────────────

    def read(self, kind=None):
        """Yield event rows from the events file (or a specific *kind* file).
        Also yields rows whose kind matches from the reports directory."""
        if kind is None:
            # read all kind files at root
            for path in sorted(self._root.glob("*.jsonl")):
                yield from self._read_lines(path)
        else:
            # First try a <kind>.jsonl file at root (covers report, review_round, etc.)
            path = self._root / f"{kind}.jsonl"
            if path.exists():
                yield from self._read_lines(path)
            # Also read from the reports directory for report kind
            if kind == "report":
                report_dir = self._root / "reports"
                if report_dir.exists():
                    for path in sorted(report_dir.glob("*.jsonl")):
                        yield from self._read_lines(path)
