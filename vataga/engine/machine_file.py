"""Edits of the machine's `engine.toml` by the program (`PUT /api/queue`, `engine setup`): the keys of one table (`[queue]`
unless a `table` is named), the rest of the file left byte for byte (comments, order, other tables).

`apply` edits the text of the file for any key (`Change`), line by line, and proves the result before it is returned;
`transaction` writes such a text only when the file is still the version the caller read.

`set_values` runs under `fcntl.flock` on `<file>.lock`, so cooperating writers (the API, `engine setup`) never edit at
once. Inside the lock it reads the text and its sha256, rewrites only the given `[queue]` keys, writes a temporary file
and compares the sha256 of the file once more right before `os.replace`; a changed file is read again and the edit
redone, `Busy` after `retries` such rounds.

The window that remains: an editor (not cooperating, it does not take the lock) that writes between that last compare
and the `os.replace` is overwritten by our file, which lacks its change. It is a few microseconds wide and cannot be
closed with a rename.
"""
import copy
import fcntl
import hashlib
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

TABLE = "queue"
BARE = re.compile(r"[A-Za-z0-9_-]+")
ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r", "\b": "\\b", "\f": "\\f"}


class Busy(Exception):
    """The file changed under every one of the `retries` attempts."""


class Unsupported(Exception):
    """The edit of `key` cannot be proven on this file; it has to be made by hand."""

    def __init__(self, key):
        super().__init__(f"edit {key} in engine.toml by hand")
        self.key = key


class Stale(Exception):
    """The file is not the version the caller read; `current` is its sha256."""

    def __init__(self, current):
        super().__init__("engine.toml changed")
        self.current = current


@dataclass(frozen=True)
class Change:
    key: tuple
    value: object = None
    remove: bool = False


def key_text(segments):
    return ".".join(part if BARE.fullmatch(part) else string(part) for part in segments)


