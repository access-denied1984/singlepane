"""Keeps the project's clone on the target branch level with the remote after a PR was merged there.

The running package may live in that clone: until it follows the remote the machine keeps running old code.
Only a clean tree on the target branch itself is moved, and only by a fast-forward; anything else is left alone.
"""
import subprocess

REMOTE = "origin"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def fast_forward(repo, branch):
    """Fast-forwards `branch` of the clone `repo` to `origin/<branch>`; returns `(state, detail)`: `updated`,
    `current` (nothing to move) or `left` (nothing was changed; `detail` says why)."""
    fetched = _git(repo, "fetch", "--quiet", REMOTE, branch)
    if fetched.returncode:
        return "left", f"cannot fetch {REMOTE}/{branch}: {fetched.stderr.strip() or fetched.stdout.strip()}"
    checked_out = _git(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
    if checked_out != branch:
        return "left", f"{checked_out or 'a detached HEAD'} is checked out, not {branch}"
    if _git(repo, "status", "--porcelain").stdout.strip():
        return "left", "the work tree has uncommitted changes"
    before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    merged = _git(repo, "merge", "--ff-only", "--quiet", f"{REMOTE}/{branch}")
    if merged.returncode:
        return "left", f"{branch} is not a fast-forward of {REMOTE}/{branch}"
    return ("current", "") if _git(repo, "rev-parse", "HEAD").stdout.strip() == before else ("updated", "")
