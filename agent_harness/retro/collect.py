#!/usr/bin/env python3
"""Collects human review comments into raw/human/ and reports what the ledger has not assessed yet.

    collect.py [--repo OWNER/NAME]       fetch new comments of every source in ledger/sources.json
    collect.py --status [--project P]    what waits for the retro; one GitHub search per repository

`sources.json` lists `repos` (pull request comments, by GitHub repository) and `sessions` (for a project
without pull requests, where the owner reviews in agent sessions: their messages and the reports of
reviewer roles, read from session journals on this machine by sessions.py into raw/session/ and raw/role/).

Paths are in the data repository: $AGENT_DATA_DIR, or agent-data next to the playbook. Review data stays
on the machine where the work happens; the playbook holds only rules and tools.

A comment is stored once, keyed by its URL, so a run can be repeated or interrupted safely. A run fetches
the pull requests updated since the previous run of that repository, because comments keep arriving on
old pull requests. "Assessed" is derived, not stored: a human comment is assessed once a ledger record
carries its URL; an agent review run once a ledger record names its file in `run`.
"""

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sessions import session_rows  # noqa: E402

DATA = Path(os.environ.get("AGENT_DATA_DIR") or Path(__file__).resolve().parents[2] / "agent-data")
SOURCES = DATA / "ledger" / "sources.json"
LEDGER = DATA / "ledger" / "findings.jsonl"
RAW_HUMAN = DATA / "raw" / "human"
RAW_AGENT = DATA / "raw" / "agent"
RAW_SESSION = DATA / "raw" / "session"
RAW_ROLE = DATA / "raw" / "role"
NO_DATA = 3


def gh_json(*args):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else []


def gh_lines(*args):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_sources():
    return json.loads(SOURCES.read_text())


def save_sources(sources):
    SOURCES.write_text(json.dumps(sources, indent=2) + "\n")


def is_bot(user):
    return user.get("type") == "Bot" or user.get("login", "").endswith("[bot]")


def fetch_pr(repo, pr):
    number, author = pr["number"], pr["author"]["login"]
    base = {"repo": repo, "pr": number, "pr_author": author}
    comments = gh_lines("api", f"repos/{repo}/pulls/{number}/comments", "--paginate", "--jq", ".[]")
    reviews = gh_lines("api", f"repos/{repo}/pulls/{number}/reviews", "--paginate", "--jq", ".[]")
    rows = [
        {**base, "user": c["user"]["login"], "path": c["path"], "commit": c["original_commit_id"],
         "url": c["html_url"], "reply": c.get("in_reply_to_id") is not None, "created_at": c["created_at"],
         "body": c["body"]}
        for c in comments if not is_bot(c["user"])
    ]
    rows += [
        {**base, "user": r["user"]["login"], "path": None, "commit": r["commit_id"], "url": r["html_url"],
         "reply": False, "created_at": r.get("submitted_at"), "body": r["body"]}
        for r in reviews if r.get("body") and r.get("user") and not is_bot(r["user"])
    ]
    return rows


def collect(repo, source):
    started = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    search = f"updated:>={source['collected_at'][:10]}" if source.get("collected_at") else ""
    prs = gh_json("pr", "list", "--repo", repo, "--state", "all", "--limit", "2000", "--search", search,
                  "--json", "number,author")
    prs = [pr for pr in prs if not pr["author"].get("is_bot")]

    known = {row["url"] for path in RAW_HUMAN.glob("*.jsonl") for row in read_jsonl(path)}
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = [row for batch in pool.map(lambda pr: fetch_pr(repo, pr), prs) for row in batch]
    new = sorted((row for row in rows if row["url"] not in known), key=lambda row: (row["pr"], row["created_at"] or ""))

    out = RAW_HUMAN / f"{source['project']}.jsonl"
    if new:
        with out.open("a") as file:
            for row in new:
                record = {**row, "project": source["project"], "stack": source["stack"]}
                file.write(json.dumps(record, ensure_ascii=False) + "\n")
    source["collected_at"] = started
    print(f"{repo}: {len(prs)} pull requests updated, {len(new)} new comments -> {out}")


