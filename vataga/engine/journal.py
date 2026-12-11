"""The journal of one reference: append-only JSON lines, the only record of what happened (the engine keeps no other state).

One file per repository and task: `~/.local/state/vataga/journal/<repository>/<task>.jsonl` (under `$XDG_STATE_HOME`
when it is set). An entry is an object; the engine's own are `{step, result, head, source}` (see interpret.py), `at` is added
on append. An append is one `write` of one whole line on a file opened for append, under a lock, so concurrent writers
never interleave; a last line cut short is dropped by the next append (under the lock) and ignored by a reader.
"""
import fcntl
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path



def state_root():
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "vataga"


NOTICES = "0"       # the journal of a repository's own notices and starting points: no reference
_KNOWN = {}         # path -> (the file's stamp, its entries) as `Journal.listed` last read them


class Journal:
    def __init__(self, repository, name, root=None, first=None):
        self.first = first      # the entry a journal that does not exist yet begins with (`{workflow}`); None: none
        self.path = Path(root) if root is not None else state_root()
        self.path = self.path / "journal" / repository / f"{name}.jsonl"

    @staticmethod
    def all(root=None, notices=False):
        """`[(repository, name)]` of every journal under `root`: the repository's name may hold a slash, `name` is the file stem
        (`<prefix><id>`, see refs.py). Journal 0 of a repository is the daemon's own notices: listed only with `notices`."""
        base = (Path(root) if root is not None else state_root()) / "journal"
        found = [(str(file.parent.relative_to(base)), file.stem) for file in base.rglob("*.jsonl")
                 if notices or file.stem != NOTICES]
        return sorted(found, key=lambda pair: (pair[0], (0, int(pair[1])) if re.fullmatch(r"\d+", pair[1]) else (1, pair[1])))

    def append(self, entry, only_new=False):
        """Add one entry (a dict) at the end; returns it with its time. With `only_new` the journal must not exist yet (nor be empty):
        under the lock, one of two writers of the same journal adds its entry and the other gets None."""
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entry = {**entry, "at": at}
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._cut_torn_tail(fd)
            if only_new and os.fstat(fd).st_size:
                return None
            if self.first and not os.fstat(fd).st_size:
                line = (json.dumps({**self.first, "at": at}, ensure_ascii=False) + "\n").encode() + line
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

    def listed(self):
        """`read` for the lists: a file that did not change since the last call is not read again. The entries are shared between
        the callers, which change none of them."""
        try:
            found = self.path.stat()
        except FileNotFoundError:
            _KNOWN.pop(self.path, None)
            return []
        stamp = (found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)      # taken before the read: a later append shows
        known = _KNOWN.get(self.path)
        if known is None or known[0] != stamp:
            known = _KNOWN[self.path] = (stamp, self.read())
        return list(known[1])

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


class ReplicaWrite(Exception):
    """A replica journal cannot be written by this daemon."""


class ReadOnly(Journal):
    def append(self, entry, only_new=False):
        raise ReplicaWrite(f"replica journal is read-only: {self.path}")
