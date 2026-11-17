"""Tokens per 1% of a limit window, per pool and model, from harness journals.

The unit is the provider's own: what share of a window the work took. Token kinds are kept apart (an output
token weighs far more against a limit than a cache read, and the weights are not published), and the span is
recent (`since`): a provider's temporary limit raise changes tokens per 1%, an average over months hides it.

Every pick reads the pools' usage; the turns journaled between two readings of a pool caused the rise
between them (plus whatever else used the account meanwhile: the other machine, the owner's own sessions,
Hermes on the same account). A segment where a window went down was cut by a reset and is dropped. Turns of
several models in one segment share its rise by their output tokens.
"""
import json
from collections import defaultdict
from pathlib import Path

TOKENS = ("input", "cache_write", "cache_read", "output")


def entries(journals):
    lines = []
    for path in journals:
        for line in Path(path).read_text().splitlines():
            if line.strip():
                lines.append(json.loads(line))
    return sorted(lines, key=lambda line: line["at"])


def spend(journals, since=None, by=("pool", "model")):
    """Rows keyed by the `by` fields of a turn (pool, model, role, effort, ...)."""
    rows = defaultdict(lambda: {"turns": 0, "five_hour_pct": 0.0, "week_pct": 0.0,
                                "dropped_turns": 0, **{k: 0 for k in TOKENS}})
    last = {}                         # pool -> (five_hour, week)
    pending = defaultdict(list)       # pool -> turns since its last reading
    for line in entries(journals):
        if since and line["at"] < since:
            continue
        if line.get("event") == "pick":
            for pool, (five_hour, week) in line.get("usage", {}).items():
                turns, pending[pool] = pending[pool], []
                if pool in last and turns:
                    d5, dw = five_hour - last[pool][0], week - last[pool][1]
                    total = sum((t.get("tokens") or {}).get("output", 0) for t in turns)
                    for t in turns:
                        row = rows[tuple(t.get(f) for f in by)]
                        if d5 < 0 or dw < 0:
                            row["dropped_turns"] += 1
                            continue
                        share = (t.get("tokens") or {}).get("output", 0) / total if total else 1 / len(turns)
                        row["turns"] += 1
                        row["five_hour_pct"] += d5 * share
                        row["week_pct"] += dw * share
                        for k in TOKENS:
                            row[k] += (t.get("tokens") or {}).get(k, 0)
                last[pool] = (five_hour, week)
        elif line.get("role") and line.get("pool") and line.get("outcome") != "error":
            pending[line["pool"]].append(line)
    return {key: row for key, row in rows.items() if row["turns"] or row["dropped_turns"]}


def table(rows, by=("pool", "model")):
    """Per group: the windows' rise, then each token kind per 1% of the 5h window and of the week."""
    def per(value, pct):
        return f"{value / pct:.0f}" if pct else "-"

    out = [f"{' '.join(f'{f:<16}' for f in by)}{'turns':>6}{'5h %':>7}{'week %':>8}   per 1% of 5h: "
           f"{'out':>7}{'cache_w':>9}{'input':>7}{'cache_r':>10}   per 1% of week: {'out':>7}"]
    for key, r in sorted(rows.items(), key=lambda item: tuple(str(v) for v in item[0])):
        d5, dw = r["five_hour_pct"], r["week_pct"]
        out.append(f"{' '.join(f'{str(v):<16}' for v in key)}{r['turns']:>6}{d5:>7.1f}{dw:>8.1f}{'':>17}"
                   f"{per(r['output'], d5):>7}{per(r['cache_write'], d5):>9}{per(r['input'], d5):>7}"
                   f"{per(r['cache_read'], d5):>10}{'':>19}{per(r['output'], dw):>7}")
    return "\n".join(out)


def epic_sessions(state):
    """Every session id an epic's roles used: its own role sessions and each task's worker and reviewer."""
    ids = {(s or {}).get("id") for s in (state.get("sessions") or {}).values()}
    for task in state.get("tasks") or []:
        inner = task.get("task") or {}
        ids.update((inner.get("worker_session"), inner.get("reviewer_session")))
    ids.discard(None)
    return ids


def epic_cost(journals, state):
    """Per role of one epic: turns, tokens, and the cost the client reported (Codex reports none).

    The journal has no epic id, so a turn belongs to the epic when its session id is one the epic holds."""
    sessions = epic_sessions(state)
    rows = defaultdict(lambda: {"turns": 0, "cost": 0.0, **{k: 0 for k in TOKENS}})
    for line in entries(journals):
        if line.get("role") and line.get("session_id") in sessions:
            row = rows[(line["role"], line.get("pool"))]
            row["turns"] += 1
            row["cost"] += line.get("cost_usd") or 0.0
            for k in TOKENS:
                row[k] += (line.get("tokens") or {}).get(k, 0)
    return rows