def string(text):
    out = []
    for char in text:
        if char in ESCAPES:
            out.append(ESCAPES[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{key_text((key,))} = {toml_value(item)}" for key, item in value.items()) + " }" if value else "{}"
    raise TypeError(f"cannot write {value!r} to a settings file")


def value_end(text, start):
    """The index just after the TOML value that begins at `start` (strings, brackets and braces are followed; a comment or
    the end of the line outside them ends it); trailing blanks are not part of it."""
    depth, index = 0, start
    while index < len(text):
        char = text[index]
        if char in "\"'":
            if text.startswith(char * 3, index):
                close = index + 3
                while True:
                    close = text.find(char * 3, close)
                    if close < 0:
                        return len(text)
                    if char == '"' and text[close - 1] == "\\" and (len(text[:close]) - len(text[:close].rstrip("\\"))) % 2:
                        close += 1
                        continue
                    break
                index = close + 3
                while index < len(text) and text[index] == char:
                    index += 1
                continue
            index += 1
            while index < len(text) and text[index] != char and text[index] != "\n":
                index += 2 if char == '"' and text[index] == "\\" else 1
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "#":
            if depth == 0:
                break
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
            continue
        elif char == "\n" and depth <= 0:
            break
        index += 1
    return len(text[start:index].rstrip()) + start


def parse_key(text, index):
    """(segments, index after them) of the dotted key at `index`, or None."""
    parts = []
    while True:
        while index < len(text) and text[index] in " \t":
            index += 1
        if index < len(text) and text[index] in "\"'":
            quote, end = text[index], index + 1
            while end < len(text) and text[end] != quote and text[end] != "\n":
                end += 2 if quote == '"' and text[end] == "\\" else 1
            if end >= len(text) or text[end] != quote:
                return None
            try:
                parts.append(next(iter(tomllib.loads(text[index:end + 1] + "=0"))))
            except tomllib.TOMLDecodeError:
                return None
            index = end + 1
        else:
            found = BARE.match(text, index)
            if not found:
                return None
            parts.append(found.group())
            index = found.end()
        while index < len(text) and text[index] in " \t":
            index += 1
        if index < len(text) and text[index] == ".":
            index += 1
            continue
        return tuple(parts), index


@dataclass
class Entry:
    kind: str                # "header", "array" (a [[…]] header), "key", "comment", "blank"
    start: int
    end: int                 # after the newline
    table: tuple = ()        # the table the entry sits in (the entry's own path for a header)
    path: tuple = ()         # the full path of a key
    value: tuple = (0, 0)    # the value's span of a key


def scan(text):
    entries, table, index = [], (), 0
    while index < len(text):
        newline = text.find("\n", index)
        line_end = len(text) if newline < 0 else newline + 1
        line = text[index:line_end].strip()
        if not line:
            entries.append(Entry("blank", index, line_end, table))
        elif line.startswith("#"):
            entries.append(Entry("comment", index, line_end, table))
        elif line.startswith("["):
            double = line.startswith("[[")
            found = parse_key(text, index + text[index:].index("[") + (2 if double else 1))
            if not found:
                raise Unsupported("a header")
            table = found[0]
            entries.append(Entry("array" if double else "header", index, line_end, table))
        else:
            found = parse_key(text, index)
            at = found[1] if found else 0
            if not found or text[at:at + 1] != "=":
                raise Unsupported(line.split("=")[0].strip())
            start = at + 1
            while text[start:start + 1] in (" ", "\t"):
                start += 1
            end = value_end(text, start)
            newline = text.find("\n", end)
            line_end = len(text) if newline < 0 else newline + 1
            entries.append(Entry("key", index, line_end, table, table + found[0], (start, end)))
        index = line_end
    return entries


def leaves(data, prefix=()):
    out = {}
    for key, value in data.items():
        if isinstance(value, dict):
            out.update(leaves(value, prefix + (key,)))
        else:
            out[prefix + (key,)] = value
    return out


def within(path, other):
    """`path` is `other` or lies under it."""
    return path[:len(other)] == other


def parse(text, key):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise Unsupported(key_text(key)) from error


def nested(data, path, value, remove):
    data = copy.deepcopy(data)
    cursor = data
    for part in path[:-1]:
        cursor = cursor.setdefault(part, {})
    if remove:
        cursor.pop(path[-1], None)
    else:
        cursor[path[-1]] = value
    return data


def newline_of(text):
    return "\r\n" if "\r\n" in text else "\n"


def insert(text, at, line):
    """`line` (no newline) inserted at `at`, which sits at a line start (or the end of a text that lacks its last newline)."""
    nl = newline_of(text)
    prefix = nl if at and text[at - 1] != "\n" else ""
    return text[:at] + prefix + line + nl + text[at:]


def change_once(text, change):
    target = change.key
    if not target or (not change.remove and change.value is None):
        raise ValueError(f"cannot set {key_text(target)} to nothing")
    entries = scan(text)
    for entry in entries:
        if entry.kind == "array" and (within(target, entry.table) or within(entry.table, target)):
            raise Unsupported(key_text(target))
    keys = [entry for entry in entries if entry.kind == "key"]
    for entry in keys:      # a key whose value is an inline table that holds the target: that value is rewritten
        if len(entry.path) < len(target) and within(target, entry.path):
            if not text[entry.value[0]:entry.value[1]].startswith("{"):
                raise Unsupported(key_text(target))
            data = parse(text, target)
            for part in entry.path:
                data = data[part]
            rest = target[len(entry.path):]
            return text[:entry.value[0]] + toml_value(nested(data, rest, change.value, change.remove)) + text[entry.value[1]:]
    if change.remove:
        doomed = [entry for entry in keys if within(entry.path, target)]
        for entry in reversed(doomed):
            text = text[:entry.start] + text[entry.end:]
        for header in sorted({entry.table for entry in doomed}, reverse=True):
            text = drop_empty_header(text, header)
        return text
    for entry in keys:
        if entry.path == target:
            return text[:entry.value[0]] + toml_value(change.value) + text[entry.value[1]:]
    table = target[:-1]
    for entry in keys:      # keys of the table written as dotted keys of a parent: the new key follows them
        if len(entry.path) > len(table) and within(entry.path, table) and entry.table != table:
            return insert_after(text, entry, key_text(target[len(entry.table):]), change.value)
    header = next((entry for entry in entries if entry.kind == "header" and entry.table == table), None)
    if header is not None or not table:
        section = [entry for entry in keys if entry.table == table and not (header is None and entry.start > first_header(entries))]
        last = section[-1] if section else header
        if last is None:
            return insert(text, 0, f"{key_text(target)} = {toml_value(change.value)}")
        return insert_after(text, last, key_text(target[-1:]), change.value)
    nl = newline_of(text)
    body = text if not text or text.endswith("\n") else text + nl
    gap = nl if body else ""
    return f"{body}{gap}[{key_text(table)}]{nl}{key_text(target[-1:])} = {toml_value(change.value)}{nl}"


def first_header(entries):
    return next((entry.start for entry in entries if entry.kind in ("header", "array")), 1 << 60)


def insert_after(text, entry, key, value):
    return insert(text, entry.end, f"{key} = {toml_value(value)}")


def drop_empty_header(text, table):
    """The header of `table` goes when its section holds no key and no comment (with the blank line the editor put before it)."""
    if not table:
        return text
    entries = scan(text)
    for number, entry in enumerate(entries):
        if entry.kind == "header" and entry.table == table:
            rest = entries[number + 1:]
            section = rest[:next((i for i, other in enumerate(rest) if other.kind in ("header", "array")), len(rest))]
            if any(other.kind in ("key", "comment") for other in section):
                return text
            start = entry.start
            if number and entries[number - 1].kind == "blank":
                start = entries[number - 1].start
            return text[:start] + text[entry.end:]
    return text


def apply(text, changes):
    """`text` with the `changes` made, every other byte as it was; `Unsupported` when the result is not provably that."""
    expected = leaves(parse(text, changes[0].key if changes else ()))
    out = text
    for change in changes:
        out = change_once(out, change)
        expected = {path: value for path, value in expected.items() if not within(path, change.key)}
        if not change.remove:
            expected.update(leaves(change.value, change.key) if isinstance(change.value, dict) else {change.key: change.value})
    actual = leaves(parse(out, changes[-1].key)) if changes else expected
    if actual != expected:
        raise Unsupported(key_text(changes[-1].key))
    return out


def edit(text, values, table_name=TABLE):
    """`text` with the keys of `values` set in `[table_name]`; nothing else changes."""
    return apply(text, [Change((table_name, name), value) for name, value in values.items()])


def read(path):
    """(text, sha256 of the bytes); an absent file is empty."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        data = b""
    return data.decode(), hashlib.sha256(data).hexdigest()


def write_temporary(path, text):
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    with open(temporary, "wb") as handle:
        handle.write(text.encode())
        handle.flush()
        os.fsync(handle.fileno())
    if path.exists():
        os.chmod(temporary, path.stat().st_mode & 0o7777)
    return temporary


def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o644)


def transaction(path, expected, build, after=None):
    """Replace the file by `build(its text)` when it is still the version `expected` (sha256); the new sha256.

    `Stale` when the file is not `expected`, or changed between `build` and the replace; an exception of `build` leaves
    the file as it is; `after(new text)` runs once the replace succeeded, under the lock."""
    path = Path(path)
    lock = locked(path)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        text, digest = read(path)
        if digest != expected:
            raise Stale(digest)
        new = build(text)
        temporary = write_temporary(path, new)
        try:
            current = read(path)[1]
            if current != digest:
                raise Stale(current)
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        if after is not None:
            after(new)
        return hashlib.sha256(new.encode()).hexdigest()
    finally:
        os.close(lock)


def set_values(path, values, retries, table=TABLE):
    """Set the keys of `values` in `[table]` of the file `path` (`settings.engine_file(machine_file)`); see the module text."""
    path = Path(path)
    lock = locked(path)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(retries):
            text, digest = read(path)
            temporary = write_temporary(path, edit(text, values, table))
            if read(path)[1] == digest:
                os.replace(temporary, path)
                return
            temporary.unlink()
        raise Busy(f"{path.name} changed {retries} times while it was being edited")
    finally:
        os.close(lock)
