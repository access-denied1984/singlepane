#!/usr/bin/env python3
"""Runs a long action until its first decisive outcome, so the agent waits once: in one call or in the background.

  run-until [--fail RE]... [--ok RE]... [--silence S] [--deadline S] [--log FILE] -- command ...

The command runs in its own process group; its stdout and stderr go as one stream to the screen and to --log.
Outcomes:
  exited                            the command's exit code (killed by signal N: 128+N);
  ok: a line matches --ok           the command is stopped, exit 0;
  fail: a line matches --fail       the command is stopped, exit 122;
  silence longer than --silence     the command is stopped, exit 123, reason "hung after line ...";
  deadline: longer than --deadline  the command is stopped, exit 124.
--fail is checked before --ok. The command writes to a pipe, not a terminal: what it buffers arrives later,
and counts as silence for --silence. Take the limits from measurements of the action, not by eye. The last
line of output is always "run-until: <outcome>: <reason>" at the start of a line, so the outcome is clear
even when the command itself returned 122-124.

Stopping: SIGTERM to the command's group, then a wait for its end of at most --silence, without it at most
--deadline, without both unlimited; then SIGKILL to every remaining descendant, including those that left
for their own group or session: run-until is a subreaper, so orphaned descendants become its children.
SIGTERM, SIGINT and SIGHUP to run-until itself stop the command the same way, exit 128+N; so does any
failure of run-until itself, such as an output pipe closed by its reader (noticed at the next write). A
command that exits by itself stops nothing: its descendants stay.

Exit codes: see above; 2 is a usage error.
"""
import argparse
import contextlib
import ctypes
import os
import re
import selectors
import signal
import subprocess
import sys
import time

PR_SET_CHILD_SUBREAPER = 36
FAILED, SILENT, OVERDUE = 122, 123, 124
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
CAUGHT = []


def caught(signum, _frame):
    CAUGHT.append(signum)


def interrupted():
    if CAUGHT:
        return 128 + CAUGHT[0], "interrupted: signal %d" % CAUGHT[0]
    return None


def become_subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0


def descendants():
    parents = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry, "rb") as handle:
                stat = handle.read()
        except OSError:
            continue
        parents[int(entry)] = int(stat[stat.rindex(b")") + 2:].split()[1])
    own, found, grew = os.getpid(), set(), True
    while grew:
        grew = False
        for pid, parent in parents.items():
            if pid not in found and (parent == own or parent in found):
                found.add(pid)
                grew = True
    return found


def reap():
    with contextlib.suppress(ChildProcessError):
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass


def kill_all(child, grace):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=grace)
    while True:
        reap()
        left = descendants()
        if not left:
            return
        for pid in left:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.05)


def compile_all(patterns, flag, parser):
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            parser.error("%s %r: %s" % (flag, pattern, exc))
    return compiled


class Watch:
    def __init__(self, fails, oks, out, log):
        self.fails, self.oks, self.out, self.log = fails, oks, out, log
        self.pending = b""
        self.last = None
        self.line_start = True
        self.exited = False

    def write(self, data):
        if not data:
            return
        self.line_start = data.endswith(b"\n")
        self.out.write(data)
        self.out.flush()
        if self.log:
            self.log.write(data)
            self.log.flush()

    def feed(self, data):
        self.write(data)
        self.pending += data
        *lines, self.pending = self.pending.split(b"\n")
        return self.judge(lines)

    def finish(self):
        lines, self.pending = [self.pending] if self.pending else [], b""
        return self.judge(lines)

    def judge(self, lines):
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if line.strip():
                self.last = line
            for pattern in self.fails:
                if pattern.search(line):
                    return FAILED, "fail: line \"%s\" matched --fail %s" % (line, pattern.pattern)
            for pattern in self.oks:
                if pattern.search(line):
                    return 0, "ok: line \"%s\" matched --ok %s" % (line, pattern.pattern)
        return None


