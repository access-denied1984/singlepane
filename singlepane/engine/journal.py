"""The journal of one task: append-only JSON lines, the only record of what happened (the engine keeps no other state).

One file per repository and task: `~/.local/state/singlepane/journal/<repository>/<task>.jsonl` (under `$XDG_STATE_HOME`
when it is set). An entry is an object; the engine's own are `{step, result, head, source}` (see decide.py), `at` is added
on append. An append is one `write` of one whole line on a file opened for append, under a lock, so concurrent writers
never interleave; a last line cut short is dropped by the next append (under the lock) and ignored by a reader.
"""
import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path


def state_root():
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "singlepane"


class Journal:
    def __init__(self, repository, task, root=None):
        self.path = Path(root) if root is not None else state_root()
        self.path = self.path / "journal" / repository / f"{task}.jsonl"

    @staticmethod
    def tasks(root=None, notices=False):
        """`[(repository, task)]` of every journal under `root`: the repository's name may hold a slash. Journal 0 of a
        repository is the daemon's own notices (no task): listed only with `notices`."""
        base = (Path(root) if root is not None else state_root()) / "journal"
        return sorted((str(file.parent.relative_to(base)), int(file.stem)) for file in base.rglob("*.jsonl")
                      if file.stem.isdigit() and (notices or int(file.stem) > 0))

    def append(self, entry):
        """Add one entry (a dict) at the end; returns it with its time."""
        entry = {**entry, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._cut_torn_tail(fd)
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        return entry

    @staticmethod
    def _cut_torn_tail(fd):
        """Drop a last line cut short by a crash, so the new line starts clean and no middle line is ever corrupt."""
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            os.ftruncate(fd, os.pread(fd, size, 0).rfind(b"\n") + 1)

    def read(self):
        """Every entry, oldest first; [] before the first append."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        lines = text.split("\n")
        entries = []
        for number, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                if number == len(lines) - 1:      # a write cut short at the end
                    break
                raise ValueError(f"{self.path}: line {number + 1} is not JSON")
        return entries
