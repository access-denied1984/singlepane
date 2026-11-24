#!/usr/bin/env python3
"""Connects a project, or a task worktree of it, to the playbook the same way for Claude Code and Codex.

    connect-project.py [--canonical PATH] [project root]      default root: the current directory

The project keeps its own agent files in its agent directory, `docs/agents` or `.agents` (the one holding
`project.json`): `project.json`, `project-rules.md`, its guides and skills, and a `playbook` link to this
repository. From them this script makes, for both clients from one source:

- `AGENTS.md`, built by `build-agents-md.py` (both clients read it);
- skill links in `.claude/skills/` and `.agents/skills/`: the playbook's skills (`project.json`
  `playbook_skills`, default all) and the project's own `<agent directory>/skills`;
- the roles (`playbook_roles`, default every `roles/*.md`): `.claude/agents/<role>.md` and
  `.codex/agents/<role>.toml` generated from the role's file (its tier gives the Claude model, its base
  effort and write mode the rest); a legacy reviewer lens named from `agents/` is linked as before;
- the playbook's hooks (HOOKS below); hooks that run other files and the files' other settings are kept.
  `"hooks": "local"` (default) writes them with absolute paths into `.claude/settings.local.json` and
  `.codex/hooks.json`; `"hooks": "committed"`, for a project that keeps its agent files in Git, writes
  them through the `playbook` link, relative to the working tree, into `.claude/settings.json` and
  `.codex/hooks.json`.

With `--canonical`, the root is a task worktree: `AGENTS.md`, the agent directory, its `playbook` link, the
clients' settings and the files listed in `project.json` `worktree_links` are first linked to the canonical
checkout's, each only where the worktree does not already have it from Git.
"""

import argparse
import json
import os
import runpy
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

# A role names a tier; Claude agent files need a model. The harness maps tiers per machine, these are for
# interactive use.
TIER_MODELS = {"strong": "opus", "standard": "sonnet", "cheap": "haiku"}
HOOKS_DIR = Path(__file__).resolve().parent
# event, matcher, command after the hooks directory; {client} is "claude" or "codex".
HOOKS = [
    ("PreToolUse", "Bash", "command_gate.py git-add wait"),
    ("PreToolUse", "Read", "output_gate.py {client}"),
    ("PostToolUse", "Bash", "output_gate.py {client}"),
    ("UserPromptSubmit", None, "question_first.py"),
    ("SessionStart", None, "rebuild_agents_md.py"),
]
# Where a committed hook finds the working tree.
TREE = {"claude": '"$CLAUDE_PROJECT_DIR"', "codex": '"$(git rev-parse --show-toplevel)"'}

find_agents_dir = runpy.run_path(str(Path(__file__).resolve().parent / "build_agents_md.py"))["find_agents_dir"]


def link(target, path):
    """Points `path` at `target` with a relative link, replacing an older link but never a real file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    relative = os.path.relpath(target, path.parent)
    if path.is_symlink():
        if os.readlink(path) == relative:
            return
        path.unlink()
    elif path.exists():
        sys.exit(f"{path} exists and is not a link; move it away first")
    path.symlink_to(relative)


def behind_link(root, name):
    """True when a parent directory of `name` inside `root` is itself a link."""
    path = root
    for part in Path(name).parts[:-1]:
        path = path / part
        if path.is_symlink():
            return True
    return False


def link_canonical(root, canonical, agents_dir, project):
    names = ["AGENTS.md", agents_dir, f"{agents_dir}/playbook", ".claude/settings.local.json", ".codex/config.toml"]
    for name in names + project.get("worktree_links", []):
        path = root / name
        if not (canonical / name).exists() or behind_link(root, name):
            continue
        if path.exists() and not path.is_symlink():
            continue  # the worktree has it from Git
        link(canonical / name, path)


def link_skills(root, agents_dir, project):
    wanted = project.get("playbook_skills")
    skills = {p.name: p for p in sorted((playbook() / "skills").iterdir())
              if (p / "SKILL.md").is_file() and (wanted is None or p.name in wanted)}
    own = root / agents_dir / "skills"
    if own.is_dir():
        skills.update({p.name: p for p in sorted(own.iterdir()) if (p / "SKILL.md").is_file()})
    for client in (".claude/skills", ".agents/skills"):
        folder = root / client
        folder.mkdir(parents=True, exist_ok=True)
        for name, source in skills.items():
            if (folder / name).resolve() != source.resolve() or (folder / name).is_symlink():
                link(source, folder / name)
        for stale in folder.iterdir():
            if stale.is_symlink() and not stale.exists():
                stale.unlink()
    return sorted(skills)


def frontmatter(text):
    _, head, body = text.split("---", 2)
    fields = dict(line.split(":", 1) for line in head.strip().splitlines())
    return {k.strip(): v.strip() for k, v in fields.items()}, body.strip()


def toml_string(value):
    return json.dumps(value, ensure_ascii=False)


def base_effort(value):
    """`high`, or `{base: high, on_revision: xhigh}` -> its base, else its first event's effort."""
    value = value.strip()
    if not value.startswith("{"):
        return value
    pairs = dict(p.split(":", 1) for p in value.strip("{}").split(","))
    pairs = {k.strip(): v.strip() for k, v in pairs.items()}
    return pairs.get("base") or next(iter(pairs.values()))


