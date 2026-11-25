"""`harness doctor --old-paths`: finds what still points at the places the harness files left.

The list of old places is `defaults/old-paths.txt`: playbook-relative paths of the files that moved into this
repository or became subcommands. A text refers to one by a form of the playbook's name in front of it
(`agent-playbook/<path>`, `playbook/<path>`, `.agents/playbook/<path>`, `<playbook>/<path>`, the playbook's absolute
path), by `PYTHONPATH=…/harness`, or, in a text that enters the playbook (`cd`, `cwd`), by the bare relative path.
The name of the playbook alone is the config repository's boundary and is not a finding.
"""
import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

LIST = Path(__file__).resolve().parent.parent.parent / "defaults" / "old-paths.txt"
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", "sessions", "file-history", "notes", ".cache", ".npm",
             ".nvm", ".curator_backups", "backups", "plugin-update-checks"}
SKIP_FILES = (".bash_history", ".zsh_history", ".python_history", ".lesshst", "*.pre-split", "*.jsonl")
MAX_BYTES = 2_000_000
ENTERS = re.compile(r"""\bcd\s+\S*playbook\b|\bcwd\W{1,5}[^\s"']*playbook\b""")
PYTHONPATH = re.compile(r"PYTHONPATH=[^\s\"']*/harness(?![\w-])")
BEFORE = r"(?<![\w./~-])"
AFTER = r"(?![\w-])"


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    old: str
    text: str


def shipped():
    """The playbook-relative old paths the repository ships."""
    return [line for line in LIST.read_text().splitlines() if line and not line.startswith("#")]


def _alternation(paths):
    return "|".join(re.escape(p) for p in sorted(paths, key=len, reverse=True))


def _patterns(paths, playbook):
    alternation = _alternation(paths)
    front = r"[\w.~$/{}<>-]*playbook>?"
    if playbook:
        front = f"(?:{re.escape(str(playbook).rstrip('/'))}|{front})"
    return (re.compile(rf"{front}/({alternation}){AFTER}"),
            re.compile(rf"{BEFORE}({alternation}){AFTER}"))


def _lines(name, text, prefixed, relative):
    enters = bool(ENTERS.search(text))
    for number, line in enumerate(text.splitlines(), 1):
        seen = {m.group(1) for m in prefixed.finditer(line)}
        if enters:
            seen |= {m.group(1) for m in relative.finditer(line)}
        for old in sorted(seen):
            yield Finding(name, number, old, line.strip()[:200])
        if PYTHONPATH.search(line):
            yield Finding(name, number, "harness", line.strip()[:200])


def _read(path):
    try:
        if path.is_symlink() or path.stat().st_size > MAX_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return None if b"\0" in data[:8192] else data.decode("utf-8", "replace")


def _files(root, exclude):
    root = Path(root)
    if root.is_file():
        yield root
        return
    for here, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not fnmatch.fnmatch(d, "*.pre-split"))
        for name in sorted(names):
            if any(fnmatch.fnmatch(name, pattern) for pattern in SKIP_FILES):
                continue
            path = Path(here) / name
            relative = path.relative_to(root).as_posix()
            if not any(fnmatch.fnmatch(relative, pattern) for pattern in exclude):
                yield path


def find(roots, paths, playbook=None, exclude=(), extra=None):
    """Every line of the live files under `roots` (and of the texts in `extra`, name to text) that names an old path.
    `exclude` are globs on the path relative to its root."""
    prefixed, relative = _patterns(paths, playbook)
    found = []
    for root in roots:
        for path in _files(root, exclude):
            text = _read(path)
            if text is not None:
                found.extend(_lines(str(path), text, prefixed, relative))
    for name, text in (extra or {}).items():
        found.extend(_lines(name, text, prefixed, relative))
    return found


def system_texts():
    """Texts that are no file of the home: the user's crontab."""
    done = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return {"crontab": done.stdout} if done.returncode == 0 and done.stdout else {}