def cost_table(rows):
    out = [f"{'role':<14}{'pool':<18}{'turns':>6}{'output':>10}{'cache_write':>13}{'cache_read':>13}{'cost $':>9}"]
    for (role, pool), r in sorted(rows.items(), key=lambda item: -item[1]["cache_read"]):
        cost = f"{r['cost']:.2f}" if r["cost"] else "n/a"
        out.append(f"{role:<14}{str(pool):<18}{r['turns']:>6}{r['output']:>10}{r['cache_write']:>13}"
                   f"{r['cache_read']:>13}{cost:>9}")
    out.append("n/a: the client reports no cost (Codex); compare its cache_read and output with the others.")
    return "\n".join(out)


def rows_to_json(rows):
    return [{"key": list(key), **row} for key, row in rows.items()]


def rows_from_json(items, machine):
    """Rows of another machine, keyed by (machine, *fields). Percent figures are per machine on purpose: a rise of
    a window between two readings also holds whatever the other machine used meanwhile, so summing them
    would count that twice. Tokens and turns are the machine's own and can be added."""
    return {(machine, *item["key"]): {k: v for k, v in item.items() if k != "key"} for item in items}


def tag(rows, machine):
    return {(machine, *key): row for key, row in rows.items()}


def compare_rows(states, journals):
    """Who does the worker's job better: per worker (pool, model) over the tasks of the given epic states.

    A task counts for the worker it started with (`task.worker`). Rounds are review rounds before the settled
    answer, rejects are orchestrator rejections of its DONE, `verify_failures` are the harness's own checks of HEAD
    that failed; tokens are those of the worker's last session (a replaced session is not counted)."""
    tokens = defaultdict(lambda: defaultdict(int))
    for line in entries(journals):
        if line.get("role") == "worker" and line.get("session_id"):
            for k in TOKENS:
                tokens[line["session_id"]][k] += (line.get("tokens") or {}).get(k, 0)
    rows = defaultdict(lambda: {"tasks": 0, "done": 0, "rounds": 0, "turns": 0, "rejects": 0, "verify_failures": 0,
                                "blocked": 0, "output": 0, "cache_read": 0})
    for state in states:
        for record in state.get("tasks", []):
            task = record.get("task") or {}
            if not task.get("worker"):
                continue
            row = rows[tuple(task["worker"])]
            row["tasks"] += 1
            row["done"] += record.get("status") in ("accepted", "submitted")
            row["blocked"] += bool(record.get("blocked"))
            row["rounds"] += task.get("rounds", 0)
            row["turns"] += task.get("turns", 0)
            row["rejects"] += record.get("rejects", 0)
            row["verify_failures"] += task.get("verify_failures", 0)
            session = tokens.get(task.get("worker_session"), {})
            row["output"] += session.get("output", 0)
            row["cache_read"] += session.get("cache_read", 0)
    return rows


def compare_table(rows):
    out = [f"{'worker':<30}{'tasks':>6}{'done':>6}{'blocked':>8}{'rounds/t':>9}{'rejects/t':>10}{'verify fail/t':>14}"
           f"{'output/t':>10}{'cache_read/t':>14}"]
    for (pool, model), r in sorted(rows.items()):
        n = r["tasks"] or 1
        out.append(f"{pool + ':' + model:<30}{r['tasks']:>6}{r['done']:>6}{r['blocked']:>8}{r['rounds'] / n:>9.1f}"
                   f"{r['rejects'] / n:>10.1f}{r['verify_failures'] / n:>14.1f}{r['output'] // n:>10}"
                   f"{r['cache_read'] // n:>14}")
    out.append("Per task, by the worker the task started with. Few tasks say little: compare after several.")
    return "\n".join(out)


def role_rows(journals):
    """Every role by who did it: turns and tokens over all journaled turns (the quality of an architect's or a
    critic's work is not in the numbers; read their results next to this table)."""
    rows = defaultdict(lambda: {"turns": 0, "output": 0, "cache_read": 0})
    for line in entries(journals):
        if line.get("role") and line.get("pool"):
            row = rows[(line["role"], line["pool"], line.get("model") or "")]
            row["turns"] += 1
            for k in ("output", "cache_read"):
                row[k] += (line.get("tokens") or {}).get(k, 0)
    return rows


def role_table(rows):
    out = [f"{'role':<14}{'executor':<34}{'turns':>6}{'output':>10}{'cache_read':>13}"]
    for (role, pool, model), r in sorted(rows.items()):
        out.append(f"{role:<14}{pool + ':' + model:<34}{r['turns']:>6}{r['output']:>10}{r['cache_read']:>13}")
    return "\n".join(out)
