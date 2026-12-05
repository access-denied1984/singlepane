"""Looks at the journals of every process and turns each new line into an event of the log (events.py).

A line is new when its index is at or beyond the watcher's position of its journal. On start the position of a journal is
`max(checkpoint in events.positions.json, highest index of it in the log + 1)`, so a crash between the log append and the
checkpoint can neither lose nor repeat a line. `changes()` only reads; `publish` appends each change to the log first and
only then advances the positions and writes the checkpoint. A journal the watcher has never been told of (the very first
start: no log, no checkpoint) starts at its current end: what happened before the log is not an event.
"""
import heapq
import json
from pathlib import Path

from .events import Log
from .journal import Journal, state_root


class Watcher:
    def __init__(self, state):
        self.state = Path(state) if state is not None else state_root()
        self.log = Log(self.state, 0)           # only reads the log and its checkpoint; appends go to the log given to `publish`
        virgin = not self.log.path.exists() and not self.log.positions_path.exists()
        self.next = {ref: int(index) for ref, index in self.log.positions().items()}
        for ref, index in self.log.next_indexes().items():
            self.next[ref] = max(self.next.get(ref, 0), index)
        self.cursor = {}                        # ref -> (byte offset, index) just after the last committed line
        self.pending = {}                       # (ref, index) -> byte offset after that line
        if virgin:
            for ref, task in self.journals():
                self.next[ref] = sum(1 for _ in self.scan(ref, task, 0))
            self.log.save_positions(self.next)

    def journals(self):
        return [(f"{repository}#{number}", (repository, number)) for repository, number in Journal.tasks(self.state)]

    def scan(self, ref, task, floor):
        """`(index, entry, end offset)` of every complete line from the cursor on whose index is at least `floor`."""
        return self.read(ref, Journal(task[0], task[1], self.state).path, floor)

    def read(self, ref, path, floor):
        offset, index = self.cursor.get(ref, (0, 0))
        try:
            with open(path, "rb") as handle:
                if handle.seek(0, 2) < offset:
                    offset, index = 0, 0
                handle.seek(offset)
                data = handle.read()
        except FileNotFoundError:
            return
        end = data.rfind(b"\n") + 1             # a last line without its newline is still being written
        position = offset
        for raw in data[:end].split(b"\n")[:-1]:
            position += len(raw) + 1
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if index >= floor:
                yield index, entry, position
            index += 1

    def changes(self):
        """`[(ref, index, entry)]`, the new complete journal lines, per journal in order, oldest first overall."""
        lists = []
        self.pending = {}
        for ref, task in self.journals():
            floor = self.next.get(ref, 0)
            found = []
            for index, entry, end in self.scan(ref, task, 0):
                if index < floor:
                    self.cursor[ref] = (end, index + 1)         # already committed: never read again
                    continue
                found.append((ref, index, entry))
                self.pending[(ref, index)] = end
            lists.append(found)
        return list(heapq.merge(*lists, key=lambda change: (change[2].get("at", ""), change[0])))

    def done(self, batch):
        """The batch is in the log: advance the positions in memory, then write the checkpoint."""
        for ref, index, _ in batch:
            self.next[ref] = max(self.next.get(ref, 0), index + 1)
            self.cursor[ref] = (self.pending[(ref, index)], index + 1)
        if batch:
            self.log.save_positions(self.next)

    def publish(self, log):
        """Append every change to `log` (an event already in it is skipped), then checkpoint. Returns the batch."""
        batch = self.changes()
        for ref, index, entry in batch:
            log.append("journal", {"ref": ref, "index": index, "entry": entry}, key=(ref, index))
        self.done(batch)
        return batch


def run(watcher, log, stop, interval, report=print, seen=None):
    """Publish every `interval` seconds until `stop` (a threading.Event) is set; `seen(batch)` is told of each non-empty batch."""
    while not stop.wait(interval):
        try:
            batch = watcher.publish(log)
            if batch and seen is not None:
                seen(batch)
        except Exception as error:      # a failing look must not end the watching
            report(f"engine: event log: {error!r}")
