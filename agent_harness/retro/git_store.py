"""Git-based adapter for the retro store.

Events are stored as a single ``events.jsonl`` file tracked in a git
repository.  The adapter works on a local clone of the bare repo.

Each ``append`` performs a locked write:
    1. Acquire an ``flock`` on ``.retro.lock`` (prevents two machines
       writing at the same time).
    2. ``git fetch`` the origin to get any new commits.
    3. ``git rebase origin/master`` on top of own unpushed commits.
       * If rebase succeeds, push.
       * If rebase conflicts → ``rebase --abort``, set state to
         ``"diverged"``, leave the event in the outbox, and send one
         owner message (via ``owner_notify`` callable).
    4. On push refusal, refetch+rebase and retry up to 3 times.
       After 3 failures reset to origin/master and raise
       ``GitStoreConflict`` (event stays in outbox).

When the store is first created, an initial ``events.jsonl`` with a
placeholder commit is made.
"""

import fcntl
import json
import subprocess
from pathlib import Path

from .store import StoreAdapter


class GitStoreConflict(Exception):
    """Raised when a git rebase conflict prevents delivery."""

    def __init__(self, outbox_path=None):
        self.outbox_path = outbox_path
        super().__init__("diverged")


class GitStore(StoreAdapter):
    """A store backed by a local git clone of the retro repository."""

    LOCK_PATH = ".retro.lock"

    def __init__(self, worktree_path, owner_notify=None):
        self._worktree = Path(worktree_path).expanduser()
        self._owner_notify = owner_notify
        self._state = None
        self._owner_notified = False
        events_file = self._worktree / "events.jsonl"
        self._ensure_git_identity()
        if not (self._worktree / ".git").exists() or not events_file.exists():
            self._init_store()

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
        # Dedup by url before committing
        url = row.get("url")
        if url is not None:
            for existing in self.read():
                if existing.get("url") == url:
                    return False

        lock_path = self._worktree / self.LOCK_PATH
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        with open(str(lock_path), "w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                self._deliver_row(row)
                return True
            except GitStoreConflict:
                raise
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _deliver_row(self, row):
        """Perform fetch → rebase → append → push under the lock."""
        events_file = self._worktree / "events.jsonl"
        origin = self._get_origin()
        if origin is None:
            raise GitStoreConflict(events_file)

        # 1. Fetch origin
        fetch = subprocess.run(
            ["git", "-C", str(self._worktree), "fetch", origin],
            capture_output=True, text=True, timeout=30,
        )
        if fetch.returncode != 0:
            raise GitStoreConflict(events_file)

        # 2. Rebase on top of origin (skip if already at origin/master)
        remote_branch = f"{origin}/master"
        # Check if we need to rebase at all
        head_res = subprocess.run(
            ["git", "-C", str(self._worktree), "rev-parse", "HEAD"],
            capture_output=True, text=True,
        )
        origin_res = subprocess.run(
            ["git", "-C", str(self._worktree), "rev-parse", remote_branch],
            capture_output=True, text=True,
        )
        # If origin/master doesn't exist (empty bare repo), no rebase needed
        if (head_res.returncode == 0 and origin_res.returncode == 0
                and head_res.stdout.strip() != origin_res.stdout.strip()):
            rebase = subprocess.run(
                ["git", "-C", str(self._worktree), "rebase", remote_branch],
                capture_output=True, text=True, timeout=30,
            )
            if rebase.returncode != 0:
                subprocess.run(
                    ["git", "-C", str(self._worktree), "rebase", "--abort"],
                    capture_output=True, text=True,
                )
                self._state = "diverged"
                self._notify_owner("⛔ retro: git rebase conflict — events may be "
                                   "incomplete. Event left in outbox for retry.")
                raise GitStoreConflict(events_file)

        # 3. Append the row
        with events_file.open("a") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

        # 4. Commit the appended row
        subprocess.run(
            ["git", "-C", str(self._worktree), "add", "events.jsonl"],
            capture_output=True, text=True,
        )
        commit = subprocess.run(
            ["git", "-C", str(self._worktree), "commit",
             "-m", f"retro: {row.get('kind', 'event')}"],
            capture_output=True, text=True,
        )
        # Exit 1 = nothing to commit (rebase updated the file); treat as success
        if commit.returncode not in (0, 1):
            raise GitStoreConflict(events_file)

        # 5. Push (retry up to 3 times, refetching and rebasing between retries)
        for attempt in range(3):
            push = subprocess.run(
                ["git", "-C", str(self._worktree), "push",
                 origin, "master"],
                capture_output=True, text=True, timeout=30,
            )
            if push.returncode == 0:
                return  # success
            # Push refused — refetch and rebase before retry
            if attempt < 2:
                refetch = subprocess.run(
                    ["git", "-C", str(self._worktree), "fetch", origin],
                    capture_output=True, text=True, timeout=30,
                )
                if refetch.returncode != 0:
                    continue
                rebase2 = subprocess.run(
                    ["git", "-C", str(self._worktree), "rebase", remote_branch],
                    capture_output=True, text=True, timeout=30,
                )
                if rebase2.returncode != 0:
                    subprocess.run(
                        ["git", "-C", str(self._worktree), "rebase", "--abort"],
                        capture_output=True, text=True,
                    )
                    self._state = "diverged"
                    self._notify_owner("⛔ retro: git rebase conflict during push retry — "
                                       "event left in outbox.")
                    raise GitStoreConflict(events_file)

        # After 3 failed pushes: reset to origin, leave event in outbox
        self._state = "diverged"
        self._notify_owner("⛔ retro: push refused after 3 retries — event in outbox.")
        subprocess.run(
            ["git", "-C", str(self._worktree), "reset", "--hard",
             f"{origin}/master"],
            capture_output=True, text=True,
        )
        raise GitStoreConflict(events_file)

    def _notify_owner(self, text):
        """Send one owner notification via the provided callback."""
        if not self._owner_notify or self._owner_notified:
            return
        self._owner_notify(text)
        self._owner_notified = True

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
        """Yield rows from the local events.jsonl."""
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

    # ── ledger ──────────────────────────────────────────────────────────────

    def ledger_get(self, key):
        """Read ledger entries from a committed file."""
        try:
            result = subprocess.run(
                ["git", "-C", str(self._worktree), "show",
                 f"master:ledger/{key}.jsonl"],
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
        """Write ledger entries, commit, and push under the lock."""
        # Must be called under the lock in append's context; for direct use
        # we re-acquire the lock.
        lock_path = self._worktree / self.LOCK_PATH
        with open(str(lock_path), "w") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                self._ledger_put_unlocked(key, entries)
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    def _ledger_put_unlocked(self, key, entries):
        """Write ledger entries, commit, and push (no lock held)."""
        ledger_dir = self._worktree / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        path = ledger_dir / f"{key}.jsonl"
        with path.open("w") as fh:
            for entry in entries:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        subprocess.run(
            ["git", "-C", str(self._worktree), "add", str(ledger_dir)],
            capture_output=True, text=True,
        )
        commit = subprocess.run(
            ["git", "-C", str(self._worktree), "commit",
             "-m", f"retro: ledger {key}"],
            capture_output=True, text=True,
        )
        if commit.returncode not in (0, 1):
            return
        origin = self._get_origin()
        if origin:
            subprocess.run(
                ["git", "-C", str(self._worktree), "push", origin, "master"],
                capture_output=True, text=True, timeout=30,
            )

    # ── reports ─────────────────────────────────────────────────────────────

    def report_put(self, name, report):
        """Store a report as an event row."""
        row = {"kind": "report", "name": name, "payload": report}
        self.append(row)

    # ── state ───────────────────────────────────────────────────────────────

    def get_state(self):
        """Return the current store state (``"ok"`` or ``"diverged"``)."""
        return self._state or "ok"
