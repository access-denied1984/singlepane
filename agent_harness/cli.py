"""The harness command line."""
import argparse
import json
import sys
from datetime import datetime, timezone

from . import config, usage
from .governor import verdict


def read_pool(pool, now):
    """(five_hour, week) of a pool, read from its provider."""
    if pool.client == "claude":
        return usage.claude_usage(pool.env.get("CLAUDE_CONFIG_DIR", "~/.claude"), now, binary=pool.binary)
    return usage.codex_usage(pool.binary)


def pool_status(machine, now):
    rows = []
    for pool in machine.pools.values():
        row = {"pool": pool.name, "client": pool.client, "five_hour": None, "five_hour_resets": None,
               "week": None, "week_resets": None}
        try:
            five_hour, week = read_pool(pool, now)
        except (usage.UsageError, OSError, ValueError) as error:
            rows.append({**row, "open": False, "reason": f"unreadable: {error}"})
            continue
        is_open, reason = verdict(five_hour, week, now, machine.limits)
        rows.append({**row, "five_hour": five_hour.used_pct, "week": week.used_pct,
                     "five_hour_resets": five_hour.resets_at and five_hour.resets_at.isoformat(),
                     "week_resets": week.resets_at and week.resets_at.isoformat(),
                     "open": is_open, "reason": reason})
    return rows


def print_table(rows):
    def pct(value):
        return "?" if value is None else f"{value}%"

    def at(value):
        return value[5:16].replace("T", " ") if value else "-"

    print(f"{'pool':<18}{'5h':>5}  {'resets':<12}{'week':>6}  {'resets':<12} state")
    for r in rows:
        state = "open" if r["open"] else f"closed: {r['reason']}"
        print(f"{r['pool']:<18}{pct(r['five_hour']):>5}  {at(r['five_hour_resets']):<12}{pct(r['week']):>6}  "
              f"{at(r['week_resets']):<12} {state}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness", description="Runs epics with role sessions under limits.")
    parser.add_argument("--config", default=str(config.DEFAULT_PATH), help="machine config (TOML)")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="limit windows of every pool and whether it may take a turn")
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        machine = config.load(args.config)
    except config.ConfigError as error:
        parser.exit(2, f"harness: {error}\n")
    rows = pool_status(machine, datetime.now(timezone.utc))
    if args.json:
        json.dump(rows, sys.stdout, indent=2)
        print()
    else:
        print_table(rows)
    return 0
