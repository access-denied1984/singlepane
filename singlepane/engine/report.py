"""The weekly report (`GET /api/report`): what the journals say about one ISO week, in the owner's local time.

Read from the journals only (no second store). Predicates: merged = `step == "merge"` with `result == "ok"` (its PR is
`data.pr_url`; a journal written before that existed asks `pr_of(ref)`); ended = an `ended` entry; rounds = distinct agent
handles in `started` entries per role; owner_answers = entries with `source == "owner"`; orchestrator_answers = the `answer` entries with
`source == "orchestrator"`; gave_up = `asked` ending in `": gave up"`.

`period` is the report of any range `[from, to)` (C7): the old keys above, the `done`, `limits` and `stuck` blocks. Steps are told
apart by what the registry says of them (`takes`, `delivers`), never by name; the review roles, fix labels, causes and the days of
calibration are settings.
"""
from collections import defaultdict
from datetime import datetime, timedelta

from .entries import ORCHESTRATOR, closing_token, token_of
from .vocabulary import REPIN

KINDS = ("input", "output", "cache_read", "cache_write")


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


def week(entries_by_ref, week, tz, pr_of=lambda ref: None, roles=None, tags_of=lambda ref: (lambda node: frozenset())):
    """The `ReportJson` of ISO week `week` (`YYYY-Www`) for `{ref: journal entries}`. `roles`: the role names whose
    rounds are counted (default: every `started` entry that names a model, which only a role's start does). `tags_of(ref)`: the
    node -> tags function of the flow of `ref`; a merge is an `ok` entry of a node tagged `delivers`."""
    year, number = parse_week(week)
    start = datetime.fromisocalendar(year, number, 1).replace(tzinfo=tz)
    end = (datetime.fromisocalendar(year, number, 1) + timedelta(days=7)).replace(tzinfo=tz)
    out = {"week": week_of(start), "from": start.isoformat(), "to": end.isoformat(), "merged": [], "ended": [],
           "rounds": {}, "owner_answers": 0, "orchestrator_answers": 0, "gave_up": []}
    handles = {}
    for ref, entries in sorted(entries_by_ref.items()):
        tags = tags_of(ref)
        for entry in entries:
            moment = local(entry.get("at"), tz)
            if moment is None or week_of(moment) != out["week"]:
                continue
            if "delivers" in tags(entry.get("step")) and entry.get("result") == "ok":
                url = (entry.get("data") or {}).get("pr_url") or pr_of(ref)
                out["merged"].append({"ref": ref, "pr": url, "at": entry["at"]})
            if "ended" in entry:
                out["ended"].append({"ref": ref, "reason": entry["ended"], "at": entry["at"]})
            role = entry.get("role") or entry.get("started")
            if role and entry.get("started") and entry.get("handle") and (role in roles if roles is not None else entry.get("model")):
                handles.setdefault(role, set()).add(entry["handle"])
            if entry.get("source") == "owner" and entry.get("action") != REPIN:      # a repin moves the pin, it answers nothing
                out["owner_answers"] += 1
            elif entry.get("source") == ORCHESTRATOR and entry.get("result") == "answer":
                out["orchestrator_answers"] += 1
            if str(entry.get("asked", "")).endswith(": gave up") and ref not in out["gave_up"]:
                out["gave_up"].append(ref)
    out["rounds"] = {role: len(found) for role, found in handles.items()}
    return out


# ---- any period

def moment(text, tz):
    """`text` (ISO, with or without an offset; a naive one is in `tz`) as a datetime in `tz`; None when it is unreadable."""
    try:
        found = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return found.astimezone(tz) if found.tzinfo else found.replace(tzinfo=tz)


def rounds_of(entries):
    """The entries split into rounds: each ends with its `ended` entry."""
    found, current = [], []
    for entry in entries:
        current.append(entry)
        if "ended" in entry:
            found.append(current)
            current = []
    return [*found, current] if current else found