def write_file(path, text):
    """Writes a generated file, replacing a link left by an older connect."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(text)


def connect_harness_role(root, agents_dir, role, source):
    """A role of the harness (`roles/<role>.md`) as a Claude agent file and a Codex agent TOML."""
    fields, body = frontmatter(source.read_text())
    effort = base_effort(fields["effort"])
    writes = not fields["mode"].startswith("read-only")
    tools = "Read, Grep, Glob, Bash" + (", Write, Edit" if writes else "")
    generated = f"Generated by {agents_dir}/playbook/scripts/connect-project.py from roles/{role}.md; do not edit."
    write_file(root / ".claude" / "agents" / f"{role}.md", "\n".join([
        "---",
        f"name: {fields['name']}",
        f"description: {fields['description']}",
        f"model: {TIER_MODELS[fields['tier']]}",
        f"effort: {effort}",
        f"tools: {tools}",
        "---",
        f"<!-- {generated} -->",
        "",
        body,
        "",
    ]))
    write_file(root / ".codex" / "agents" / f"{role}.toml", "\n".join([
        f"# {generated}",
        f"name = {toml_string(fields['name'])}",
        f"description = {toml_string(fields['description'])}",
        f"model_reasoning_effort = {toml_string(effort)}",
        f"sandbox_mode = {toml_string('workspace-write' if writes else 'read-only')}",
        f"developer_instructions = {toml_string(body + chr(10))}",
        "",
    ]))


def connect_roles(root, agents_dir, roles):
    for role in roles:
        if (playbook() / "roles" / f"{role}.md").is_file():
            connect_harness_role(root, agents_dir, role, playbook() / "roles" / f"{role}.md")
            continue
        source = playbook() / "agents" / f"{role}.md"
        link(source, root / ".claude" / "agents" / f"{role}.md")
        fields, body = frontmatter(source.read_text())
        output = (playbook() / "agents" / "reviewer-output.md").read_text().strip()
        instructions = f"{body}\n\nThe output format, from the playbook's agents/reviewer-output.md:\n\n{output}\n"
        toml = "\n".join([
            f"# Generated by {agents_dir}/playbook/scripts/connect-project.py from agents/{role}.md; do not edit.",
            f"name = {toml_string(fields['name'])}",
            f"description = {toml_string(fields['description'])}",
            'model_reasoning_effort = "medium"',
            f"developer_instructions = {toml_string(instructions)}",
            "",
        ])
        target = root / ".codex" / "agents" / f"{role}.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(toml)


def playbook_hooks(client, hooks_dir):
    config = {}
    for event, matcher, command in HOOKS:
        script, *args = command.format(client=client).split()
        runner = "python3 -I " if script.endswith(".py") else ""
        hook = {"type": "command", "command": " ".join([f"{runner}{hooks_dir}/{script}", *args]), "timeout": 10}
        if client == "claude" and script == "command_gate.py":
            hook["onFailure"] = "block"  # a broken gate must not let `git add -A` through
        group = {"hooks": [hook]} if matcher is None else {"matcher": matcher, "hooks": [hook]}
        config.setdefault(event, []).append(group)
    return config


def is_playbook_hook(hook):
    command = " ".join([hook.get("command", ""), *hook.get("args", [])])
    return str(HOOKS_DIR) in command or "playbook/hooks/" in command


def merge_hooks(path, client, hooks_dir):
    """Replaces the playbook's hook groups in a client's JSON settings, keeping everything else."""
    if path.is_symlink():
        return
    config = json.loads(path.read_text()) if path.exists() else {}
    hooks = config.setdefault("hooks", {})
    for event in list(hooks):
        hooks[event] = [g for g in hooks[event] if not any(is_playbook_hook(h) for h in g.get("hooks", []))]
        if not hooks[event]:
            del hooks[event]
    for event, groups in playbook_hooks(client, hooks_dir).items():
        hooks.setdefault(event, []).extend(groups)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")


def connect_hooks(root, agents_dir, mode):
    if mode == "committed":
        for client, path in (("codex", ".codex/hooks.json"), ("claude", ".claude/settings.json")):
            merge_hooks(root / path, client, f"{TREE[client]}/{agents_dir}/playbook/hooks")
    elif mode == "local":
        merge_hooks(root / ".codex" / "hooks.json", "codex", HOOKS_DIR)
        merge_hooks(root / ".claude" / "settings.local.json", "claude", HOOKS_DIR)
    else:
        sys.exit(f"project.json hooks must be local or committed, not {mode!r}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--canonical")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    if args.canonical:
        canonical = Path(args.canonical).resolve()
        agents_dir = find_agents_dir(canonical)
        link_canonical(root, canonical, agents_dir, json.loads((canonical / agents_dir / "project.json").read_text()))
    agents_dir = find_agents_dir(root)
    project = json.loads((root / agents_dir / "project.json").read_text())
    if (root / agents_dir / "playbook").resolve() != playbook():
        sys.exit(f"{root / agents_dir / 'playbook'} must link to {playbook()}")

    skills = link_skills(root, agents_dir, project)
    roles = project.get("playbook_roles", sorted(p.stem for p in (playbook() / "roles").glob("*.md")))
    connect_roles(root, agents_dir, roles)
    connect_hooks(root, agents_dir, project.get("hooks", "local"))
    if not args.canonical:
        os.system(f"{sys.executable} -I {Path(__file__).resolve().parent / 'build_agents_md.py'} {root}")
    print(f"skills: {', '.join(skills)}; roles: {', '.join(roles) or 'none'}; hooks and Codex agents written; "
          "approve changed hooks once in an interactive Codex session")


if __name__ == "__main__":
    main()
