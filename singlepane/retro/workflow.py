"""`singlepane retro read|ledger|report`: what the retro procedure does with the collected data, through the store port.

    singlepane retro read KIND [--project P] [--unassessed]    the rows of an event kind, one JSON object per line
    singlepane retro ledger get KEY                             the ledger KEY (`sources`, `findings`) as a JSON list
    singlepane retro ledger put KEY                             replace it with the JSON list on stdin
    singlepane retro ledger add KEY                             append the JSON list on stdin to it
    singlepane retro report NAME                                store the text on stdin as the report NAME

`sources` entries: `{repo, project, stack}` (a GitHub repository; the machine's projects are sources already, an
entry adds the stack) and `{sessions, stack, claude_projects, claude_prefix, codex_sessions, codex_cwd}` (a project
reviewed in agent sessions). `findings` entries cite what they assess by `url` (a comment) or `run` (a review round).
New event rows are written by `singlepane retro collect` through `events.record`; these commands only read them and keep
the ledger and the reports.
"""
import json
import sys

from .collect import PR_COMMENT, assessed, ledger, read_rows
from .registry import resolve_store

NO_DATA = 3


def unassessed(rows, urls, runs):
    return [row for row in rows if row.get("url") not in urls | runs and row.get("payload", {}).get("task") not in runs]


def stdin_list():
    data = json.load(sys.stdin)
    if not isinstance(data, list) or not all(isinstance(entry, dict) for entry in data):
        raise ValueError("stdin must be a JSON list of objects")
    return data


def run(args, machine=None, out=print):
    try:
        store = resolve_store()
    except RuntimeError:
        print("harness: the retro store is not reachable", file=sys.stderr)
        return NO_DATA
    try:
        if args.action == "read":
            rows = read_rows(store, args.kind)
            if args.project:
                rows = [r for r in rows if r.get("payload", {}).get("project") == args.project]
            if args.unassessed:
                urls, runs = assessed(store)
                rows = unassessed(rows, urls, runs)
                if args.kind == PR_COMMENT:
                    rows = [r for r in rows if not r["payload"].get("reply")]
            for row in rows:
                out(json.dumps(row, ensure_ascii=False))
        elif args.action == "ledger":
            if args.ledger_action == "get":
                out(json.dumps(store.ledger_get(args.key), ensure_ascii=False))
            else:
                entries = stdin_list()
                store.ledger_put(args.key, entries if args.ledger_action == "put" else store.ledger_get(args.key) + entries)
        elif args.action == "report":
            store.report_put(args.name, {"markdown": sys.stdin.read()})
    except (OSError, ValueError) as error:
        print(f"harness: retro {args.action}: {error}", file=sys.stderr)
        return 1
    return 0
