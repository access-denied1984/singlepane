"""Edits of the machine's `engine.toml` by the program (`PUT /api/queue`, `engine setup`): the keys of one table (`[queue]`
unless a `table` is named), the rest of the file left byte for byte (comments, order, other tables).

`set_values` runs under `fcntl.flock` on `<file>.lock`, so cooperating writers (the API, `engine setup`) never edit at
once. Inside the lock it reads the text and its sha256, rewrites only the given `[queue]` keys, writes a temporary file
and compares the sha256 of the file once more right before `os.replace`; a changed file is read again and the edit
redone, `Busy` after `retries` such rounds.

The window that remains: an editor (not cooperating, it does not take the lock) that writes between that last compare
and the `os.replace` is overwritten by our file, which lacks its change. It is a few microseconds wide and cannot be
closed with a rename.
"""
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path

TABLE = "queue"
HEADER = re.compile(r"^\s*(\[\[?)\s*([^\[\]]*?)\s*\]\]?\s*(#.*)?$")
KEY = re.compile(r"^(\s*)([A-Za-z0-9_-]+|\"[^\"]*\"|'[^']*')\s*=\s*")


class Busy(Exception):
    """The file changed under every one of the `retries` attempts."""


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    raise TypeError(f"cannot write {value!r} to a settings file")


def value_end(text, start):
    """The index just after the TOML value that begins at `start` (strings and brackets are followed, a comment ends it)."""
    depth, quote, index = 0, None, start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        elif char == "#" and depth == 0:
            break
        elif char == "#":
            index = text.find("\n", index) - 1 if "\n" in text[index:] else len(text)
        elif char == "\n" and depth == 0:
            break
        index += 1
    return index


def edit(text, values, table_name=TABLE):
    """`text` with the keys of `values` set in `[table_name]`; nothing else changes."""
    lines = text.splitlines(keepends=True)
    table, last, found = None, None, set()      # the current table; the line after the last line of [queue]'s content
    out = []
    number = 0
    while number < len(lines):
        line = lines[number]
        header = HEADER.match(line.rstrip("\r\n"))
        if header:
            if table == table_name and last is None:
                last = len(out)
            table = header.group(2) if header.group(1) == "[" else None
            out.append(line)
            number += 1
            continue
        key = KEY.match(line) if table == table_name else None
        if key and key.group(2).strip("\"'") in values:
            name = key.group(2).strip("\"'")
            rest = "".join(lines[number:])
            start = len(key.group(0))
            end = value_end(rest, start)
            tail = rest[end:]
            comment = re.match(r"[ \t]*(#[^\n]*)", tail)
            consumed = rest[:end].count("\n")
            newline = "\r\n" if line.endswith("\r\n") else "\n"
            kept = f"  {comment.group(1)}" if comment else ""
            out.append(f"{key.group(1)}{key.group(2)} = {toml_value(values[name])}{kept}{newline}")
            found.add(name)
            number += 1 + consumed
            last = len(out)
            continue
        if table == table_name and line.strip() and not line.lstrip().startswith("#"):
            last = len(out) + 1
        out.append(line)
        number += 1
    missing = [name for name in values if name not in found]
    if table == table_name and last is None:
        last = len(out)
    if missing and last is not None:
        if last and not out[last - 1].endswith("\n"):
            out[last - 1] += "\n"
        out[last:last] = [f"{name} = {toml_value(values[name])}\n" for name in missing]
    elif missing:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        if out and out[-1].strip():
            out.append("\n")
        out += [f"[{table_name}]\n"] + [f"{name} = {toml_value(values[name])}\n" for name in missing]
    return "".join(out)


def read(path):
    """(text, sha256 of the bytes); an absent file is empty."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        data = b""
    return data.decode(), hashlib.sha256(data).hexdigest()


def set_values(path, values, retries, table=TABLE):
    """Set the keys of `values` in `[table]` of the file `path` (`settings.engine_file(machine_file)`); see the module text."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(retries):
            text, digest = read(path)
            temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
            with open(temporary, "w") as handle:
                handle.write(edit(text, values, table))
                handle.flush()
                os.fsync(handle.fileno())
            if path.exists():
                os.chmod(temporary, path.stat().st_mode & 0o7777)
            if read(path)[1] == digest:
                os.replace(temporary, path)
                return
            temporary.unlink()
        raise Busy(f"{path.name} changed {retries} times while it was being edited")
    finally:
        os.close(lock)
