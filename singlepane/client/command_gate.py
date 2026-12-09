"""PreToolUse hook for Bash: `singlepane hook command-gate <rule>...`, the hook's JSON on stdin.

A refusal exits 2 with the reason on stderr, which the agent sees. Rules judge the commands
shell_command.py finds, so quoted text, heredoc bodies and arguments of other commands never trigger them.
A command that cannot be parsed is refused.

    git-add  stage explicit paths only: no -A/--all, -f/--force or whole-tree pathspecs
    wait     no waiting on a timer (sleep, usleep, watch, read -t), no empty command run to pass time,
             no third identical command in a row whose output did not change
    test-run tests of a range only: no tools/test-affected without --range or with --all/--rerun/--merge
             (--dry-run and --status run nothing and pass); where the repository has that tool, no pytest
             over `tests` or the repository root
"""

import json
import os
import re
import sys
from pathlib import Path

from .shell_command import PYTHON, PYTHON_VALUE_OPTIONS, UNDER_XARGS, Refused, walk_text

RUN_UNTIL = "`singlepane run-until`"

GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
BROAD_PATHS = {".", "./", ":/", ":/.", ":(top)", "*"}
BROAD_LONG_FLAGS = {"--all", "--force"}
BROAD_SHORT_FLAGS = set("Af")


def broad_add(args):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_OPTIONS_WITH_VALUE else 1
    if args[i:i + 1] != ["add"]:
        return None
    paths_only = False
    for arg in args[i + 1:]:
        if not paths_only and arg == "--":
            paths_only = True
        elif not paths_only and arg.startswith("--"):
            if arg.split("=", 1)[0] in BROAD_LONG_FLAGS:
                return f"`{arg}`"
        elif not paths_only and arg.startswith("-") and len(arg) > 1:
            if BROAD_SHORT_FLAGS & set(arg[1:]):
                return f"`{arg}`"
        elif arg in BROAD_PATHS:
            return f"pathspec `{arg}`"
    return None


def git_add(name, args, env):
    found = broad_add(args) if name == "git" else None
    if found:
        raise Refused(f"Blocked {found}: stage explicit task paths only, without -A/--all, -f/--force or "
                      "whole-tree pathspecs; agent files ignored by Git are never staged.")


WAITERS = {"sleep", "usleep", "watch"}


def waiting(name, args, env):
    if name in WAITERS or name == "read" and any(re.match(r"-\w*t", arg) for arg in args):
        raise Refused(f"Do not wait on a timer. Run a long action until its outcome with {RUN_UNTIL} "
                      "(--ok/--fail patterns, --silence, --deadline), or in the background until its completion "
                      f"notice; to wait for a log line: {RUN_UNTIL} --ok <RE> -- tail -F <log>.")


IDLE = re.compile(r"(?:true|:|echo(?:\s+[^\w\s]{1,3})?)")
REPEATS = 2
TRANSCRIPT_TAIL = 262144


def own_transcript(payload):
    """A subagent's calls are in its own file next to the main transcript."""
    transcript, agent = payload.get("transcript_path"), payload.get("agent_id")
    if isinstance(transcript, str) and isinstance(agent, str) and re.fullmatch(r"[\w-]+", agent):
        candidate = os.path.join(transcript[:-len(".jsonl")] if transcript.endswith(".jsonl") else transcript,
                                 "subagents", "agent-%s.jsonl" % agent)
        if os.path.isfile(candidate):
            return candidate
    return transcript


def recent_bash(transcript):
    try:
        with open(transcript, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - TRANSCRIPT_TAIL))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return []
    calls, outputs = [], {}
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                calls.append((block.get("id"), (block.get("input") or {}).get("command") or ""))
            elif block.get("type") == "tool_result":
                outputs[block.get("tool_use_id")] = json.dumps(block.get("content"), ensure_ascii=False)
    return [(command, outputs.get(tool_id)) for tool_id, command in calls if tool_id in outputs]


def idle(command, payload):
    if IDLE.fullmatch(command.strip()):
        raise Refused("An empty command run to pass time: end the turn instead; a background command, a message or "
                      f"a notification wakes the session. To wait for a state, use {RUN_UNTIL}.")
    last = recent_bash(own_transcript(payload))[-REPEATS:]
    if len(last) == REPEATS and all(previous == command for previous, _ in last) and len({out for _, out in last}) == 1:
        raise Refused(f"The same command for the {REPEATS + 1}rd time in a row with unchanged output learns nothing: "
                      f"end the turn, or wait for the state with {RUN_UNTIL}.")


