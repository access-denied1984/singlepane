"""`harness doctor --old-paths`: finds what still points at the places the harness files left.

The list of old places is `defaults/old-paths.txt`: playbook-relative paths of the files that moved into this
repository or became subcommands (a `hex:` line holds the path as hex of its UTF-8 bytes). A text refers to one by a form of the playbook's name in front of it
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
    lines = [line for line in LIST.read_text().splitlines() if line and not line.startswith("#")]
    return [bytes.fromhex(line[4:]).decode() if line.startswith("hex:") else line for line in lines]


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


def _read(path, problems):
    try:
        if path.stat().st_size > MAX_BYTES:
            problems.append(f"{path}: larger than {MAX_BYTES} bytes, not searched")
            return None
        data = path.read_bytes()
    except FileNotFoundError:
        return None   # a link to nothing has no live target
    except OSError as error:
        problems.append(f"{path}: not readable ({error.strerror or error})")
        return None
    return None if b"\0" in data[:8192] else data.decode("utf-8", "replace")


def _is_checkout(directory):
    return (Path(directory) / "singlepane" / "core" / "old_paths.py").exists()


def _files(root, exclude, problems):
    """The files under `root`, links followed once per real target. In a harness checkout (found by its marker file)
    the tool's own text is skipped, at the checkout root only: `tests`, `singlepane` and the `agent_harness` alias (fixtures and generated
    headers that name old paths on purpose) and `defaults/old-paths.txt`, the inventory itself."""
    root = Path(root)
    if root.is_file():
        yield root
        return
    seen = set()
    done = set()
    own = set()
    def failed(error):
        problems.append(f"{error.filename}: not listed ({error.strerror or error})")
    for here, dirs, names in os.walk(root, followlinks=True, onerror=failed):
        real = os.path.realpath(here)
        if real in seen:
            dirs[:] = []
            continue
        seen.add(real)
        checkout = _is_checkout(here)
        if checkout:
            own.add(os.path.join(os.path.realpath(here), "defaults", "old-paths.txt"))
        skip = SKIP_DIRS | ({"tests", "singlepane", "agent_harness"} if checkout else set())
        dirs[:] = sorted(d for d in dirs if d not in skip and not fnmatch.fnmatch(d, "*.pre-split"))
        for name in sorted(names):
            if any(fnmatch.fnmatch(name, pattern) for pattern in SKIP_FILES):
                continue
            path = Path(here) / name
            target = os.path.realpath(path)
            if target in done or target in own or SKIP_DIRS & set(Path(target).parts):
                continue
            done.add(target)
            relative = path.relative_to(root).as_posix()
            if not any(fnmatch.fnmatch(relative, pattern) for pattern in exclude):
                yield path


def find(roots, paths, playbook=None, exclude=(), extra=None, problems=None):
    """Every line of the live files under `roots` (and of the texts in `extra`, name to text) that names an old path.
    `exclude` are globs on the path relative to its root. What could not be searched is added to `problems`."""
    problems = problems if problems is not None else []
    prefixed, relative = _patterns(paths, playbook)
    found = []
    for root in roots:
        for path in _files(root, exclude, problems):
            text = _read(path, problems)
            if text is not None:
                found.extend(_lines(str(path), text, prefixed, relative))
    for name, text in (extra or {}).items():
        found.extend(_lines(name, text, prefixed, relative))
    return found


def system_texts(problems):
    """Texts that are no file of the home: the user's crontab. `crontab -l` exits 1 with "no crontab for <user>"
    when there is none; any other failure is added to `problems`."""
    try:
        done = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    except OSError as error:
        problems.append(f"crontab: not checked ({error.strerror or error})")
        return {}
    if done.returncode == 0:
        return {"crontab": done.stdout} if done.stdout else {}
    if done.returncode == 1 and "no crontab" in done.stderr.lower():
        return {}
    problems.append(f"crontab: not checked (exit {done.returncode}: {done.stderr.strip()[:200]})")
    return {}
