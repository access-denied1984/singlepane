"""Finds the simple commands a Bash tool call runs, for PreToolUse hooks that judge commands.

walk_text(text, {}, visit) calls visit(name, args, env) for every command word after wrappers (env, timeout,
sudo, nice, xargs, ...), shell keywords, `sh -c`/`bash -c` bodies, `eval`, `find -exec` and command
substitutions. Quoted text, heredoc bodies, comments and other commands' arguments are not commands. A
visitor refuses by raising Refused; a line that cannot be parsed raises Refused too. Text sent to a
shell's stdin is not parsed. A command run by xargs gets env[UNDER_XARGS] set, also inside its `sh -c`
body: its arguments come from input the visitor cannot see.
"""

import os
import re
import shlex


PUNCT = ";&|()<>\n"
ARITHMETIC = re.compile(r"\$\(\([^()]*\)\)")
PYTHON = re.compile(r"python(\d+(\.\d+)*)?$")
PYTHON_VALUE_OPTIONS = {"-W", "-X", "-Q"}
WRAPPER_VALUE_OPTIONS = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "command": set(), "exec": {"-a"}, "time": {"-f", "-o"}, "nohup": set(),
    "nice": {"-n", "--adjustment"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t", "-T", "--user", "--group", "--close-from",
             "--chdir", "--host", "--prompt", "--other-user", "--role", "--type", "--command-timeout"},
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "--max-args", "--max-procs", "--arg-file",
              "--max-lines", "--max-chars", "--delimiter", "--eof", "--process-slot-var"},
    "unshare": {"-S", "--setuid", "-G", "--setgroups", "--map-user", "--map-group", "-R", "--root", "-w", "--wd"},
    "setsid": set(), "stdbuf": {"-i", "-o", "-e"},
    "run-until": {"--fail", "--ok", "--silence", "--deadline", "--log"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid"},
    "taskset": set(), "flock": {"-w", "--timeout", "-E", "--conflict-exit-code"},
    "strace": {"-o", "-e", "-p", "-s", "-u", "-a"},
    "systemd-run": {"-u", "--unit", "-p", "--property", "-M", "--machine", "--slice", "-E", "--setenv", "--uid", "--gid"},
    "script": {"-o", "-T", "-I", "-O", "-E"},
}
WRAPPER_POSITIONALS = {"taskset": 1, "flock": 1}
WRAPPER_COMMAND_OPTIONS = {"script": {"-c", "--command"}, "flock": {"-c", "--command"}}
KEYWORDS = {"do", "then", "else", "elif", "while", "until", "if", "!", "{", "}", "time", "function"}
SHELLS = {"sh", "bash", "dash", "zsh"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
UNDER_XARGS = "xargs:"  # not a shell variable name, so no assignment can set it


class Refused(Exception):
    pass


def strip_heredocs(text):
    lines, kept, i = ARITHMETIC.sub("0", text).split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        for _, marker in re.findall(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1", line):
            while i < len(lines) and lines[i].strip() != marker:
                i += 1
            i += 1
    return "\n".join(kept)


def closing_paren(text, i):
    depth, quote = 1, None
    while i < len(text):
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\":
            i += 1
        elif quote == '"':
            if c == '"':
                quote = None
            elif text.startswith("$(", i):
                i = closing_paren(text, i + 2)
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text)


def substitutions(text):
    found, i, quote = [], 0, None
    while i < len(text):
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\":
            i += 1
        elif text.startswith("$(", i) or (quote is None and text.startswith("<(", i)):
            end = closing_paren(text, i + 2)
            found.append(text[i + 2:end])
            i = end
        elif c == "`":
            end = text.find("`", i + 1)
            end = len(text) if end < 0 else end
            found.append(text[i + 1:end])
            i = end
        elif c == '"':
            quote = None if quote == '"' else '"'
        elif c == "'" and quote is None:
            quote = "'"
        i += 1
    return found


def plain_ansi_strings(text):
    return re.sub(r"\$'(?:[^'\\]|\\.)*'", "''", text).rstrip("\\")


def shell_text(text):
    out, i, quote = [], 0, None
    while i < len(text):
        c = text[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "\\":
            if text[i + 1:i + 2] != "\n":
                out.append(text[i:i + 2])
            i += 2
            continue
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (not out or out[-1][-1] in " \t\r\n" + PUNCT):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def tokens(text):
    lexer = shlex.shlex(text, posix=True, punctuation_chars=PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def simple_commands(words):
    current, skip = [], False
    for word in words:
        if skip:
            skip = False
            continue
        if word and all(c in PUNCT for c in word):
            if ("<" in word or ">" in word) and "(" not in word:
                skip = True
                if len(current) == 1 and current[0].isdigit():
                    current = []  # the descriptor of a redirect before the command ("2>/dev/null cmd")
                continue
            if current:
                yield current
            current = []
            continue
        current.append(word)
    if current:
        yield current


def positional(args, value_options):
    rest, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg in value_options:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        rest.append(arg)
        i += 1
    return rest


def walk_command(words, inherited, visit):
    env, i = dict(inherited), 0
    while i < len(words) and ASSIGNMENT.match(words[i]):
        key, value = words[i].split("=", 1)
        env[key] = value
        i += 1
    words = words[i:]
    while words and words[0] in KEYWORDS:
        words = words[2:] if words[0] == "function" or words[1:2] == ["-p"] and words[0] == "time" else words[1:]
    if words[:1] == ["command"] and any(word in ("-v", "-V") for word in words[1:2]):
        return
    while words and os.path.basename(words[0]) in WRAPPER_VALUE_OPTIONS:
        wrapper, words = os.path.basename(words[0]), words[1:]
        if wrapper == "xargs":
            env[UNDER_XARGS] = "1"
        values = WRAPPER_VALUE_OPTIONS[wrapper]
        command_options = WRAPPER_COMMAND_OPTIONS.get(wrapper, set()) | ({"-S", "--split-string"} if wrapper == "env" else set())
        while words and (words[0].startswith("-") or (wrapper == "env" and ASSIGNMENT.match(words[0]))):
            word, words = words[0], words[1:]
            if word in command_options and words:
                walk_text(words[0], env, visit)
                return
            if ASSIGNMENT.match(word):
                key, value = word.split("=", 1)
                env[key] = value
            elif (word in values or not word.startswith("--") and len(word) > 2 and "-" + word[-1] in values) and words:
                words = words[1:]  # a value option, alone or ending a cluster of short options ("-nu root")
        if wrapper == "timeout" and words:
            words = words[1:]
        skip = WRAPPER_POSITIONALS.get(wrapper, 0)
        while skip and words and not words[0].startswith("-"):
            words, skip = words[1:], skip - 1
        while words and words[0] in WRAPPER_COMMAND_OPTIONS.get(wrapper, set()):
            if len(words) > 1:
                walk_text(words[1], env, visit)
            return
    if not words:
        return
    name, args = os.path.basename(words[0]), words[1:]
    if name in SHELLS or PYTHON.match(name):
        rest = positional(args, PYTHON_VALUE_OPTIONS if PYTHON.match(name) else set())
        if rest and os.path.basename(rest[0]) in WRAPPER_VALUE_OPTIONS:
            walk_command(args[args.index(rest[0]):], env, visit)
            return
    if name in SHELLS:
        for idx, arg in enumerate(args):
            if re.match(r"-[a-zA-Z]*c[a-zA-Z]*$", arg) and idx + 1 < len(args):
                walk_text(args[idx + 1], env, visit)
                return
        visit(name, args, env)
        return
    if name == "eval":
        walk_text(" ".join(args), env, visit)
        return
    if name == "find":
        for idx, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                tail = args[idx + 1:]
                end = next((j for j, a in enumerate(tail) if a in (";", "+")), len(tail))
                walk_command(tail[:end], env, visit)
        return
    visit(name, args, env)


def walk_text(text, inherited, visit):
    text = shell_text(plain_ansi_strings(strip_heredocs(text)))
    for inner in substitutions(text):
        walk_text(inner, inherited, visit)
    try:
        words = tokens(text)
    except ValueError:
        raise Refused("The command cannot be parsed (an unclosed quote?): write it more simply.")
    for command in simple_commands(words):
        walk_command(command, inherited, visit)