def collect_sessions(project, source):
    started = datetime.now(timezone.utc).replace(microsecond=0)
    since = datetime.fromisoformat(source["collected_at"]).timestamp() if source.get("collected_at") else None
    outputs = {"owner": RAW_SESSION / f"{project}.jsonl", "role": RAW_ROLE / f"{project}.jsonl"}
    known = {row["url"] for path in outputs.values() for row in read_jsonl(path)}
    counts = {"owner": 0, "role": 0}
    files = {}
    try:
        for row in session_rows(source, since):
            if row["url"] in known:
                continue
            known.add(row["url"])
            kind = row.pop("kind")
            if kind not in files:
                outputs[kind].parent.mkdir(parents=True, exist_ok=True)
                files[kind] = outputs[kind].open("a")
            files[kind].write(json.dumps({**row, "project": project, "stack": source["stack"]}, ensure_ascii=False) + "\n")
            counts[kind] += 1
    finally:
        for file in files.values():
            file.close()
    source["collected_at"] = started.isoformat()
    print(f"{project}: {counts['owner']} new owner messages -> {outputs['owner']}, "
          f"{counts['role']} new role reports -> {outputs['role']}")


def status(sources, project):
    ledger = read_jsonl(LEDGER)
    assessed_urls = {record["url"] for record in ledger if record.get("url")}
    assessed_runs = {record["run"] for record in ledger if record.get("run")}
    result = []
    for repo, source in sources.get("repos", {}).items():
        if project and source["project"] != project:
            continue
        raw = [row for path in RAW_HUMAN.glob("*.jsonl") for row in read_jsonl(path)]
        pending = sum(
            1 for row in raw
            if row["repo"] == repo and not row["reply"] and row["url"] not in assessed_urls
        )
        runs = sorted(p.stem for p in (RAW_AGENT / source["project"]).glob("*.jsonl") if p.stem not in assessed_runs)
        updated = None
        if source.get("collected_at"):
            try:
                found = gh_json("api", "-X", "GET", "search/issues", "-f",
                                f"q=repo:{repo} is:pr updated:>={source['collected_at'][:10]}", "--jq", "{n: .total_count}")
                updated = found["n"]
            except (subprocess.CalledProcessError, KeyError, TypeError):
                updated = None
        result.append({"repo": repo, "project": source["project"], "collected_at": source.get("collected_at"),
                       "pending_comments": pending, "pending_agent_runs": runs, "prs_updated_since": updated})
    for name, source in sources.get("sessions", {}).items():
        if project and name != project:
            continue
        owner = [row for row in read_jsonl(RAW_SESSION / f"{name}.jsonl") if row["url"] not in assessed_urls]
        roles = [row for row in read_jsonl(RAW_ROLE / f"{name}.jsonl") if row["url"] not in assessed_urls]
        result.append({"sessions": name, "project": name, "collected_at": source.get("collected_at"),
                       "pending_owner_messages": len(owner), "pending_role_reports": len(roles)})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--project")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if not SOURCES.is_file():
        print(f"no {SOURCES}: set AGENT_DATA_DIR or create the data repository next to the playbook", file=sys.stderr)
        sys.exit(NO_DATA)
    sources = load_sources()
    if args.status:
        result = status(sources, args.project)
        if args.json:
            print(json.dumps(result))
            return
        for item in result:
            if "sessions" in item:
                print(f"{item['project']}: {item['pending_owner_messages']} owner messages and "
                      f"{item['pending_role_reports']} role reports not assessed; sessions collected "
                      f"{item['collected_at'] or 'never'}")
                continue
            updated = "unknown" if item["prs_updated_since"] is None else item["prs_updated_since"]
            print(f"{item['project']}: {item['pending_comments']} comments and {len(item['pending_agent_runs'])} "
                  f"agent review runs not assessed; {updated} pull requests updated since "
                  f"{item['collected_at'] or 'never'}")
        return

    for repo, source in sources.get("repos", {}).items():
        if args.repo and repo != args.repo or args.project and source["project"] != args.project:
            continue
        collect(repo, source)
        save_sources(sources)
    for name, source in sources.get("sessions", {}).items():
        if args.repo or args.project and name != args.project:
            continue
        collect_sessions(name, source)
        save_sources(sources)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"gh failed: {' '.join(error.cmd)}\n{error.stderr}")
