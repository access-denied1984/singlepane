#!/usr/bin/env python3
"""Builds a project's AGENTS.md from the playbook's working rules and the project's own section.

    build-agents-md.py [--agents-dir DIR] [project root]     default root: the current directory

The project's agent directory is `docs/agents` or `.agents`, whichever holds `project.json` (or
--agents-dir). Reads its `project.json` (`title`), the playbook's `workflow/rules.md` and its
`project-rules.md`, and writes `<root>/AGENTS.md`. In the rules, `{playbook}` becomes the agent directory's
`playbook` link and `{agents}` the agent directory. Both clients load AGENTS.md at the start of a session
and Codex cannot include other files from it, so the rules are copied in rather than linked. Edit the two
sources and rebuild; never edit AGENTS.md itself.
"""

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):   # run by path: the package is the folder two levels up
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_harness.settings import config  # noqa: E402


def playbook():
    """The config repository (rules, roles, skills), or an exit that says what to set."""
    try:
        return config.resolve_repo().resolve()
    except config.ConfigError as error:
        sys.exit(str(error))


AGENT_DIRS = ["docs/agents", ".agents"]


def find_agents_dir(root, given=None):
    if given:
        return given.strip("/")
    for name in AGENT_DIRS:
        if (root / name / "project.json").is_file():
            return name
    raise SystemExit(f"no project.json in {' or '.join(AGENT_DIRS)} under {root}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--agents-dir")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    agents_dir = find_agents_dir(root, args.agents_dir)
    agents = root / agents_dir
    project = json.loads((agents / "project.json").read_text())
    rules = (playbook() / "workflow" / "rules.md").read_text().strip()
    rules = rules.replace("{playbook}", f"{agents_dir}/playbook").replace("{agents}", agents_dir)
    project_rules = (agents / "project-rules.md").read_text().strip()

    text = "\n\n".join([
        f"# {project['title']} — Codex / Claude Code",
        f"<!-- Built by {agents_dir}/playbook/scripts/build-agents-md.py from the playbook's workflow/rules.md "
        f"and {agents_dir}/project-rules.md. Edit those and rebuild; changes made here are lost. -->",
        rules,
        project_rules,
    ]) + "\n"
    out = root / "AGENTS.md"
    changed = not out.exists() or out.read_text() != text
    out.write_text(text)
    print(f"{out}: {'updated' if changed else 'unchanged'}, {len(text.splitlines())} lines")


if __name__ == "__main__":
    main()
