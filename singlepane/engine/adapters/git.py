"""The engine's `Git` port on real git: one branch and one worktree per task, the base merged in by git, a push that
never forces, and cleanup after the task ends.

Names follow the repository's: branch `feat/sp-<number>/<slug of the title>`, folder `<root>/sp-<number>`. Every
action first looks whether it is already done, so a repeated call after a crash changes nothing.
"""
import subprocess
from pathlib import Path

from ...adapters.github.git_tools import git as run_git, slug
from .. import targets
from ..ports import RemoteMoved

IDENTITY = ("-c", "user.name=singlepane", "-c", "user.email=singlepane@localhost")   # only when git has none


def connect(settings, repository, host=None):
    """The `Git` port of `repository`: its path, base (else the code host's default branch), worktree directory, branch
    and folder templates and remote, all from the settings (the shipped values are `repository_defaults` in defaults.toml)."""
    key = lambda name: f"repositories.{repository}.{name}"
    path = Path(settings.value(key("path"), ".")).expanduser()
    base = settings.value(key("base"))      # a name, a glob or unset: the target of a task is resolved by `targets` and journalled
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

    def _folder_of(self, folder):
        """`folder` as a path: a relative one is under the worktrees directory."""
        path = Path(folder)
        return path if path.is_absolute() else self.root / path

    def ref_of(self, target, base_from="remote"):
        """The ref `target` is read from: `<remote>/<target>` for `remote`, the local branch for `local`."""
        return targets.ref_of(self.remote, target, base_from)

    def branches(self, pattern, where, fetch):
        """`[(name, commit unix time)]` of the branches matching `pattern` on the remote (`where = "remote"`, the remote's name
        stripped) or the local ones; `git fetch` first only when `fetch`."""
        if fetch:
            run_git(self.repo, "fetch", self.remote)
        prefix = f"refs/remotes/{self.remote}/" if where == "remote" else "refs/heads/"
        rows = run_git(self.repo, "for-each-ref", "--format=%(refname)%09%(committerdate:unix)", f"{prefix}{pattern}")
        found = []
        for row in rows.splitlines():
            ref, stamp = row.split("\t", 1)
            found.append((ref.removeprefix(prefix), int(stamp)))
        return found

    def branch_head(self, branch, where):
        """The commit of the branch `branch` (local, or the remote's tracking ref); None when there is none. No worktree is involved."""
        ref = f"refs/remotes/{self.remote}/{branch}" if where == "remote" else f"refs/heads/{branch}"
        done = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "--verify", "-q", ref], capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None

    def worktree(self, branch, folder, start, fetch=True):
        """The folder of the worktree of `branch`: the one it has already (wherever it is), else `folder` made on it, from the remote
        branch when there is one, else from `start`, else from the remote base."""
        existing = self._worktrees().get(branch)
        if existing and Path(existing).is_dir():
            return existing
        target = self._folder_of(folder)
        if fetch:
            run_git(self.repo, "fetch", self.remote)
        target.parent.mkdir(parents=True, exist_ok=True)
        if self._exists(f"refs/heads/{branch}"):
            run_git(self.repo, "worktree", "add", str(target), branch)
        else:
            first = f"{self.remote}/{branch}"
            begin = first if self._exists(f"refs/remotes/{first}") else (start or f"{self.remote}/{self.base}")
            run_git(self.repo, "worktree", "add", "--no-track", "-b", branch, str(target), begin)
        return str(target)

    def checkout_commit(self, fetch_ref, commit, folder):
        """A detached worktree at exactly `commit`, which `git fetch <remote> <fetch_ref>` brought (a PR's `pull/<N>/head`, a fork's too);
        ValueError when the ref does not hold that commit."""
        target = self._folder_of(folder)
        if target.is_dir() and run_git(target, "rev-parse", "HEAD").strip() == commit:
            return str(target)
        run_git(self.repo, "fetch", self.remote, fetch_ref)
        fetched = run_git(self.repo, "rev-parse", "FETCH_HEAD").strip()
        held = subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", commit, fetched], capture_output=True)
        if held.returncode != 0:
            raise ValueError(f"{fetch_ref} does not hold the commit {commit}")
        if target.is_dir():
            run_git(target, "checkout", "--detach", commit)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            run_git(self.repo, "worktree", "add", "--detach", str(target), commit)
        if run_git(target, "rev-parse", "HEAD").strip() != commit:
            raise ValueError(f"the worktree {target} is not at {commit}")
        return str(target)

    def prepare(self, task, base=None, base_from="remote", fetch=True):
        return self.worktree(self.branch(task), str(self.folder(task)), self.ref_of(base or self.base, base_from), fetch)

    def commit(self, branch):
        folder = self._worktrees().get(branch)
        if not folder or not Path(folder).is_dir():
            return None
        return run_git(folder, "rev-parse", "HEAD").strip()

    def base_ahead(self, branch, base=None, base_from="remote", fetch=True):
        if not self._exists(f"refs/heads/{branch}"):      # no branch yet: nothing to be behind
            return 0
        if fetch:
            run_git(self.repo, "fetch", self.remote)
        return int(run_git(self.repo, "rev-list", "--count", f"{branch}..{self.ref_of(base or self.base, base_from)}"))

    def _unfinished(self, folder):
        merging = subprocess.run(["git", "-C", str(folder), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                                 capture_output=True).returncode == 0
        return merging and bool(run_git(folder, "diff", "--name-only", "--diff-filter=U"))

    def conflict(self, branch):
        folder = self._worktrees().get(branch)
        return bool(folder) and Path(folder).is_dir() and self._unfinished(folder)

    def merge_base(self, folder, base=None, base_from="remote", fetch=True):
        if self._unfinished(folder):
            return "conflict"
        if fetch:
            run_git(folder, "fetch", self.remote)
        has_identity = subprocess.run(["git", "-C", str(folder), "config", "user.email"], capture_output=True).returncode == 0
        args = () if has_identity else IDENTITY
        try:
            run_git(folder, *args, "merge", "--no-edit", self.ref_of(base or self.base, base_from))
        except subprocess.CalledProcessError:
            if self._unfinished(folder):
                return "conflict"
            raise
        return "merged"

    def _public(self):
        """The arguments that leave out what the remote base shows publicly already: the base itself, every branch a glob base
        matches, or (no base set here: the target is the host's default) everything the remote has."""
        if not self.base:
            return ["--not", f"--remotes={self.remote}"]
        if any(c in self.base for c in "*?["):
            return ["--not", f"--glob=refs/remotes/{self.remote}/{self.base}"]
        return [f"^{self.remote}/{self.base}"]

    def outgoing(self, folder, expected_remote_head):
        """The texts a push would publish: the branch's name and the message of each commit that neither the branch's remote
        head nor the remote base has (what the base already shows publicly is not this push's)."""
        branch = run_git(folder, "branch", "--show-current")
        known = [f"^{expected_remote_head}"] if expected_remote_head else []
        log = run_git(folder, "log", "--format=%B%x00", "HEAD", *known, *self._public())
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
        self.remove(self.branch(task), str(self.folder(task)))

    def remove(self, branch, folder):
        """Remove the worktree of `branch` (else at `folder`) and the local `branch`; a detached worktree has `branch` None."""
        found = (self._worktrees().get(branch) if branch else None) or str(self._folder_of(folder))
        if Path(found).exists() or (branch and branch in self._worktrees()):
            run_git(self.repo, "worktree", "remove", "--force", found)
        run_git(self.repo, "worktree", "prune")
        if branch and self._exists(f"refs/heads/{branch}"):
            run_git(self.repo, "branch", "-D", branch)
