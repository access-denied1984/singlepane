"""git and gh helpers shared by the run commands: the delivery target, branch slugs, opening a pull request."""
import re
import subprocess
import sys
import tempfile
from pathlib import Path


class TargetError(Exception):
    pass


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def resolve_target(repo, target):
    """Resolve the configured delivery branch to a fixed local name and a commit source."""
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
    branch = max(candidates)[2]
    return branch, f"origin/{branch}"


def gh(repo, *args):
    return subprocess.run(["gh", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def gh_open_pr(repo, base, head, title, body, labels=(), reviewers=()):
    """Opens the pull request with `gh` and returns its URL; the text goes through a body file.

    Reviewers are requested through the REST endpoint (`gh pr edit --add-reviewer` can fail on a deprecated
    GraphQL field without applying anything); the author is never requested; a refusal is reported, not fatal."""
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
        print(f"harness: reviewers not requested for {url}: {(error.stderr or '').strip()[-200:]}", file=sys.stderr)
    return url


def slug(text, limit=40):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:limit].strip("-") or "epic"
