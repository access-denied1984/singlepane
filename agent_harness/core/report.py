"""Spend per 1% of a limit window, per pool and model, from harness journals.

Every pick reads the pools' usage; the turns journaled between two readings of a pool caused the rise
between them (plus whatever else used the account meanwhile: the other machine, the owner's own sessions,
Hermes on the same account). A segment where a window went down was cut by a reset and is dropped. Turns of
several models in one segment share its rise by their list-price cost.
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


def spend(journals):
    rows = defaultdict(lambda: {"turns": 0, "cost_usd": 0.0, "five_hour_pct": 0.0, "week_pct": 0.0,
                                "dropped_turns": 0, **{k: 0 for k in TOKENS}})
    last = {}                         # pool -> (five_hour, week)
    pending = defaultdict(list)       # pool -> turns since its last reading
    for line in entries(journals):
        if line.get("event") == "pick":
            for pool, (five_hour, week) in line.get("usage", {}).items():
                turns, pending[pool] = pending[pool], []
                if pool in last and turns:
                    d5, dw = five_hour - last[pool][0], week - last[pool][1]
                    total = sum(t.get("cost_usd") or 0 for t in turns)
                    for t in turns:
                        row = rows[(pool, t["model"])]
                        if d5 < 0 or dw < 0:
                            row["dropped_turns"] += 1
                            continue
                        share = (t.get("cost_usd") or 0) / total if total else 1 / len(turns)
                        row["turns"] += 1
                        row["cost_usd"] += t.get("cost_usd") or 0
                        row["five_hour_pct"] += d5 * share
                        row["week_pct"] += dw * share
                        for k in TOKENS:
                            row[k] += (t.get("tokens") or {}).get(k, 0)
                last[pool] = (five_hour, week)
        elif line.get("role") and line.get("pool") and line.get("outcome") != "error":
            pending[line["pool"]].append(line)
    return {key: row for key, row in rows.items() if row["turns"] or row["dropped_turns"]}


def table(rows):
    def per(value, pct):
        return f"{value / pct:.2f}" if pct else "-"

    out = [f"{'pool':<16}{'model':<8}{'turns':>6}{'$ list':>8}{'5h %':>7}{'week %':>8}{'$/1% 5h':>9}"
           f"{'$/1% wk':>9}{'out tok/1% 5h':>15}"]
    for (pool, model), r in sorted(rows.items()):
        out.append(f"{pool:<16}{model:<8}{r['turns']:>6}{r['cost_usd']:>8.2f}{r['five_hour_pct']:>7.1f}"
                   f"{r['week_pct']:>8.1f}{per(r['cost_usd'], r['five_hour_pct']):>9}"
                   f"{per(r['cost_usd'], r['week_pct']):>9}{per(r['output'], r['five_hour_pct']):>15}")
    return "\n".join(out)
