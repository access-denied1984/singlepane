"""Reads a pool's limit windows from the provider, without spending a model turn.

Claude Code: `claude -p /usage --output-format json` (0 turns) under the pool's CLAUDE_CONFIG_DIR, run with
TZ=UTC so reset times come in UTC. Codex: `codex app-server` over stdio JSON-RPC, `account/rateLimits/read`.
"""
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone

from . import endpoint

MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
CLAUDE_LINE = re.compile(r"^Current (session|week \(all models\)): (\d+)% used(?: · resets (.+))?$", re.M)
RESET = re.compile(r"^([A-Z][a-z]{2}) (\d{1,2}), (\d{1,2})(?::(\d{2}))?(am|pm) \(UTC\)$")


class UsageError(Exception):
    pass


@dataclass(frozen=True)
class Window:
    used_pct: int
    resets_at: datetime | None


def _reset_time(text, now):
    match = RESET.match(text.strip())
    if not match:
        raise UsageError(f"unreadable reset time {text!r}")
    month, day, hour, minute, half = match.groups()
    hour = int(hour) % 12 + (12 if half == "pm" else 0)
    for year in (now.year, now.year + 1):
        when = datetime(year, MONTHS[month], int(day), hour, int(minute or 0), tzinfo=timezone.utc)
        if (now - when).days < 1:  # a reset is never more than a day in the past
            return when
    raise UsageError(f"reset time {text!r} is in the past")


SUBSCRIPTION = "using your subscription"


def parse_claude_usage(text, now):
    """(five_hour, week) from the text of Claude Code's `/usage`.

    Anything but the subscription (extra usage, API billing) costs money, so it is an error: the pool closes.
    """
    if SUBSCRIPTION not in text:
        first = next((line for line in text.splitlines() if line.strip()), "")
        raise UsageError(f"not on the subscription: {first[:120]!r}")
    found = {kind: Window(int(pct), _reset_time(reset, now) if reset else None)
             for kind, pct, reset in CLAUDE_LINE.findall(text)}
    if "session" not in found or "week (all models)" not in found:
        raise UsageError("no session or weekly line in /usage")
    return found["session"], found["week (all models)"]


def claude_usage(config_dir, now=None, binary="claude"):
    env = dict(os.environ, CLAUDE_CONFIG_DIR=os.path.expanduser(config_dir), TZ="UTC")
    result = subprocess.run([binary, "-p", "/usage", "--output-format", "json"], capture_output=True, text=True,
                            env=env, timeout=60)
    try:
        reply = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise UsageError(f"claude /usage: {result.stderr.strip() or result.stdout.strip()[:200]}") from error
    if reply.get("num_turns"):
        raise UsageError("claude /usage ran a model turn")
    return parse_claude_usage(reply.get("result", ""), now or datetime.now(timezone.utc))


def _codex_window(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("usedPercent"), (int, float)):
        raise UsageError(f"codex window without usedPercent: {raw!r}")
    reset = raw.get("resetsAt")
    return Window(int(raw["usedPercent"]), datetime.fromtimestamp(reset, timezone.utc) if reset else None)


class OutsideSubscription(UsageError):
    """The account draws on paid credits (or would): the pool is closed and a turn there stops the harness."""


def _codex_rpc(binary, requests, timeout=30):
    """Results of `codex app-server` JSON-RPC requests [(method, params)], in order."""
    proc = subprocess.Popen([binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    stdin, stdout = proc.stdin, proc.stdout
    assert stdin is not None and stdout is not None

    def send(message):
        stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        stdin.flush()

    def reply(request_id):
        for line in stdout:
            message = json.loads(line)
            if message.get("id") == request_id:
                if "error" in message:
                    raise UsageError(f"codex app-server: {message['error']}")
                return message.get("result") or {}
        raise UsageError("codex app-server closed before replying")

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "agent-harness", "version": "0"}}})
        reply(1)
        send({"method": "initialized"})
        results = []
        for number, (method, params) in enumerate(requests, start=2):
            send({"id": number, "method": method, **({"params": params} if params is not None else {})})
            results.append(reply(number))
        return results
    finally:
        proc.kill()
        proc.wait(timeout=timeout)
        stdin.close()
        stdout.close()


def codex_usage(binary="codex", timeout=30):
    [result] = _codex_rpc(binary, [("account/rateLimits/read", None)], timeout)
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise UsageError("codex app-server returned no rate limits")
    # Past the plan's limits Codex draws on credits, which cost money: the pool closes.
    if result.get("ordinaryUsageAllowed") is False or limits.get("rateLimitReachedType") \
            or limits.get("spendControlReached"):
        raise OutsideSubscription(f"codex outside ordinary usage: allowed={result.get('ordinaryUsageAllowed')}, "
                                  f"reached={limits.get('rateLimitReachedType')}, "
                                  f"spend control={limits.get('spendControlReached')}")
    return _codex_window(limits.get("primary")), _codex_window(limits.get("secondary"))


def codex_models(binary="codex", timeout=30):
    """Model ids the Codex account may use, e.g. `gpt-6.1-terra`."""
    [result] = _codex_rpc(binary, [("model/list", {})], timeout)
    return [m.get("id") or m.get("model") for m in result.get("data") or result.get("models") or []]


def read_pool(pool, now):
    """(five_hour, week) of a pool, read from its provider; an endpoint pool has no windows: its `endpoint.Reading`."""
    if pool.kind == "endpoint":
        return endpoint.check(pool)
    if pool.client == "claude":
        return claude_usage(pool.env.get("CLAUDE_CONFIG_DIR", "~/.claude"), now, binary=pool.binary)
    return codex_usage(pool.binary)
