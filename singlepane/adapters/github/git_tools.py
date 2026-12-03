"""git and gh helpers shared by the run commands: the delivery target, branch slugs, opening a pull request."""
import re
import subprocess
from datetime import date
import sys
import tempfile
from pathlib import Path

from ...core import alarms


class TargetError(Exception):
    pass


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


DAY_MONTH = re.compile(r"^release-(\d{1,2})-(\d{1,2})$")


def release_date(branch, today):
    """`release-DD-MM` as a date: the year that puts it within half a year of today (names carry no year)."""
    found = DAY_MONTH.match(branch)
    if not found:
        return None
    day, month = int(found.group(1)), int(found.group(2))
    try:
        dates = [date(year, month, day) for year in (today.year - 1, today.year, today.year + 1)]
    except ValueError:
        return None
    return min(dates, key=lambda d: abs((d - today).days))


def resolve_target(repo, target, today=None):
    """Resolve the configured delivery branch to a fixed local name and a commit source. `release-*` is the newest
    release branch on origin: by the date in a `release-DD-MM` name when every name has one (5 December is newer
    than 26 November), else by the version in the name; commit date breaks ties."""
    if target != "release-*":
        if "*" in target:
            raise TargetError(f"unsupported delivery target pattern {target!r}")
        return target, target
    try:
        git(repo, "fetch", "origin")
        rows = git(repo, "for-each-ref", "--format=%(refname:short)%09%(committerdate:unix)",
                   "refs/remotes/origin/release-*")
    except subprocess.CalledProcessError as error:
        raise TargetError("could not fetch origin to resolve release-* delivery target") from error

    candidates = []
    for row in rows.splitlines():
        ref, timestamp = row.split("\t", 1)
        branch = ref.removeprefix("origin/")
        version = re.findall(r"\d+|[^\d]+", branch.removeprefix("release-"))
        version_key = tuple((0, int(part)) if part.isdigit() else (1, part.casefold()) for part in version)
        candidates.append((version_key, int(timestamp), branch))
    if not candidates:
        raise TargetError("no origin/release-* branches found after fetch")
    today = today or date.today()
    dated = [(release_date(name, today), stamp, name) for _, stamp, name in candidates]
    if all(d is not None for d, _, _ in dated):
        candidates = dated
    branch = max(candidates)[2]
    return branch, f"origin/{branch}"


def gh(repo, *args):
    return subprocess.run(["gh", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def gh_open_pr(repo, base, head, title, body, labels=(), reviewers=()):
    """Opens the pull request with `gh` and returns its URL; the text goes through a body file.

    Reviewers are requested through the REST endpoint (`gh pr edit --add-reviewer` can fail on a deprecated
    GraphQL field without applying anything); the author is never requested; a refusal is reported, not fatal.

    An open pull request of the branch is reused, not opened again: a run that died after the PR was opened and before
    it stored the link finds it here (the effect is checked before it is repeated)."""
    existing = gh(repo, "pr", "list", "--head", head, "--state", "open", "--json", "url", "--jq", ".[0].url // empty")
    if existing:
        return existing.splitlines()[-1]
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
        handle.write(body)
    try:
        args = ["pr", "create", "--base", base, "--head", head, "--title", title, "--body-file", handle.name]
        for label in labels:
            args += ["--label", label]
        url = gh(repo, *args).splitlines()[-1]
    finally:
        Path(handle.name).unlink(missing_ok=True)
    try:
        author = gh(repo, "api", "user", "--jq", ".login")
        wanted = [login for login in reviewers if login != author]
        if wanted:
            number = url.rstrip("/").rsplit("/", 1)[-1]
            gh(repo, "api", "-X", "POST", f"repos/{{owner}}/{{repo}}/pulls/{number}/requested_reviewers",
               *[part for login in wanted for part in ("-f", f"reviewers[]={login}")])
    except subprocess.CalledProcessError as error:
        alarms.report(f"reviewers not requested for {url}: {(error.stderr or '').strip()[-200:]}")
    return url


def slug(text, limit=40):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:limit].strip("-") or "epic"