TEST_TOOL = "tools/test-affected"
RANGE_RUN = f"`{TEST_TOOL} --range <target>...HEAD` (<target>: the branch the work merges into)"
TOOL_FLAGS = ("--range", "--all", "--merge", "--dry-run", "--status", "--rerun", "--retry-red", "--config", "--help")
WHOLE_RUN_FLAGS = ("--all", "--rerun", "--merge")
PYTEST_NO_RUN = {"-h", "--help", "-V", "--version", "--co", "--collect-only", "--fixtures", "--markers"}
PYTEST_VALUE_OPTIONS = {"-k", "-m", "-p", "-n", "-c", "-o", "-W", "-r", "--dist", "--deselect", "--ignore",
                        "--ignore-glob", "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--maxfail",
                        "--tb", "--durations", "--timeout", "--log-level", "--color", "--import-mode"}
CWD = "cwd:"  # like UNDER_XARGS, not a shell variable name


def python_program(args):
    """The module or script a python command line runs, and that program's arguments."""
    i = 0
    while i < len(args) and args[i].startswith("-") and not args[i].startswith(("-m", "-c")):
        i += 2 if args[i] in PYTHON_VALUE_OPTIONS else 1
    if i >= len(args) or args[i].startswith("-c"):
        return None, []
    if args[i] == "-m":
        i += 1
    program = args[i].removeprefix("-m") if i < len(args) else ""
    return os.path.basename(program), args[i + 1:]


def tool_flags(args):
    """The tool's flags among `args`; argparse takes any unambiguous beginning of a long flag."""
    found = {"--help"} if "-h" in args else set()
    for arg in args:
        matches = [flag for flag in TOOL_FLAGS if arg.startswith("--") and flag.startswith(arg.split("=", 1)[0])]
        if len(matches) == 1:
            found.add(matches[0])
    return found


def check_tool_run(args):
    flags = tool_flags(args)
    if flags & {"--dry-run", "--status", "--help"}:
        return
    whole = [flag for flag in WHOLE_RUN_FLAGS if flag in flags]
    if whole or "--range" not in flags:
        found = f"with {', '.join(whole)}" if whole else "without --range"
        raise Refused(f"Blocked {TEST_TOOL} {found}: run the tests of what you changed with {RANGE_RUN}.")


def repository_root(folder):
    return next((path for path in (folder, *folder.parents) if (path / ".git").exists()), None)


def pytest_targets(args):
    targets, i = [], 0
    while i < len(args):
        if args[i] in PYTEST_VALUE_OPTIONS:
            i += 1
        elif not args[i].startswith("-") and not args[i].isdigit():  # digits: the descriptor of `2>&1`
            targets.append(args[i])
        i += 1
    return targets


def check_pytest(args, env):
    if PYTEST_NO_RUN & set(args):
        return
    targets = pytest_targets(args)
    if not targets and UNDER_XARGS in env:
        return
    folder = Path(env[CWD]).resolve()
    root = repository_root(folder)
    if root is None or not (root / TEST_TOOL).is_file():
        return
    if any((folder / target.split("::")[0]).resolve() in (root, root / "tests") for target in targets or ["."]):
        raise Refused(f"Blocked pytest over the whole suite: run the tests of what you changed with {RANGE_RUN}, "
                      "or name the test files.")


def test_run(name, args, env):
    if PYTHON.match(name):
        name, args = python_program(args)
    if name == os.path.basename(TEST_TOOL):
        check_tool_run(args)
    elif name == "pytest":
        check_pytest(args, env)


RULES = {"git-add": git_add, "wait": waiting, "test-run": test_run}
WHOLE_RULES = {"wait": idle}


def main(rules):
    unknown = [rule for rule in rules if rule not in RULES]
    if not rules or unknown:
        print(f"command_gate: rules are {', '.join(RULES)}; got {' '.join(rules) or 'none'}", file=sys.stderr)
        return 1
    try:
        payload = json.load(sys.stdin)
        command = payload.get("tool_input", {}).get("command") or ""
    except (ValueError, AttributeError):
        return 0

    folder = payload.get("cwd") or os.getcwd()

    def visit(name, args, env):
        nonlocal folder
        if name == "cd":
            path = next((arg for arg in args if not arg.startswith("-")), "~")
            folder = os.path.join(folder, os.path.expanduser(path))
        for rule in rules:
            RULES[rule](name, args, {**env, CWD: folder})

    try:
        for rule in rules:
            if rule in WHOLE_RULES:
                WHOLE_RULES[rule](command, payload)
        walk_text(command, {}, visit)
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return 2
    return 0
