#!/usr/bin/env python3
"""Builds a project's AGENTS.md from the playbook's working rules and the project's own section.

    build-agents-md.py [project root]     default: the current directory

Reads `<root>/docs/agents/project.json` (`title`), the playbook's `workflow/rules.md` and
`<root>/docs/agents/project-rules.md`, and writes `<root>/AGENTS.md`. Both clients load AGENTS.md at the
start of a session and Codex cannot include other files from it, so the rules are copied in rather than
linked. Edit the two sources and rebuild; never edit AGENTS.md itself.
"""

import json
import sys
from pathlib import Path

PLAYBOOK = Path(__file__).resolve().parent.parent


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    agents = root / "docs" / "agents"
    project = json.loads((agents / "project.json").read_text())
    rules = (PLAYBOOK / "workflow" / "rules.md").read_text().strip()
    project_rules = (agents / "project-rules.md").read_text().strip()

    text = "\n\n".join([
        f"# {project['title']} — Codex / Claude Code",
        "<!-- Built by docs/agents/playbook/scripts/build-agents-md.py from the playbook's workflow/rules.md "
        "and docs/agents/project-rules.md. Edit those and rebuild; changes made here are lost. -->",
        rules,
        project_rules,
    ]) + "\n"
    out = root / "AGENTS.md"
    changed = not out.exists() or out.read_text() != text
    out.write_text(text)
    print(f"{out}: {'updated' if changed else 'unchanged'}, {len(text.splitlines())} lines")


if __name__ == "__main__":
    main()
