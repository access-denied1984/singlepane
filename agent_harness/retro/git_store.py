"""Git-backed retro store with locked fetch, rebase and push delivery."""

import fcntl
import json
import subprocess
from pathlib import Path

from .store import StoreAdapter

BRANCH_NAME = "master"


class GitStoreConflict(Exception):
    """Raised when a git rebase conflict prevents delivery."""

    def __init__(self, outbox_path=None):
        self.outbox_path = outbox_path
        super().__init__("diverged")


class _DedupException(Exception):
    """Raised when a url-dedup prevents writing."""
    pass


class GitStore(StoreAdapter):
    """A store backed by a local git clone of the retro repository."""

    LOCK_PATH = ".retro.lock"
    _STATE_DIR = ".harness"

    def __init__(self, worktree_path, owner_notify=None):
        self._worktree = Path(worktree_path).expanduser()
        self._owner_notify = owner_notify
        self._state = None
        self._notify_file = self._worktree / self._STATE_DIR / "diverged_notified"
        self._owner_notified = self._load_notified_state()
        events_file = self._worktree / "events.jsonl"
        self._ensure_git_identity()
        if not (self._worktree / ".git").exists() or not events_file.exists():
            self._init_store()
        else:
            # Persisted file still exists but push succeeded since last notify
            pass

    def _load_notified_state(self):
        """Return True if the diverged notification was already sent (file exists)."""
        try:
            return self._notify_file.exists()
        except OSError:
            return False

    def _clear_notified_state(self):
        """Clear the diverged-notified file after a successful push."""
        try:
            self._notify_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _ensure_git_identity(self):
        """Set git user identity if not already configured."""
        r = subprocess.run(
            ["git", "-C", str(self._worktree), "config", "user.name"],
            capture_output=True, text=True,
        )
        if not r.stdout.strip():
            subprocess.run(
                ["git", "-C", str(self._worktree), "config", "user.name", "harness"],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                ["git", "-C", str(self._worktree), "config", "user.email",
                 "harness@localhost"],
                check=True, capture_output=True, text=True,
            )

    def _init_store(self):
        """Create the working tree and make an initial commit."""
        events_file = self._worktree / "events.jsonl"
        events_file.write_text("")
        subprocess.run(
            ["git", "-C", str(self._worktree), "init"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "-C", str(self._worktree), "config", "user.name", "harness"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "-C", str(self._worktree), "config", "user.email",
             "harness@localhost"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "-C", str(self._worktree), "add", "events.jsonl"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "-C", str(self._worktree), "commit",
             "-m", "retro: initial events file"],
            check=True, capture_output=True, text=True,
        )

    # ── append ──────────────────────────────────────────────────────────────

    def append(self, row):
        """Append *row* to ``events.jsonl`` under a lock.

        Returns True if written, False if dedup (same url exists).
        Raises GitStoreConflict on rebase conflict or after push retries.
        """
        lock_path = self._worktree / self.LOCK_PATH
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        with open(str(lock_path), "w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                self._deliver_event(row.get("url"), row)
                return True
            except _DedupException:
                return False
            except GitStoreConflict:
                raise
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _deliver_event(self, url, row):
        def write():
            events_file = self._worktree / "events.jsonl"
            if url is not None and events_file.exists():
                for line in events_file.read_text().splitlines():
                    if line.strip() and json.loads(line).get("url") == url:
                        raise _DedupException
            with events_file.open("a") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            return "events.jsonl"
        self._deliver(write, f"retro: {row.get('kind', 'event')}")

    def _deliver(self, write, message):
        origin = self._get_origin()
        if origin is None:
            raise GitStoreConflict()
        remote = f"{origin}/{BRANCH_NAME}"
        rollback = None

        def git(*args, check=True):
            result = subprocess.run(["git", "-C", str(self._worktree), *args],
                                    capture_output=True, text=True, timeout=30)
            if check and result.returncode:
                raise GitStoreConflict()
            return result

        def rebase():
            result = git("rebase", remote, check=False)
            if result.returncode:
                git("rebase", "--abort", check=False)
                self._state = "diverged"
                self._notify_owner("⛔ retro: git rebase conflict — event left in outbox.")
                raise GitStoreConflict()

        try:
            git("fetch", origin)
            rebase()
            rollback = git("rev-parse", "HEAD").stdout.strip()
            path = write()
            git("add", "--", path)
            if git("diff", "--cached", "--quiet", check=False).returncode:
                git("commit", "-m", message)
            for attempt in range(3):
                if git("push", origin, BRANCH_NAME, check=False).returncode == 0:
                    self._clear_notified_state()
                    self._owner_notified = False
                    self._state = None
                    return
                if attempt < 2:
                    git("fetch", origin)
                    rebase()
            raise GitStoreConflict()
        except _DedupException:
            raise
        except Exception as error:
            if rollback is not None:
                try:
                    git("rebase", "--abort", check=False)
                    git("reset", "--hard", rollback, check=False)
                except Exception:
                    pass
            if isinstance(error, GitStoreConflict):
                raise
            raise GitStoreConflict() from error

    # ── ledger ──────────────────────────────────────────────────────────────

    def ledger_get(self, key):
        """Read ledger entries from the remote."""
        origin = self._get_origin()
        remote_ref = f"{origin}/{BRANCH_NAME}" if origin else f"origin/{BRANCH_NAME}"
        try:
            subprocess.run(
                ["git", "-C", str(self._worktree), "fetch", origin or "."],
                capture_output=True, text=True, timeout=30,
            )
            result = subprocess.run(
                ["git", "-C", str(self._worktree), "show",
                 f"{remote_ref}:ledger/{key}.jsonl"],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                return []
            rows = []
            for line in result.stdout.strip().splitlines():
                if line.strip():
                    rows.append(json.loads(line))
            return rows
        except Exception:
            return []

    def ledger_put(self, key, entries):
        """Write ledger entries, commit, and push under the lock.

        Goes through the same locked delivery path as ``append``:
        fetch, rebase, commit, push (with retry and rollback).
        Raises GitStoreConflict on any failure path.
        """
        lock_path = self._worktree / self.LOCK_PATH
        with open(str(lock_path), "w") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                self._deliver_ledger(key, entries)
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    def _deliver_ledger(self, key, entries):
        def write():
            ledger_dir = self._worktree / "ledger"
            ledger_dir.mkdir(parents=True, exist_ok=True)
            path = ledger_dir / f"{key}.jsonl"
            with path.open("w") as fh:
                for entry in entries:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return str(path)
        self._deliver(write, f"retro: ledger {key}")

    def _notify_owner(self, text):
        """Send one owner notification via the provided callback.

        Guards against re-notification (persisted state) and exceptions
        from the callback (won't hide GitStoreConflict).
        """
        if not self._owner_notify or self._owner_notified:
            return
        try:
            self._owner_notify(text)
            self._owner_notified = True
            # Persist so a new process knows not to re-notify
            self._notify_file.parent.mkdir(parents=True, exist_ok=True)
            self._notify_file.touch()
        except Exception:
            # Don't let a notify failure hide the GitStoreConflict
            pass

    def _get_origin(self):
        """Return the origin remote name or None."""
        try:
            result = subprocess.run(
                ["git", "-C", str(self._worktree), "remote"],
                capture_output=True, text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip().split()[0]
        except Exception:
            pass
        return None

    # ── read ────────────────────────────────────────────────────────────────

    def read(self, kind=None):
        """Yield rows from the remote (origin/<branch>).

        Fetches first so the caller sees rows from other machines.
        Falls back to the local working tree if fetch fails.
        """
        origin = self._get_origin()
        remote_ref = f"{origin}/{BRANCH_NAME}" if origin else f"origin/{BRANCH_NAME}"
        try:
            subprocess.run(
                ["git", "-C", str(self._worktree), "fetch", origin or "."],
                capture_output=True, text=True, timeout=30,
            )
            result = subprocess.run(
                ["git", "-C", str(self._worktree), "show", f"{remote_ref}:events.jsonl"],
                capture_output=True, text=True,
            )
            if result.returncode == 0:
                for line in result.stdout.strip().splitlines():
                    line = line.strip()
                    if line:
                        row = json.loads(line)
                        if kind is None or row.get("kind") == kind:
                            yield row
                return
        except Exception:
            pass
        # Fallback: read local working tree
        events_file = self._worktree / "events.jsonl"
        if not events_file.exists():
            return
        with events_file.open("r") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    row = json.loads(line)
                    if kind is None or row.get("kind") == kind:
                        yield row

    # ── reports ─────────────────────────────────────────────────────────────

    def report_put(self, name, report):
        """Store a report as an event row."""
        row = {"kind": "report", "name": name, "payload": report}
        self.append(row)

    # ── state ───────────────────────────────────────────────────────────────

    def get_state(self):
        """Return the current store state (``"ok"`` or ``"diverged"``)."""
        return self._state or ("diverged" if self._notify_file.exists() else "ok")
