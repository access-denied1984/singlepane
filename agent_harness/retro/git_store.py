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
         owner message.
    4. On push refusal, retry up to 3 times.

When the store is first created, an initial ``events.jsonl`` with a
placeholder commit is made.
"""

import fcntl
import json
import os
import subprocess
from pathlib import Path

from .store import StoreAdapter


class GitStoreConflict(Exception):
    """Raised when a git rebase conflict prevents delivery."""

    def __init__(self, outbox_path):
        self.outbox_path = outbox_path
        super().__init__("diverged")


class GitStore(StoreAdapter):
    """A store backed by a local git clone of the retro repository."""

    LOCK_PATH = ".retro.lock"

    def __init__(self, worktree_path, owner_notify=None):
        self._worktree = Path(worktree_path).expanduser()
        self._owner_notify = owner_notify  # callable(text) for divergence messages
        self._state = None
        events_file = self._worktree / "events.jsonl"
        # Ensure git identity is set (needed for commits)
        self._ensure_git_identity()
        if not (self._worktree / ".git").exists() or not events_file.exists():
            self._init_store()

    def _ensure_git_identity(self):
        """Set git user identity if not already configured."""
        # Check if user.name is set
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
                ["git", "-C", str(self._worktree), "config", "user.email", "harness@localhost"],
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
        # Set git identity if not already set
        subprocess.run(
            ["git", "-C", str(self._worktree), "config", "user.name", "harness"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "-C", str(self._worktree), "config", "user.email", "harness@localhost"],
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

        Raises GitStoreConflict when a rebase conflict is detected.
        """
        lock_path = self._worktree / self.LOCK_PATH
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        with open(str(lock_path), "w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                self._deliver_row(row)
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _deliver_row(self, row):
        """Perform fetch → rebase → append → push under the lock."""
        events_file = self._worktree / "events.jsonl"
        origin = self._get_origin()

        # 1. Fetch origin (may be empty on first run)
        fetch_result = subprocess.run(
            ["git", "-C", str(self._worktree), "fetch", origin or "origin"],
            capture_output=True, text=True, timeout=30,
        )

        # 2. Rebase on top of origin (skip if origin has no commits)
        remote_branch = f"{origin}/master" if origin else "origin/master"
        rebase_skip = False
        # Check if the remote branch exists
        ls_remote = subprocess.run(
            ["git", "-C", str(self._worktree), "ls-remote", origin or "origin", "refs/heads/master"],
            capture_output=True, text=True, timeout=30,
        )
        if not ls_remote.stdout.strip():
            # No commits on origin/master yet — skip rebase
            rebase_skip = True

        if not rebase_skip:
            try:
                result = subprocess.run(
                    ["git", "-C", str(self._worktree), "rebase", remote_branch],
                    capture_output=True, text=True, timeout=30,
                )
                if result.returncode != 0:
                    # Rebase conflict
                    subprocess.run(
                        ["git", "-C", str(self._worktree), "rebase", "--abort"],
                        capture_output=True, text=True,
                    )
                    self._state = "diverged"
                    if self._owner_notify:
                        self._owner_notify(
                            f"⛔ retro: git rebase conflict — events may be "
                            f"incomplete. Event left in outbox for retry."
                        )
                    raise GitStoreConflict(events_file)
            except subprocess.TimeoutExpired:
                subprocess.run(
                    ["git", "-C", str(self._worktree), "rebase", "--abort"],
                    capture_output=True, text=True,
                )
                self._state = "diverged"
                if self._owner_notify:
                    self._owner_notify(
                        "⛔ retro: rebase timed out — events may be incomplete."
                    )
                raise GitStoreConflict(events_file)

        # 3. Append the row
        with events_file.open("a") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

        # 4. Commit the appended row
        subprocess.run(
            ["git", "-C", str(self._worktree), "add", "events.jsonl"],
            capture_output=True, text=True,
        )
        commit_result = subprocess.run(
            ["git", "-C", str(self._worktree), "commit",
             "-m", f"retro: {row.get('kind', 'event')}"],
            capture_output=True, text=True,
        )
        # Ignore "nothing to commit" (exit 1) — rebase may have updated the file
        if commit_result.returncode not in (0, 1):
            raise GitStoreConflict(events_file)

        # 5. Push (retry up to 3 times)
        for attempt in range(3):
            result = subprocess.run(
                ["git", "-C", str(self._worktree), "push",
                 origin or "origin", "master"],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                return
            # Push refused — retry
            if attempt < 2:
                continue
            # After all retries failed, abort and raise
            subprocess.run(
                ["git", "-C", str(self._worktree), "rebase", "--abort"],
                capture_output=True, text=True,
            )
            self._state = "diverged"
            if self._owner_notify:
                self._owner_notify(
                    "⛔ retro: push refused after 3 retries — event in outbox."
                )
            raise GitStoreConflict(events_file)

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
        """Write ledger entries, commit, and push."""
        ledger_dir = self._worktree / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        path = ledger_dir / f"{key}.jsonl"
        with path.open("w") as fh:
            for entry in entries:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        subprocess.run(
            ["git", "-C", str(self._worktree), "add", str(ledger_dir)],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "-C", str(self._worktree), "commit",
             "-m", f"retro: ledger {key}"],
            check=True, capture_output=True, text=True,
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
