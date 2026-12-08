"""The output capture of an agent that has live-check values: `python -m singlepane.engine.capture --dir <state> --values-fd <n> -- <argv>`.

`ProcessAgent` starts the agent under it (it is the leader of the run, in place of the wrapper) when the run has values. The values
arrive as JSON over the inherited pipe `n` (never the environment or a file of the capture) and go into the environment of the agent.
The agent is started with pipes; every complete line of its output and errors is redacted (each value, raw and JSON-escaped) before it
is written to `out.jsonl` or `err.txt` and flushed, a partial line stays in memory until its end. At the end the capture writes the
`exit` file with the agent's exit code, as the wrapper does."""
import argparse
import json
import os
import selectors
import signal
import subprocess
import sys
from pathlib import Path

CHUNK, MASK = 65536, b"[redacted]"


def spellings(values):
    """Every form in which a value may appear in a line of output: raw, and escaped as JSON does (with and without `\\uXXXX`), longest first."""
    found = set()
    for value in values:
        if value:
            found.update(form.encode() for form in (value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]))
    return sorted(found, key=len, reverse=True)


def redacted(line, forms):
    for form in forms:
        line = line.replace(form, MASK)
    return line


class Sink:
    """A file of the run that receives whole redacted lines, each flushed; the partial line is kept in memory."""

    def __init__(self, path, forms):
        self.file, self.forms, self.partial = open(path, "ab"), forms, b""

    def feed(self, chunk):
        *lines, self.partial = (self.partial + chunk).split(b"\n")
        for line in lines:
            self.file.write(redacted(line, self.forms) + b"\n")
        if lines:
            self.file.flush()

    def close(self):
        if self.partial:
            self.file.write(redacted(self.partial, self.forms))
        self.file.close()


def pump(process, sinks):
    selector = selectors.DefaultSelector()
    for stream, sink in sinks:
        selector.register(stream, selectors.EVENT_READ, sink)
    while selector.get_map():
        for key, _ in selector.select():
            chunk = os.read(key.fd, CHUNK)
            if chunk:
                key.data.feed(chunk)
            else:
                selector.unregister(key.fileobj)
    return process.wait()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True)
    parser.add_argument("--values-fd", type=int, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    with os.fdopen(args.values_fd, "rb") as pipe:
        given = json.loads(pipe.read())
    values, home = given["values"], Path(args.dir)
    env = {**os.environ, **values}
    if given.get("pythonpath") is None:         # the path the capture was found by is not the agent's
        env.pop("PYTHONPATH", None)
    else:
        env["PYTHONPATH"] = given["pythonpath"]
    signal.signal(signal.SIGTERM, lambda *_: None)      # the agent is signalled as well and ends; what it wrote is still read to its end
    forms = spellings(values.values())
    sinks = [Sink(home / "out.jsonl", forms), Sink(home / "err.txt", forms)]
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        code = pump(process, [(process.stdout, sinks[0]), (process.stderr, sinks[1])])
    finally:
        for sink in sinks:
            sink.close()
    (home / "exit.tmp").write_text(str(128 - code if code < 0 else code))      # a signal as the shell says it: 128 + number
    os.replace(home / "exit.tmp", home / "exit")


if __name__ == "__main__":
    main()
    sys.exit(0)