def watch(child, args, watcher, wakeup):
    started = time.monotonic()
    heard = started
    exited = os.pidfd_open(child.pid)
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ, "out")
        selector.register(exited, selectors.EVENT_READ, "exit")
        selector.register(wakeup, selectors.EVENT_READ, "signal")
        try:
            while True:
                stop = interrupted()
                if stop:
                    return stop
                now = time.monotonic()
                limits = []
                if args.silence is not None:
                    limits.append(heard + args.silence - now)
                if args.deadline is not None:
                    limits.append(started + args.deadline - now)
                timeout = max(0.0, min(limits)) if limits else None
                events = selector.select(timeout)
                now = time.monotonic()
                for key, _ in events:
                    if key.data == "signal":
                        with contextlib.suppress(BlockingIOError):
                            os.read(wakeup, 512)
                    if key.data != "out":
                        continue
                    data = os.read(child.stdout.fileno(), 65536)
                    if not data:
                        selector.unregister(child.stdout)
                        continue
                    heard = now
                    verdict = watcher.feed(data)
                    if verdict:
                        return verdict
                stop = interrupted()
                if stop:
                    return stop
                if any(key.data == "exit" for key, _ in events):
                    return drained(child, watcher)
                if args.deadline is not None and now - started >= args.deadline:
                    return OVERDUE, "deadline: exceeded %g s" % args.deadline
                if args.silence is not None and now - heard >= args.silence:
                    after = "after line \"%s\"" % watcher.last if watcher.last else "without output"
                    return SILENT, "silence: hung %s, no output for more than %g s" % (after, args.silence)
        finally:
            os.close(exited)


def drained(child, watcher):
    os.set_blocking(child.stdout.fileno(), False)
    with contextlib.suppress(BlockingIOError):
        while True:
            data = os.read(child.stdout.fileno(), 65536)
            if not data:
                break
            verdict = watcher.feed(data)
            if verdict:
                return verdict
    verdict = watcher.finish()
    if verdict:
        return verdict
    code = child.wait()
    watcher.exited = True
    code = 128 - code if code < 0 else code
    return code, "exited: command exit code %d" % code


def verdict_line(watcher, reason, log_path):
    lead = b"" if watcher is None or watcher.line_start else b"\n"
    with contextlib.suppress(OSError):
        sys.stdout.buffer.write(lead + ("run-until: %s%s\n" % (reason, "; log %s" % log_path if log_path else "")).encode())
        sys.stdout.buffer.flush()
    if watcher is not None and watcher.log:
        with contextlib.suppress(OSError):
            watcher.log.write(lead + ("run-until: %s\n" % reason).encode())


def main():
    parser = argparse.ArgumentParser(prog="run-until", description="a long action until its first decisive outcome",
                                     allow_abbrev=False)
    parser.add_argument("--fail", action="append", default=[], metavar="RE")
    parser.add_argument("--ok", action="append", default=[], metavar="RE")
    parser.add_argument("--silence", type=float, metavar="S")
    parser.add_argument("--deadline", type=float, metavar="S")
    parser.add_argument("--log")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command after --")
    for flag, value in (("--silence", args.silence), ("--deadline", args.deadline)):
        if value is not None and value <= 0:
            parser.error("%s must be greater than 0" % flag)
    fails = compile_all(args.fail, "--fail", parser)
    oks = compile_all(args.ok, "--ok", parser)
    if not become_subreaper():
        print("run-until: prctl(PR_SET_CHILD_SUBREAPER) refused: descendants in their own session may outlive the stop",
              file=sys.stderr, flush=True)
    wakeup_read, wakeup_write = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    signal.set_wakeup_fd(wakeup_write, warn_on_full_buffer=False)
    for signum in SIGNALS:
        if signum != signal.SIGHUP or signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, caught)
    log = open(args.log, "ab") if args.log else None
    child = watcher = None
    reason = "run-until failure"
    try:
        try:
            child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            code, reason = 127 if isinstance(exc, FileNotFoundError) else 126, \
                "did not start: %s" % (exc.strerror or exc)
        else:
            watcher = Watch(fails, oks, sys.stdout.buffer, log)
            code, reason = watch(child, args, watcher, wakeup_read)
    except OSError as exc:
        code, reason = 1, "run-until failure: %s" % (exc.strerror or exc)
    finally:
        for signum in SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
        if child is not None and not (watcher and watcher.exited):
            kill_all(child, args.silence if args.silence is not None else args.deadline)
        verdict_line(watcher, reason, args.log)
        if log:
            log.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