def answers(entries, tz):
    """`[(answer entry, minutes the question waited | None)]`: the entries of the owner that close an open question (an `asked` entry
    with nothing of its token after it). Not `stopping`, nor the stop action, nor an entry with no question open."""
    found, asked = [], {}       # token -> its open `asked` entry
    for entry in entries:
        if "asked" in entry:
            asked[token_of(entry)] = entry
        elif entry.get("source") == "owner" and "stopping" not in entry and "action" not in entry:
            if (open_ask := asked.pop(closing_token(entry), None)) is not None:
                then, now = local(open_ask.get("at"), tz), local(entry.get("at"), tz)
                found.append((entry, (now - then).total_seconds() / 60 if then and now else None))
        elif "waiting" not in entry and "stopping" not in entry and "action" not in entry:
            asked.pop(closing_token(entry), None)
    return found


def median(values):
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2] if ordered else None


def provider_of(model):
    provider, colon, _ = str(model or "").partition(":")
    return provider if colon else None


def rates_of(runs, lines, start, end, days):
    """`{(provider, model): {kind: tokens per 1 % of the week} | None}` for the models of `runs`, measured as core's `spend` does
    over the readings of the `days` days before `end`: a segment between two readings shares its `week` rise among the runs
    that ended in it by output; a segment that went down is dropped."""
    since = end - timedelta(days=days)
    sums = defaultdict(lambda: {"percent": 0.0, **{kind: 0 for kind in KINDS}})
    for provider in {provider for provider, _ in runs}:
        points = sorted(((m, r) for r in lines if r.get("provider") == provider and (m := r["_at"]) is not None and since <= m < end),
                        key=lambda pair: pair[0])
        mine = [(m, model, usage) for (p, model), items in runs.items() if p == provider for m, usage in items if since <= m < end]
        for (before_at, before), (after_at, after) in zip(points, points[1:]):
            rise = (after.get("week") or 0) - (before.get("week") or 0)
            inside = [item for item in mine if before_at < item[0] <= after_at]
            if rise < 0 or not inside:
                continue
            total = sum(usage.get("output", 0) for _, _, usage in inside)
            for _, model, usage in inside:
                share = usage.get("output", 0) / total if total else 1 / len(inside)
                row = sums[(provider, model)]
                row["percent"] += rise * share
                for kind in KINDS:
                    row[kind] += usage.get(kind, 0)
    found = {}
    for key in runs:
        row = sums.get(key)
        found[key] = ({kind: row[kind] / row["percent"] for kind in KINDS} if row and row["percent"] > 0 and row["output"] > 0 else None)
    return found


