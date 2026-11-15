"""SessionStart hook: rebuilds the project's AGENTS.md from the playbook so it never lags behind rules.md.

AGENTS.md is a copy of the playbook's rules plus the project's own section, so an edit to the playbook
reaches a session only after a rebuild. A task worktree keeps AGENTS.md as a link to the canonical
checkout's file; that one is rebuilt where it lives, so a link is left alone. The hook never fails a
session: any problem leaves the file as it was. Clients read AGENTS.md before this hook runs, so a
rebuilt file applies from the next session.

    rebuild_agents_md.py   (reads the hook's JSON on stdin; Claude Code and Codex use the same fields)
"""

import json
import subprocess
import sys
from pathlib import Path

BUILD = Path(__file__).resolve().parent.parent / "scripts" / "build-agents-md.py"
AGENT_DIRS = ["docs/agents", ".agents"]


def project_root(start):
    for directory in [start, *start.parents]:
        if any((directory / name / "project.json").is_file() for name in AGENT_DIRS):
            return directory
    return None


def main():
    try:
        root = project_root(Path(json.load(sys.stdin)["cwd"]).resolve())
        if root is not None and not (root / "AGENTS.md").is_symlink():
            subprocess.run([sys.executable, "-I", str(BUILD), str(root)], capture_output=True, timeout=20)
    except Exception:
        pass


if __name__ == "__main__":
    main()
