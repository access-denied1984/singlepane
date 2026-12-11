"""Transfer complete journal lines using byte offsets and fair rotation."""
import os
import re
from pathlib import Path

from ..journal import Journal
from . import store


def root_of(state, machine):
    return Path(state) / 'fleet' / 'replica' / machine


def roots(state):
    base = Path(state) / 'fleet' / 'replica'
    machines = sorted(path for path in base.iterdir() if path.is_dir()) if base.is_dir() else []
    return [('', Path(state)), *((path.name, path) for path in machines)]


def pending(state, acked: dict, limit: int) -> list[dict]:
    journals = Journal.all(state, notices=True)
    if not journals:
        return []
    with store.locked(state) as folder:
        cursor = store.read(folder, 'replica-cursor.json', '')
        refs = [f'{repository}#{name}' for repository, name in journals]
        start = (refs.index(cursor) + 1) % len(refs) if cursor in refs else 0
        ordered = journals[start:] + journals[:start]
        batch, used, last = [], 0, None
        for repository, name in ordered:
            full = False
            reference = f'{repository}#{name}'
            offset = acked.get(reference, 0)
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                offset = 0
            path = Journal(repository, name, state).path
            try:
                with path.open('rb') as file:
                    file.seek(offset)
                    lines = []
                    while line := file.readline():
                        if not line.endswith(b'\n'):
                            break
                        if used + len(line) > limit and used:
                            full = True
                            break
                        lines.append(line.decode('utf-8'))
                        used += len(line)
                        if used >= limit:
                            break
            except FileNotFoundError:
                continue
            if lines:
                batch.append({'repository': repository, 'name': name, 'offset': offset, 'lines': lines})
                last = reference
            if full or used >= limit:
                break
        if last is not None:
            store.write(folder, 'replica-cursor.json', last)
        return batch


def append(state, machine: str, batch: list[dict]) -> dict[str, int]:
    """Append only at the replica's current size; report that size even on mismatch."""
    if not isinstance(machine, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', machine):
        return {}
    acks = {}
    with store.locked(state):
        for item in batch if isinstance(batch, list) else []:
            if not isinstance(item, dict):
                continue
            repository, name, offset, lines = (item.get(key) for key in ('repository', 'name', 'offset', 'lines'))
            if (not isinstance(repository, str) or not repository or
                any(part in ('', '.', '..') for part in repository.split('/')) or
                not isinstance(name, str) or not name or name in ('.', '..') or '/' in name or
                not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or
                not isinstance(lines, list) or any(not isinstance(line, str) or not line.endswith('\n') or '\n' in line[:-1] for line in lines)):
                continue
            path = Journal(repository, name, root_of(state, machine)).path
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a+b') as file:
                size = file.tell()
                if size:
                    file.seek(size - 1)
                    if file.read(1) != b'\n':
                        # A crash may leave a partial line, even inside a UTF-8 character.
                        while size:
                            start = max(0, size - 4096)
                            file.seek(start)
                            chunk = file.read(size - start)
                            newline = chunk.rfind(b'\n')
                            if newline != -1:
                                size = start + newline + 1
                                break
                            size = start
                        file.truncate(size)
                        file.flush()
                        os.fsync(file.fileno())
                if size == offset:
                    file.write(''.join(lines).encode('utf-8'))
                    file.flush()
                    os.fsync(file.fileno())
                    size = file.tell()
            acks[f'{repository}#{name}'] = size
    return acks