def limits_block(entries_by_ref, start, end, tz, loaded, readings, roles, titles=lambda ref: ref.partition("#")[2]):
    lines = [{**line, "_at": moment(line.get("at"), tz)} for line in readings]
    runs = []                                   # (ref, role, moment, provider, model, usage | None)
    for ref, entries in entries_by_ref.items():
        for entry in entries:
            at = local(entry.get("at"), tz)
            if at is None or not entry.get("model") or "step" not in entry or entry.get("started"):
                continue
            runs.append((ref, entry["step"], at, provider_of(entry["model"]), entry["model"], entry.get("usage")))
    calibration = {}
    for _, _, at, provider, model, usage in runs:
        if usage and provider and at < end:
            calibration.setdefault((provider, model), []).append((at, usage))
    rates = rates_of(calibration, lines, start, end, loaded.value("report.calibration_days", 14))
    inside = [run for run in runs if start <= run[2] < end]
    seen = {(provider, model) for _, _, _, provider, model, _ in inside}
    for key in seen:
        rates.setdefault(key, None)
    rows = {"ref": defaultdict(list), "role": defaultdict(list)}
    for run in inside:
        rows["ref"][run[0]].append(run)
        rows["role"][run[1]].append(run)

    def total(items, name, key):
        tokens = {kind: sum((run[5] or {}).get(kind, 0) for run in items) for kind in KINDS}
        measured = [run for run in items if run[5] and rates.get((run[3], run[4]))]
        percent = sum(run[5].get("output", 0) / rates[(run[3], run[4])]["output"] for run in measured) if measured else None
        models = {(run[3], run[4]) for run in items}
        rate = rates.get(next(iter(models))) if len(models) == 1 else None
        return {name: key, "tokens": tokens, "percent_week": percent, "measured_runs": len(measured),
                "unmeasured_runs": len(items) - len(measured), "rate": rate}
    out = {"by_task": [{**total(items, "ref", ref), "title": titles(ref)} for ref, items in sorted(rows["ref"].items())],
           "by_role": [total(items, "role", role) for role, items in sorted(rows["role"].items())]}
    measured = sum(row["measured_runs"] for row in out["by_role"])
    in_window = any(line["_at"] is not None and end - timedelta(days=loaded.value("report.calibration_days", 14)) <= line["_at"] < end for line in lines)
    state = "none" if not inside else "no_readings" if not in_window else "measured" if measured == len(inside) else "partial"
    latest = {}
    for line in sorted(lines, key=lambda line: line["_at"] or start):
        if line["_at"] is not None and line["_at"] < end:
            latest[line.get("provider")] = line
    return {"state": state, "providers": [{"name": name, **{key: line.get(key) for key in ("five_hour", "week", "five_hour_resets", "week_resets", "at")}}
                                          for name, line in latest.items()],
            **out, "rates": [{"provider": provider, "model": model, "rate": rate} for (provider, model), rate in sorted(rates.items()) if (provider, model) in seen],
            "not_recorded": state != "measured"}


