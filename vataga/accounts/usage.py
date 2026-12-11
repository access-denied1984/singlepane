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
# Parts between the percentage and the reset (`· 11m of 5h`, `· day 6 of 7`) are skipped: newer Claude Code prints them.
CLAUDE_LINE = re.compile(r"^Current (session|week \(all models\)): (\d+)% used(?: · (?!resets )[^·\n]*)*(?: · resets (.+))?$", re.M)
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


@dataclass(frozen=True)
class Credits:
    """What `account/rateLimits/read` says about the plan and the paid credits behind it."""
    ordinary_allowed: bool = True        # false: the plan's windows are used and ordinary usage is over
    reached_type: str | None = None      # `rateLimitReachedType`: which limit was reached, if any
    spend_control_reached: bool = False  # the account's spend cap is reached: no credits may be drawn
    has_credits: bool = False

    @property
    def out_of_plan(self):
        return not self.ordinary_allowed or bool(self.reached_type)


class Windows(tuple):
    """(five_hour, week) of a pool, with what a provider adds: Codex's `credits` state, and the pool's `policy`
    (`credits` setting, "deny" | "allow") that decides whether a pool past its plan may go on."""

    def __new__(cls, five_hour, week, credits=None, policy="deny"):
        self = super().__new__(cls, (five_hour, week))
        self.credits, self.policy = credits, policy
        return self

    def under(self, policy):
        return Windows(*self, credits=self.credits, policy=policy)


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
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "vataga", "version": "0"}}})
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
    """Both windows and the out-of-plan state of the account. Past its plan Codex goes on drawing paid credits with
    the windows still filled in: that is a state to judge (`governor.pool_verdict`), not an error."""
    [result] = _codex_rpc(binary, [("account/rateLimits/read", None)], timeout)
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise UsageError("codex app-server returned no rate limits")
    credits = limits.get("credits") if isinstance(limits.get("credits"), dict) else {}
    state = Credits(ordinary_allowed=result.get("ordinaryUsageAllowed") is not False,
                    reached_type=limits.get("rateLimitReachedType") or None,
                    spend_control_reached=bool(limits.get("spendControlReached")),
                    has_credits=bool(credits.get("hasCredits")))
    return Windows(_codex_window(limits.get("primary")), _codex_window(limits.get("secondary")), credits=state)


def codex_models(binary="codex", timeout=30):
    """Model ids the Codex account may use, e.g. `gpt-6.1-terra`."""
    [result] = _codex_rpc(binary, [("model/list", {})], timeout)
    return [m.get("id") or m.get("model") for m in result.get("data") or result.get("models") or []]


def read_pool(pool, now):
    """(five_hour, week) of a pool, read from its provider (a Codex pool's carries its credit state and policy); an endpoint pool has no windows: its `endpoint.Reading`."""
    if pool.kind == "endpoint":
        return endpoint.check(pool)
    if pool.client == "claude":
        return claude_usage(pool.env.get("CLAUDE_CONFIG_DIR", "~/.claude"), now, binary=pool.binary)
    return codex_usage(pool.binary).under(pool.credits)
