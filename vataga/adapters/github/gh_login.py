"""The repository and the token of the `gh` login on this machine."""
import subprocess

from ...ports.tracker import TrackerError


def repo_slug(repo):
    """`OWNER/NAME` of the repository in the folder `repo` (`gh repo view`)."""
    try:
        return subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=repo,
                              check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise TrackerError("GitHub: cannot read the repository from `gh repo view`; log in with `gh auth login`") from None


def gh_token(repo):
    """The token of the existing GitHub login (`gh auth token`), never stored."""
    try:
        done = subprocess.run(["gh", "auth", "token"], cwd=repo, check=True, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise TrackerError("GitHub: no login for `gh`; run `gh auth login`") from None
    return done.stdout.strip()
