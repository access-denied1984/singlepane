"""The global event log: `~/.local/state/singlepane/events.jsonl`, the only truth of what the live page is told.

One JSON line per event, `{seq, kind, ...}`, appended by any thread or process through `Log.append` under `fcntl.flock`
on `events.jsonl.lock` (seq = the last line's seq + 1, read under the lock). A journal event carries `(ref, index)`: with
`key` an event already in the log is not appended again. `events.positions.json` (`{ref: next index}`, written by
watch.py after each batch is appended) is the checkpoint: compaction keeps every journal event not yet checkpointed.
A reader asks `after(seq)`: the lines with a larger seq, or `RESET` when its id is older than the oldest kept (or newer than
the log) and it must re-read everything. `stream` turns that into Server-Sent Events.
"""
import bisect
import fcntl
import json
import os
import threading
from pathlib import Path

from .journal import Journal, state_root

RESET = "reset"
FILE, LOCK, POSITIONS = "events.jsonl", "events.jsonl.lock", "events.positions.json"


class Log:
    def __init__(self, state, keep):
        root = Path(state) if state is not None else state_root()
        self.path, self.lock_path, self.positions_path = root / FILE, root / LOCK, root / POSITIONS
        self.keep = keep
        self.mutex = threading.RLock()          # guards the cache below (the flock guards the file between processes)
        self.changed = threading.Condition()
        self.ticks = 0
        self.compact_at = 0
        self.forget()

    def forget(self):
        self.inode, self.offset, self.floor = None, 0, 0
        self.seqs, self.raws = [], []           # seq and the raw line of every line read, in file order
        self.keys, self.next = set(), {}        # (ref, index) in the log; ref -> highest index + 1

    def refresh(self):
        """Read what was appended since the last look (complete lines only); start over when the file was replaced."""
        try:
            found = os.stat(self.path)
        except FileNotFoundError:
            self.forget()
            return
        if found.st_ino != self.inode or found.st_size < self.offset:
            self.forget()
            self.inode = found.st_ino
        if found.st_size == self.offset:
            return
        with open(self.path, "rb") as handle:
            handle.seek(self.offset)
            data = handle.read()
        end = data.rfind(b"\n") + 1
        for raw in data[:end].split(b"\n"):
            try:
                event = json.loads(raw)
                seq = event["seq"]
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
            if self.seqs and seq != self.seqs[-1] + 1 or not self.seqs and seq > 1:
                self.floor = seq - 1            # the lines before the gap were evicted
            self.seqs.append(seq)
            self.raws.append(raw)
            if "ref" in event and "index" in event:
                self.keys.add((event["ref"], event["index"]))
                self.next[event["ref"]] = max(self.next.get(event["ref"], 0), event["index"] + 1)
        self.offset += end

    def append(self, kind, data, key=None):
        """Add one event; returns its seq, or None when `key` = (ref, index) is already in the log."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.mutex:
            lock = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
                try:
                    Journal._cut_torn_tail(fd)
                    self.refresh()
                    if key is not None and tuple(key) in self.keys:
                        return None
                    seq = (self.seqs[-1] if self.seqs else 0) + 1
                    os.write(fd, (json.dumps({"seq": seq, "kind": kind, **data}, ensure_ascii=False) + "\n").encode())
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self.refresh()
                slack = max(self.keep // 10, 10)
                if len(self.seqs) > self.keep + slack and len(self.seqs) >= self.compact_at:
                    self.compact(slack)
            finally:
                os.close(lock)
        with self.changed:
            self.ticks += 1
            self.changed.notify_all()
        return seq

    def compact(self, slack):
        """Evict the oldest lines beyond `keep`, except journal events not yet checkpointed (called under the flock)."""
        checkpoint = self.positions()
        kept = []
        for number, raw in enumerate(self.raws):
            if number < len(self.raws) - self.keep:
                event = json.loads(raw)
                if "index" not in event or event["index"] < checkpoint.get(event["ref"], 0):
                    continue
            kept.append(raw)
        if len(kept) == len(self.raws):
            self.compact_at = len(self.raws) + slack      # all protected: try again after `slack` more lines
            return
        temporary = self.path.with_name(self.path.name + ".tmp")
        with open(temporary, "wb") as handle:
            handle.write(b"".join(raw + b"\n" for raw in kept))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)
        self.forget()
        self.refresh()
        self.compact_at = 0

    def last(self):
        with self.mutex:
            self.refresh()
            return self.seqs[-1] if self.seqs else 0

    def after(self, seq):
        """The events with a seq larger than `seq`, oldest first; `RESET` when `seq` is older than the oldest kept or newer than the log."""
        with self.mutex:
            self.refresh()
            if seq > (self.seqs[-1] if self.seqs else 0) or seq < self.floor:
                return RESET
            return [json.loads(raw) for raw in self.raws[bisect.bisect_right(self.seqs, seq):]]

    def next_indexes(self):
        """`{ref: highest journal index in the log + 1}`."""
        with self.mutex:
            self.refresh()
            return dict(self.next)

    def positions(self):
        try:
            return json.loads(self.positions_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def save_positions(self, positions):
        self.positions_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.positions_path.with_name(self.positions_path.name + ".tmp")
        with open(temporary, "w") as handle:
            json.dump(positions, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.positions_path)

    def wait(self, ticks, timeout):
        """Sleep until an append of this process (the count of `ticks` moved) or `timeout` seconds."""
        with self.changed:
            self.changed.wait_for(lambda: self.ticks != ticks, timeout)


def frame(event):
    return f"id: {event['seq']}\nevent: {event['kind']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()


def stream(log, last_id, *, keepalive, interval, clock, closing, wait=None):
    """The bytes of one Server-Sent Events response: the lines after `last_id` (all of them are new when it is None, then
    live ones), `reset` when the id is too old, and a `: keepalive` comment every `keepalive` seconds of silence."""
    wait = wait or log.wait
    cursor = log.last() if last_id is None else last_id
    quiet_since = clock()
    while not closing():
        ticks = log.ticks
        found = log.after(cursor)
        if found == RESET:
            cursor = log.last()
            yield f"id: {cursor}\nevent: reset\ndata: {{}}\n\n".encode()
            quiet_since = clock()
            continue
        for event in found:
            cursor = event["seq"]
            yield frame(event)
            quiet_since = clock()
        if not found:
            if clock() - quiet_since >= keepalive:
                yield b": keepalive\n\n"
                quiet_since = clock()
            wait(ticks, interval)
