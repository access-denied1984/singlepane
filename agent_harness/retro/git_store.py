"""Git-based adapter for the retro store.

Events are stored as a single ``events.jsonl`` file tracked in a git
repository.  The adapter works on a local clone of the bare repo.

Each ``append`` performs a locked write:
    1. Acquire an ``flock`` on ``.retro.lock`` (prevents two machines
       writing at the same time).
    2. ``git fetch`` the origin to get any new commits.
    3. ``git rebase origin/<branch>`` on top of own unpushed commits.
       * If rebase succeeds, push.
       * If rebase conflicts → ``rebase --abort``, ``reset --hard``,
         set state to ``"diverged"`` (persisted), leave the event in
         the outbox, and send one owner message (via ``owner_notify``
         callback, wired by the harness).
    4. On push refusal, refetch+rebase and retry up to 3 times.
       After each failure, ``reset --hard origin/<branch>`` to avoid
       duplicating local commits.  After 3 failures raise
       ``GitStoreConflict`` (event stays in outbox).

When the store is first created, an initial ``events.jsonl`` with a
placeholder commit is made.
"""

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
                self._deliver_row(row)
                return True
            except _DedupException:
                return False
            except GitStoreConflict:
                raise
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _deliver_row(self, row):
        """Perform fetch → rebase → dedup → append → push under the lock."""
        events_file = self._worktree / "events.jsonl"
        origin = self._get_origin()
        if origin is None:
            raise GitStoreConflict(events_file)

        remote_branch = f"{origin}/{BRANCH_NAME}"

        # 1. Fetch origin
        fetch = subprocess.run(
            ["git", "-C", str(self._worktree), "fetch", origin],
            capture_output=True, text=True, timeout=30,
        )
        if fetch.returncode != 0:
            raise GitStoreConflict(events_file)

        # 2. Rebase on top of origin (skip if already at origin/<branch>)
        head_res = subprocess.run(
            ["git", "-C", str(self._worktree), "rev-parse", "HEAD"],
            capture_output=True, text=True,
        )
        origin_res = subprocess.run(
            ["git", "-C", str(self._worktree), "rev-parse", remote_branch],
            capture_output=True, text=True,
        )
        if head_res.returncode != 0 or origin_res.returncode != 0:
            raise GitStoreConflict(events_file)

        if head_res.stdout.strip() != origin_res.stdout.strip():
            rebase = subprocess.run(
                ["git", "-C", str(self._worktree), "rebase", remote_branch],
                capture_output=True, text=True, timeout=30,
            )
            if rebase.returncode != 0:
                subprocess.run(
                    ["git", "-C", str(self._worktree), "rebase", "--abort"],
                    capture_output=True, text=True,
                )
                # Reset to origin to avoid duplicating local commits
                subprocess.run(
                    ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
                    capture_output=True, text=True,
                )
                self._state = "diverged"
                self._notify_owner(
                    "⛔ retro: git rebase conflict — events may be "
                    "incomplete. Event left in outbox for retry."
                )
                raise GitStoreConflict(events_file)

        # 3. Dedup by url AGAINST REMOTE (after fetch/rebase)
        url = row.get("url")
        if url is not None:
            # Read from the fetched origin to check remote state
            try:
                result = subprocess.run(
                    ["git", "-C", str(self._worktree), "show",
                     f"{remote_branch}:events.jsonl"],
                    capture_output=True, text=True,
                )
                if result.returncode == 0:
                    for line in result.stdout.strip().splitlines():
                        line = line.strip()
                        if line:
                            try:
                                existing = json.loads(line)
                                if existing.get("url") == url:
                                    raise _DedupException  # already in remote
                            except (json.JSONDecodeError, ValueError):
                                continue
            except _DedupException:
                raise
            except Exception:
                pass  # if we can't check remote, proceed anyway

        # 4. Append the row
        with events_file.open("a") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

        # 5. Commit the appended row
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

        # 6. Push (retry up to 3 times, refetching and rebasing between retries)
        for attempt in range(3):
            push = subprocess.run(
                ["git", "-C", str(self._worktree), "push",
                 origin, BRANCH_NAME],
                capture_output=True, text=True, timeout=30,
            )
            if push.returncode == 0:
                # Success — clear notified state and return
                self._clear_notified_state()
                return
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
                    # Reset to origin on failure path too
                    subprocess.run(
                        ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
                        capture_output=True, text=True,
                    )
                    self._state = "diverged"
                    self._notify_owner(
                        "⛔ retro: git rebase conflict during push retry — "
                        "event left in outbox."
                    )
                    raise GitStoreConflict(events_file)
                # After successful rebase, the local commits are already
                # on top of origin/master — no reset needed.


        # After 3 failed pushes: reset to origin, leave event in outbox
        subprocess.run(
            ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
            capture_output=True, text=True,
        )
        self._state = "diverged"
        self._notify_owner(
            "⛔ retro: push refused after 3 retries — event in outbox."
        )
        raise GitStoreConflict(events_file)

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
        fetch, rebase, dedup, commit, push (with retry and rollback).
        """
        lock_path = self._worktree / self.LOCK_PATH
        with open(str(lock_path), "w") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                self._ledger_put_locked(key, entries)
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    def _ledger_put_locked(self, key, entries):
        """Write ledger entries, commit, and push (lock held)."""
        origin = self._get_origin()
        if origin is None:
            return

        remote_branch = f"{origin}/{BRANCH_NAME}"

        # 1. Fetch
        fetch = subprocess.run(
            ["git", "-C", str(self._worktree), "fetch", origin],
            capture_output=True, text=True, timeout=30,
        )
        if fetch.returncode != 0:
            return

        # 2. Rebase
        head_res = subprocess.run(
            ["git", "-C", str(self._worktree), "rev-parse", "HEAD"],
            capture_output=True, text=True,
        )
        origin_res = subprocess.run(
            ["git", "-C", str(self._worktree), "rev-parse", remote_branch],
            capture_output=True, text=True,
        )
        if head_res.returncode != 0 or origin_res.returncode != 0:
            return

        if head_res.stdout.strip() != origin_res.stdout.strip():
            rebase = subprocess.run(
                ["git", "-C", str(self._worktree), "rebase", remote_branch],
                capture_output=True, text=True, timeout=30,
            )
            if rebase.returncode != 0:
                subprocess.run(
                    ["git", "-C", str(self._worktree), "rebase", "--abort"],
                    capture_output=True, text=True,
                )
                subprocess.run(
                    ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
                    capture_output=True, text=True,
                )
                return

        # 3. Write the ledger file
        ledger_dir = self._worktree / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        path = ledger_dir / f"{key}.jsonl"
        with path.open("w") as fh:
            for entry in entries:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        # 4. Commit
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

        # 5. Push with retry (same pattern as append)
        for attempt in range(3):
            push = subprocess.run(
                ["git", "-C", str(self._worktree), "push", origin, BRANCH_NAME],
                capture_output=True, text=True, timeout=30,
            )
            if push.returncode == 0:
                self._clear_notified_state()
                return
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
                    subprocess.run(
                        ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
                        capture_output=True, text=True,
                    )
                    return
                # Reset before retrying push
                subprocess.run(
                    ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
                    capture_output=True, text=True,
                )

        # 3 failures: reset to origin
        subprocess.run(
            ["git", "-C", str(self._worktree), "reset", "--hard", remote_branch],
            capture_output=True, text=True,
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
