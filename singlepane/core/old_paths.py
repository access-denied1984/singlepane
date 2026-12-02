"""`singlepane doctor --old-paths`: finds what still points at the places the harness files left.

The list of old places is `defaults/old-paths.txt`: playbook-relative paths of the files that moved into this
repository or became subcommands (a `hex:` line holds the path as hex of its UTF-8 bytes). A text refers to one by a form of the playbook's name in front of it
(`agent-playbook/<path>`, `playbook/<path>`, `.agents/playbook/<path>`, `<playbook>/<path>`, the playbook's absolute
path), by `PYTHONPATH=…/harness`, or, in a text that enters the playbook (`cd`, `cwd`), by the bare relative path.
The name of the playbook alone is the config repository's boundary and is not a finding, and neither is the
`PYTHONPATH` line of a `harness` or `singlepane` wrapper (the installed command), which names its own clone.

Task worktrees (`.worktrees`, `.claude/worktrees`, the worktrees of the config repository), `.git` and `node_modules`
hold copies of repositories and are not searched unless asked (`worktrees`); a file over `MAX_BYTES` is skipped without a problem. Both are counted in `Skipped`.
"""
import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

LIST = Path(__file__).resolve().parent.parent.parent / "defaults" / "old-paths.txt"
HEAVY_DIRS = {".git", "node_modules"}   # searched again with `worktrees`
SKIP_DIRS = {".venv", "__pycache__", "sessions", "file-history", "notes", ".cache", ".npm",
             ".nvm", ".curator_backups", "backups", "plugin-update-checks"}
SKIP_FILES = (".bash_history", ".zsh_history", ".python_history", ".lesshst", "*.pre-split", "*.jsonl")
MAX_BYTES = 2_000_000
ENTERS = re.compile(r"""\bcd\s+\S*playbook\b|\bcwd\W{1,5}[^\s"']*playbook\b""")
PYTHONPATH = re.compile(r"PYTHONPATH=[^\s\"']*/harness(?![\w-])")
WORKTREE_DIRS = {".worktrees"}
WRAPPER_NAMES = {"harness", "singlepane"}
WRAPPER_MARK = "-m singlepane"
BEFORE = r"(?<![\w./~-])"
AFTER = r"(?![\w-])"


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    old: str
    text: str


@dataclass
class Skipped:
    """What the search left out on purpose: task worktree folders, and files over `MAX_BYTES` with their bytes."""
    folders: int = 0
    big_files: int = 0
    big_bytes: int = 0

    def summary(self):
        if not (self.folders or self.big_files):
            return None
        parts = [f"{self.folders} task worktree folder(s)"] if self.folders else []
        if self.big_files:
            parts.append(f"{self.big_files} file(s) over {MAX_BYTES} bytes ({self.big_bytes} bytes)")
        return "skipped: " + ", ".join(parts)


def repo_worktrees(repo, problems):
    """The linked worktrees of the git repository `repo` (not the repository's own folder). A repository that is not
    a git checkout has none; any other failure is added to `problems`."""
    try:
        done = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                              capture_output=True, text=True)
    except OSError as error:
        problems.append(f"git worktree list: not run ({error.strerror or error})")
        return []
    if done.returncode:
        if "not a git repository" not in done.stderr.lower():
            problems.append(f"git worktree list in {repo}: exit {done.returncode}: {done.stderr.strip()[:200]}")
        return []
    listed = [Path(line[9:]) for line in done.stdout.splitlines() if line.startswith("worktree ")]
    return listed[1:]   # the first entry is the repository's own folder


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


def _wrapper_clone(path, text):
    """The clone a wrapper `<clone>/bin/harness` belongs to (its real location), or None for any other file."""
    if path.name in WRAPPER_NAMES and WRAPPER_MARK in text:
        return Path(os.path.realpath(path)).parent.parent
    return None


def _names_clone(target, clone):
    """Whether a `PYTHONPATH` target is the wrapper's own clone."""
    return os.path.realpath(os.path.expanduser(target)) == str(clone)


def _lines(name, text, prefixed, relative, clone=None):
    enters = bool(ENTERS.search(text))
    for number, line in enumerate(text.splitlines(), 1):
        seen = {m.group(1) for m in prefixed.finditer(line)}
        if enters:
            seen |= {m.group(1) for m in relative.finditer(line)}
        for old in sorted(seen):
            yield Finding(name, number, old, line.strip()[:200])
        match = PYTHONPATH.search(line)
        if match and not (clone and _names_clone(match.group(0).split("=", 1)[1], clone)):
            yield Finding(name, number, "harness", line.strip()[:200])


def _read(path, problems, skipped):
    try:
        size = path.stat().st_size
        if size > MAX_BYTES:
            skipped.big_files += 1
            skipped.big_bytes += size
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


def _task_worktree(here, name):
    return name in WORKTREE_DIRS or (name == "worktrees" and os.path.basename(here) == ".claude")


def _files(root, exclude, problems, skipped, worktrees=False, skip_dirs=()):
    """The files under `root`, links followed once per real target. In a harness checkout (found by its marker file)
    the tool's own text is skipped, at the checkout root only: `tests` and `singlepane` (fixtures and generated
    headers that name old paths on purpose) and `defaults/old-paths.txt`, the inventory itself."""
    root = Path(root)
    if root.is_file():
        yield root
        return
    skip_all = SKIP_DIRS | (set() if worktrees else HEAVY_DIRS)
    skip_real = {os.path.realpath(d) for d in skip_dirs}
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
        skip = skip_all | ({"tests", "singlepane"} if checkout else set())
        kept = []
        for d in sorted(dirs):
            if d in skip or fnmatch.fnmatch(d, "*.pre-split"):
                continue
            if not worktrees and (_task_worktree(here, d) or os.path.realpath(os.path.join(here, d)) in skip_real):
                skipped.folders += 1
                continue
            kept.append(d)
        dirs[:] = kept
        for name in sorted(names):
            if any(fnmatch.fnmatch(name, pattern) for pattern in SKIP_FILES):
                continue
            path = Path(here) / name
            target = os.path.realpath(path)
            if target in done or target in own or skip_all & set(Path(target).parts):
                continue
            done.add(target)
            relative = path.relative_to(root).as_posix()
            if not any(fnmatch.fnmatch(relative, pattern) for pattern in exclude):
                yield path


def find(roots, paths, playbook=None, exclude=(), extra=None, problems=None, skipped=None, worktrees=False,
         skip_dirs=()):
    """Every line of the live files under `roots` (and of the texts in `extra`, name to text) that names an old path.
    `exclude` are globs on the path relative to its root. What could not be searched is added to `problems`; what was
    left out on purpose is counted in `skipped`. `skip_dirs` are folders to leave out (the config repository's
    worktrees); `worktrees` searches them and the task worktree folders too."""
    problems = problems if problems is not None else []
    skipped = skipped if skipped is not None else Skipped()
    prefixed, relative = _patterns(paths, playbook)
    found = []
    for root in roots:
        for path in _files(root, exclude, problems, skipped, worktrees, skip_dirs):
            text = _read(path, problems, skipped)
            if text is not None:
                found.extend(_lines(str(path), text, prefixed, relative, _wrapper_clone(path, text)))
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
