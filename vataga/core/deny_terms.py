"""The list of private names lives on the machine, never in the repository.

One term per line, blank lines ignored, compared case-insensitively as substrings. The file is named by
`VATAGA_DENY_TERMS` (an empty value counts as unset), else it is `deny_terms.txt` in the machine folder.
`extras/` is the private package and is never published, so it is not checked."""
import os
import re
import subprocess
from pathlib import Path

from . import legacy

ENV = "VATAGA_DENY_TERMS"
FILE = "deny_terms.txt"
PRIVATE = "extras/"
INTEGRITY = re.compile(r'^\s*"integrity": "sha\d+-[A-Za-z0-9+/=]+",?$')   # a lockfile's checksum is random text, not a name


def path(env=os.environ, home=None) -> Path:
    """The list's file: the environment's `VATAGA_DENY_TERMS` when set and non-empty, else the machine folder's."""
    value = legacy.get(env, ENV, "")
    if value:
        return Path(value)
    from ..settings import config   # imported here: the settings package itself imports the core
    return config.machine_dir(home) / FILE


def load(path: Path) -> list[str]:
    """The terms of the file, lowercased, without blank lines."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [t.strip().lower() for t in lines if t.strip()]


def tracked(root) -> list[str]:
    """The files `git ls-files` lists under `root`, outside `extras/`."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True).stdout
    return [p for p in out.split("\0") if p and not p.startswith(PRIVATE) and (Path(root) / p).is_file()]


def find_paths(root, terms: list[str]) -> list[str]:
    """The tracked paths that contain a term."""
    wanted = [t.lower() for t in terms]
    return [p for p in tracked(root) if any(t in p.lower() for t in wanted)]


def find_lines(root, terms: list[str]) -> list[str]:
    """`path:line` of every line of a tracked file that contains a term."""
    wanted, found = [t.lower() for t in terms], []
    for p in tracked(root):
        text = (Path(root) / p).read_bytes().decode("utf-8", "replace").lower()
        for n, line in enumerate(text.splitlines(), 1):
            if any(t in line for t in wanted) and not (p.endswith("package-lock.json") and INTEGRITY.match(line)):
                found.append(f"{p}:{n}")
    return found


def find_text(text: str, terms: list[str]) -> list[str]:
    """The terms that appear in `text` (what is about to be written outside, not a tracked file), case-insensitively."""
    low = text.lower()
    return [t for t in dict.fromkeys(t.lower() for t in terms) if t and t in low]


def find(root, terms: list[str]) -> list[str]:
    """The offending tracked paths, then the `path:line` hits."""
    return find_paths(root, terms) + find_lines(root, terms)
