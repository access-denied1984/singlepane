"""Connects a project, or a task worktree of it, to the playbook the same way for Claude Code and Codex.

    singlepane connect [--canonical PATH] [project root]      default root: the current directory

The project keeps its own agent files in its agent directory, `docs/agents` or `.agents` (the one holding
`project.json`): `project.json`, `project-rules.md`, its guides and skills, and a `playbook` link to this
repository. From them this script makes, for both clients from one source:

- `AGENTS.md`, built by `build_agents_md.py` (both clients read it);
- skill links in `.claude/skills/` and `.agents/skills/`: the skills of the harness (its `skills/` folder) and of
  the config repository (`project.json` `playbook_skills` names which, default all) and the project's own
  `<agent directory>/skills`; on a name in two places the project wins over the config repository, which wins over
  the harness;
- the roles (`playbook_roles`, default every `roles/*.md`): `.claude/agents/<role>.md` and
  `.codex/agents/<role>.toml` generated from the role's file (its tier gives the Claude model, its base
  effort and write mode the rest); a legacy reviewer lens named from `agents/` is linked as before;
- the client hooks (HOOKS below), each a `<command> hook <name>` line, `<command>` being the name that runs the connect (`singlepane` or `harness`); hooks that run other commands and the
  files' other settings are kept. `"hooks": "local"` (default) writes them into `.claude/settings.local.json`
  and `.codex/hooks.json`; `"hooks": "committed"`, for a project that keeps its agent files in Git, into
  `.claude/settings.json` and `.codex/hooks.json`.

With `--canonical`, the root is a task worktree: `AGENTS.md`, the agent directory, its `playbook` link, the
clients' settings and the files listed in `project.json` `worktree_links` are first linked to the canonical
checkout's, each only where the worktree does not already have it from Git.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from ..settings import config, names
from . import build_agents_md


HARNESS_SKILLS = Path(__file__).resolve().parents[2] / "skills"


def playbook():
    """The config repository (rules, roles, skills), or an exit that says what to set."""
    try:
        return config.resolve_repo().resolve()
    except config.ConfigError as error:
        sys.exit(str(error))

# A role names a tier; Claude agent files need a model. The harness maps tiers per machine, these are for
# interactive use.
TIER_MODELS = {"strong": "opus", "standard": "sonnet", "cheap": "haiku"}
# event, matcher, `singlepane hook` name and arguments; {client} is "claude" or "codex".
HOOKS = [
    ("PreToolUse", "Bash", "command-gate git-add wait test-run"),
    ("PreToolUse", "Read", "output-gate {client}"),
    ("PostToolUse", "Bash", "output-gate {client}"),
    ("UserPromptSubmit", None, "question-first"),
    ("SessionStart", None, "rebuild-agents-md"),
]
HOOK_VERB = " hook "
REPLACED_HOOK_LINES = ["command-gate git-add wait"]   # shipped before; a connect replaces them
LEGACY_HOOKS = "playbook/hooks/"   # the scripts these lines ran before they became `singlepane hook`

find_agents_dir = build_agents_md.find_agents_dir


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
    names = ["AGENTS.md", agents_dir, f"{agents_dir}/playbook", ".claude/settings.local.json", ".codex/config.toml",
             ".codex/hooks.json"]
    for name in names + project.get("worktree_links", []):
        path = root / name
        if not (canonical / name).exists() or behind_link(root, name):
            continue
        if path.exists() and not path.is_symlink():
            continue  # the worktree has it from Git
        link(canonical / name, path)


def link_skills(root, agents_dir, project):
    wanted = project.get("playbook_skills")
    skills = {}
    for folder in (HARNESS_SKILLS, playbook() / "skills"):   # the later source wins on a shared name
        if folder.is_dir():
            skills.update({p.name: p for p in sorted(folder.iterdir())
                           if (p / "SKILL.md").is_file() and (wanted is None or p.name in wanted)})
    own = root / agents_dir / "skills"
    if own.is_dir():
        # With the agent directory `.agents` this folder is also a client's skills folder, which holds the links an
        # earlier connect made: they are not the project's own skills, and linking one to itself would make a loop.
        sources = {HARNESS_SKILLS.resolve(), (playbook() / "skills").resolve()}
        skills.update({p.name: p for p in sorted(own.iterdir())
                       if (p / "SKILL.md").is_file() and p.resolve().parent not in sources})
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


def playbook_hooks(client, name=None):
    """The hook groups for `client`; each line starts with `name`, the command that runs the connect."""
    name = names.invoked() if name is None else name
    config = {}
    for event, matcher, command in HOOKS:
        hook = {"type": "command", "command": name + HOOK_VERB + command.format(client=client), "timeout": 10}
        if client == "claude" and command.startswith("command-gate"):
            hook["onFailure"] = "block"  # a broken gate must not let `git add -A` through
        group = {"hooks": [hook]} if matcher is None else {"matcher": matcher, "hooks": [hook]}
        config.setdefault(event, []).append(group)
    return config


# Every line a connect writes, for either client: only these (and the scripts they replaced) are connect's to replace.
# A line under the command's old name counts as connect's own too, so a connect replaces it.
GENERATED = {name + HOOK_VERB + command.format(client=client) for name in (*names.COMMANDS, *names.REPLACED_COMMANDS)
             for command in (*(line for _, _, line in HOOKS), *REPLACED_HOOK_LINES)
             for client in ("claude", "codex")}


def is_playbook_hook(hook):
    command = " ".join([hook.get("command", ""), *hook.get("args", [])])
    return command in GENERATED or LEGACY_HOOKS in command


def merge_hooks(path, client, name=None):
    """Replaces the hooks connect wrote in a client's JSON settings, one by one: the other hooks of a group, the
    group's own settings and every other hook stay."""
    if path.is_symlink():
        return
    config = json.loads(path.read_text()) if path.exists() else {}
    hooks = config.setdefault("hooks", {})
    for event in list(hooks):
        kept = []
        for group in hooks[event]:
            others = [h for h in group.get("hooks", []) if not is_playbook_hook(h)]
            if others or not group.get("hooks"):
                kept.append({**group, "hooks": others} if "hooks" in group else group)
        hooks[event] = kept
        if not hooks[event]:
            del hooks[event]
    for event, groups in playbook_hooks(client, name).items():
        hooks.setdefault(event, []).extend(groups)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")


def connect_hooks(root, mode, name=None):
    paths = {"committed": {"codex": ".codex/hooks.json", "claude": ".claude/settings.json"},
             "local": {"codex": ".codex/hooks.json", "claude": ".claude/settings.local.json"}}
    if mode in paths:
        for client, path in paths[mode].items():
            merge_hooks(root / path, client, name)
    else:
        sys.exit(f"project.json hooks must be local or committed, not {mode!r}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--canonical")
    args = parser.parse_args(argv)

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
    connect_hooks(root, project.get("hooks", "local"))
    if not args.canonical:
        build_agents_md.main([str(root)])
    print(f"skills: {', '.join(skills)}; roles: {', '.join(roles) or 'none'}; hooks and Codex agents written; "
          "approve changed hooks once in an interactive Codex session")
