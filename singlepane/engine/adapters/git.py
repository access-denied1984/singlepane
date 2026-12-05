"""The engine's `Git` port on real git: one branch and one worktree per task, the base merged in by git, a push that
never forces, and cleanup after the task ends.

Names follow the repository's: branch `feat/sp-<number>/<slug of the title>`, folder `<root>/sp-<number>`. Every
action first looks whether it is already done, so a repeated call after a crash changes nothing.
"""
import subprocess
from pathlib import Path

from ...adapters.github.git_tools import git as run_git, slug
from ..ports import RemoteMoved

IDENTITY = ("-c", "user.name=singlepane", "-c", "user.email=singlepane@localhost")   # only when git has none


def connect(settings, repository, host=None):
    """The `Git` port of `repository`: its path, base (else the code host's default branch), worktree directory, branch
    and folder templates and remote, all from the settings (the shipped values are `repository_defaults` in defaults.toml)."""
    key = lambda name: f"repositories.{repository}.{name}"
    path = Path(settings.value(key("path"), ".")).expanduser()
    base = settings.value(key("base")) or (host.default_branch() if host else None)
    if not base:
        raise ValueError(f"engine: repository {repository!r} has no base: set {key('base')} or give the code host")
    root = settings.value(key("worktrees")) or path.resolve().parent / f"{path.resolve().name}-worktrees"
    return GitAdapter(path, base, Path(root).expanduser(), settings.repository_value(repository, "remote"),
                      settings.repository_value(repository, "branch"), settings.repository_value(repository, "folder"))


class GitAdapter:
    def __init__(self, repo, base, root, remote, branch, folder):
        self.repo, self.base, self.root, self.remote = Path(repo), base, Path(root), remote
        self.branch_template, self.folder_template = branch, folder

    def branch(self, task):
        return self.branch_template.format(number=task.number, slug=slug(task.title))

    def folder(self, task):
        return self.root / self.folder_template.format(number=task.number)

    def _worktrees(self):
        found, current = {}, None
        for line in run_git(self.repo, "worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "):
                current = line[9:]
            elif line.startswith("branch refs/heads/") and current:
                found[line[len("branch refs/heads/"):]] = current
        return found

    def _exists(self, ref):
        return subprocess.run(["git", "-C", str(self.repo), "rev-parse", "--verify", "-q", ref],
                              capture_output=True).returncode == 0

    def prepare(self, task, base=None):
        base = base or self.base
        branch, folder = self.branch(task), self.folder(task)
        if self._worktrees().get(branch) == str(folder) and folder.is_dir():
            return str(folder)
        run_git(self.repo, "fetch", self.remote)
        folder.parent.mkdir(parents=True, exist_ok=True)
        if self._exists(f"refs/heads/{branch}"):
            run_git(self.repo, "worktree", "add", str(folder), branch)
        else:
            start = f"{self.remote}/{branch}" if self._exists(f"refs/remotes/{self.remote}/{branch}") \
                else f"{self.remote}/{base}"
            run_git(self.repo, "worktree", "add", "--no-track", "-b", branch, str(folder), start)
        return str(folder)

    def commit(self, branch):
        folder = self._worktrees().get(branch)
        if not folder or not Path(folder).is_dir():
            return None
        return run_git(folder, "rev-parse", "HEAD").strip()

    def base_ahead(self, branch, base=None):
        if not self._exists(f"refs/heads/{branch}"):      # no branch yet: nothing to be behind
            return 0
        run_git(self.repo, "fetch", self.remote)
        return int(run_git(self.repo, "rev-list", "--count", f"{branch}..{self.remote}/{base or self.base}"))

    def _unfinished(self, folder):
        merging = subprocess.run(["git", "-C", str(folder), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                                 capture_output=True).returncode == 0
        return merging and bool(run_git(folder, "diff", "--name-only", "--diff-filter=U"))

    def conflict(self, branch):
        folder = self._worktrees().get(branch)
        return bool(folder) and Path(folder).is_dir() and self._unfinished(folder)

    def merge_base(self, folder, base=None):
        if self._unfinished(folder):
            return "conflict"
        run_git(folder, "fetch", self.remote)
        has_identity = subprocess.run(["git", "-C", str(folder), "config", "user.email"], capture_output=True).returncode == 0
        args = () if has_identity else IDENTITY
        try:
            run_git(folder, *args, "merge", "--no-edit", f"{self.remote}/{base or self.base}")
        except subprocess.CalledProcessError:
            if self._unfinished(folder):
                return "conflict"
            raise
        return "merged"

    def outgoing(self, folder, expected_remote_head):
        """The texts a push would publish: the branch's name and the message of each commit that neither the branch's remote
        head nor the remote base has (what the base already shows publicly is not this push's)."""
        branch = run_git(folder, "branch", "--show-current")
        known = [f"^{expected_remote_head}"] if expected_remote_head else []
        log = run_git(folder, "log", "--format=%B%x00", "HEAD", *known, f"^{self.remote}/{self.base}")
        return [branch, *(message.strip() for message in log.split("\0") if message.strip())]

    def push(self, folder, expected_remote_head):
        branch = run_git(folder, "branch", "--show-current")
        head = run_git(folder, "rev-parse", "HEAD")
        found = run_git(folder, "ls-remote", self.remote, f"refs/heads/{branch}").split()
        remote = found[0] if found else None
        if remote == head:
            return False
        if remote != expected_remote_head:
            raise RemoteMoved(f"{branch}: the remote head is {remote}, expected {expected_remote_head}")
        try:     # no force of any kind: git itself refuses a push that is not a fast-forward
            run_git(folder, "push", self.remote, f"HEAD:refs/heads/{branch}")
        except subprocess.CalledProcessError as error:
            raise RemoteMoved(f"{branch}: the push was refused: {(error.stderr or '').strip()[-200:]}") from error
        return True

    def cleanup(self, task):
        branch, folder = self.branch(task), self.folder(task)
        if branch in self._worktrees() or folder.exists():
            run_git(self.repo, "worktree", "remove", "--force", str(folder))
        run_git(self.repo, "worktree", "prune")
        if self._exists(f"refs/heads/{branch}"):
            run_git(self.repo, "branch", "-D", branch)
