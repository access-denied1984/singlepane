"""The weekly report (`GET /api/report`): what the journals say about one ISO week, in the owner's local time.

Read from the journals only (no second store). Predicates: merged = `step == "merge"` with `result == "ok"` (its PR is
`data.pr_url`; a journal written before that existed asks `pr_of(ref)`); ended = an `ended` entry; rounds = distinct agent
handles in `started` entries per role; owner_answers = entries with `source == "owner"`; gave_up = `asked` ending in
`": gave up"`.
"""
from datetime import datetime, timedelta


def parse_week(text):
    """`YYYY-Www` -> (year, week); ValueError when it is none."""
    try:
        year, _, number = text.partition("-W")
        found = datetime.fromisocalendar(int(year), int(number), 1)
    except (ValueError, TypeError):
        raise ValueError(f"{text!r} is not an ISO week (YYYY-Www)") from None
    return found.isocalendar()[0], found.isocalendar()[1]


def week_of(moment):
    year, number, _ = moment.isocalendar()
    return f"{year}-W{number:02d}"


def local(at, tz):
    """The journal's `at` as a datetime in `tz`; None when it is unreadable."""
    try:
        return datetime.fromisoformat(at).astimezone(tz)
    except (ValueError, TypeError):
        return None


def week(entries_by_ref, week, tz, pr_of=lambda ref: None, roles=None):
    """The `ReportJson` of ISO week `week` (`YYYY-Www`) for `{ref: journal entries}`. `roles`: the role names whose
    rounds are counted (default: every `started` entry that names a model, which only a role's start does)."""
    year, number = parse_week(week)
    start = datetime.fromisocalendar(year, number, 1).replace(tzinfo=tz)
    end = (datetime.fromisocalendar(year, number, 1) + timedelta(days=7)).replace(tzinfo=tz)
    out = {"week": week_of(start), "from": start.isoformat(), "to": end.isoformat(), "merged": [], "ended": [],
           "rounds": {}, "owner_answers": 0, "gave_up": []}
    handles = {}
    for ref, entries in sorted(entries_by_ref.items()):
        for entry in entries:
            moment = local(entry.get("at"), tz)
            if moment is None or week_of(moment) != out["week"]:
                continue
            if entry.get("step") == "merge" and entry.get("result") == "ok":
                url = (entry.get("data") or {}).get("pr_url") or pr_of(ref)
                out["merged"].append({"ref": ref, "pr": url, "at": entry["at"]})
            if "ended" in entry:
                out["ended"].append({"ref": ref, "reason": entry["ended"], "at": entry["at"]})
            role = entry.get("started")
            if role and entry.get("handle") and (role in roles if roles is not None else entry.get("model")):
                handles.setdefault(role, set()).add(entry["handle"])
            if entry.get("source") == "owner":
                out["owner_answers"] += 1
            if str(entry.get("asked", "")).endswith(": gave up") and ref not in out["gave_up"]:
                out["gave_up"].append(ref)
    out["rounds"] = {role: len(found) for role, found in handles.items()}
    return out