def period(entries_by_ref, start, end, tz, pr_of=lambda ref: None, roles=None, *, loaded, steps, titles=lambda ref: ref.partition("#")[2],
           epics=None, tasks=None, readings=(), tags_of=lambda ref: (lambda node: frozenset())):
    """The `ReportJson` of `[start, end)` (aware datetimes in `tz`). `tags_of` as in `week`. `steps`: the registry (`{name: StepSpec}`); `epics` and `tasks`:
    the snapshots and the listed tasks of the store; `readings`: the lines of providers.jsonl."""
    one_week = start.weekday() == 0 and (end - start) == timedelta(days=7) and start.time() == datetime.min.time()
    out = {"week": week_of(start) if one_week else None, "from": start.isoformat(), "to": end.isoformat(), "merged": [], "ended": [],
           "rounds": {}, "owner_answers": 0, "orchestrator_answers": 0, "gave_up": []}
    handles, entries_of = {}, {ref: [e for e in entries if isinstance(e, dict)] for ref, entries in sorted(entries_by_ref.items())}

    def inside(entry):
        at = local(entry.get("at"), tz)
        return at is not None and start <= at < end

    flag = lambda name, attribute: name in steps and getattr(steps[name], attribute)       # noqa: E731
    done = {"merged": [], "median_minutes": None, "longest": None, "epics": []}
    stuck = {"first_review": {"accepted": 0, "reviewed": 0}, "asked": 0, "waited_minutes": None, "round_limit": [], "gave_up": out["gave_up"],
             "fixes": [], "fixes_since": None, "causes": {}}
    review_steps = loaded.value("report.review_steps", [])
    causes = loaded.table("report.causes")
    stuck["causes"] = {name: 0 for name in causes}
    waited, taken, delivered = [], set(), set()
    for ref, entries in entries_of.items():
        tags = tags_of(ref)
        for entry in entries:
            if not inside(entry):
                continue
            if "delivers" in tags(entry.get("step")) and entry.get("result") == "ok":
                url = (entry.get("data") or {}).get("pr_url") or pr_of(ref)
                out["merged"].append({"ref": ref, "pr": url, "at": entry["at"]})
            if "ended" in entry:
                out["ended"].append({"ref": ref, "reason": entry["ended"], "at": entry["at"]})
            role = entry.get("role") or entry.get("started")
            if role and entry.get("started") and entry.get("handle") and (role in roles if roles is not None else entry.get("model")):
                handles.setdefault(role, set()).add(entry["handle"])
            if entry.get("source") == "owner" and entry.get("action") != REPIN:      # a repin moves the pin, it answers nothing
                out["owner_answers"] += 1
            elif entry.get("source") == ORCHESTRATOR and entry.get("result") == "answer":
                out["orchestrator_answers"] += 1
            asked = str(entry.get("asked", ""))
            if asked.endswith(": gave up") and ref not in out["gave_up"]:
                out["gave_up"].append(ref)
            if asked.endswith(": round limit") and ref not in stuck["round_limit"]:
                stuck["round_limit"].append(ref)
            if entry.get("result") is not None and flag(entry.get("step"), "takes") and entry["result"] == "ok":
                taken.add(ref)
            for name, rule in causes.items():
                if ("step" in rule and entry.get("step") == rule["step"] and entry.get("result") == rule["result"]) \
                        or ("aborted" in rule and entry.get("aborted") == rule["aborted"]) \
                        or ("waiting_prefix" in rule and entry.get("waiting") and str(entry.get("reason", "")).startswith(rule["waiting_prefix"])):
                    stuck["causes"][name] += 1
        for entry, minutes in answers(entries, tz):
            if inside(entry):
                stuck["asked"] += 1
                if minutes is not None:
                    waited.append(minutes)
        for one in rounds_of(entries):
            first = next((e for e in one if e.get("step") in review_steps and e.get("result") is not None), None)
            if first is not None and inside(first):
                stuck["first_review"]["reviewed"] += 1
                stuck["first_review"]["accepted"] += first["result"] in loaded.value(f"roles.{first['step']}.passes", [])
            began = next((local(e.get("at"), tz) for e in one if e.get("result") == "ok" and flag(e.get("step"), "takes")), None)
            for entry in one:
                if entry.get("result") == "ok" and flag(entry.get("step"), "delivers") and inside(entry):
                    finished = local(entry.get("at"), tz)
                    took = round((finished - began).total_seconds() / 60) if began and finished else None
                    url = (entry.get("data") or {}).get("pr_url") or pr_of(ref)
                    done["merged"].append({"ref": ref, "title": titles(ref), "pr": url, "at": entry["at"], "took_minutes": took})
                    delivered.add(ref)
    out["rounds"] = {role: len(found) for role, found in handles.items()}
    stuck["waited_minutes"] = round(sum(waited)) if waited else None
    took = [(m["took_minutes"], m["ref"]) for m in done["merged"] if m["took_minutes"] is not None]
    done["median_minutes"] = median([minutes for minutes, _ in took])
    if took:
        longest = max(took, key=lambda pair: pair[0])
        done["longest"] = {"ref": longest[1], "minutes": longest[0]}
    for ref, epic in sorted((epics or {}).items()):
        repository = ref.rpartition("#")[0]
        members = {f"{repository}#{number}" for number in epic.members}
        if not (members & (taken | delivered)):
            continue
        added = [m for m in epic.members.values() if (at := moment(m.first_seen, tz)) is not None and start <= at < end]
        first = moment(epic.first_read, tz)
        done["epics"].append({"ref": ref, "title": epic.title, "done": sum(m.state == "closed" for m in epic.members.values()),
                              "all": len(epic.members), "added": len(added), "added_known": first is not None and start >= first})
    labels = set(loaded.value("report.fix_labels", []))
    for ref, found in sorted((tasks or {}).items()):
        at = moment(found.created, tz)
        if at is not None and start <= at < end and labels & set(found.labels):
            stuck["fixes"].append(ref)
    stuck["fixes_since"] = min((found.first_listed for found in (tasks or {}).values()), default=None)
    return {**out, "done": done, "limits": limits_block(entries_of, start, end, tz, loaded, readings, roles, titles), "stuck": stuck}
