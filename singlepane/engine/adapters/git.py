"""The engine's `Git` port on real git: one branch and one worktree per task, the base merged in by git, a push that
never forces, and cleanup after the task ends.

Names follow the repository's: branch `feat/sp-<number>/<slug of the title>`, folder `<root>/sp-<number>`. Every
action first looks whether it is already done, so a repeated call after a crash changes nothing.
"""
import fcntl
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from ...adapters.github.git_tools import git as run_git, slug
from .. import targets
from ..ports import LockTimeout, MergePlan, PushRefused, RemoteMoved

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


def status_outside(folder, keep):
    """The paths `git status --porcelain --untracked-files=all` lists in `folder` outside the directory `keep` (tracked changes too)."""
    out = subprocess.run(["git", "-C", str(folder), "status", "--porcelain", "-z", "--untracked-files=all"],
                         check=True, capture_output=True, text=True).stdout
    entries, paths = out.split("\0"), []
    while entries:
        entry = entries.pop(0)
        if len(entry) < 4:
            continue
        if entry[0] in "RC":        # a rename or copy is followed by the path it came from
            entries.pop(0)
        paths.append(entry[3:])
    return [path for path in paths if path != keep.rstrip("/") and not path.startswith(keep.rstrip("/") + "/")]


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

    def worktree_of(self, branch):
        """The folder of the worktree `branch` is checked out in; None without one."""
        folder = self._worktrees().get(branch)
        return folder if folder and Path(folder).is_dir() else None

    def ensure_branch(self, name, start, publish):
        """The branch `name` at `start` (a ref) when it is missing; True when it was made. `publish`: the remote is the source of truth: a remote branch of that
        name is kept as it is (fetched, nothing local moved, nothing pushed); else `start`'s commit is pushed as it, with no local branch made. Without
        `publish` the local branch is made. The caller holds the integration lock."""
        if not publish:
            if self._exists(f"refs/heads/{name}"):
                return False
            run_git(self.repo, "branch", name, start)
            return True
        if run_git(self.repo, "ls-remote", self.remote, f"refs/heads/{name}").split():
            self.fetch(f"refs/heads/{name}:refs/remotes/{self.remote}/{name}")
            return False
        return self.push_branch(name, run_git(self.repo, "rev-parse", start).strip(), None)

    def sync_branch(self, folder, branch, fetch):
        """The worktree `folder` (on `branch`) brought to the remote branch's head by a fast-forward, the files with the branch. `fetch` reads the remote first, else the
        tracking ref is used as it is. `missing`: no such remote branch; `diverged`: the worktree has changes, or neither head holds the other (nothing is touched);
        `current`: the worktree has the remote head already (or more); else `synced`."""
        ref = f"refs/remotes/{self.remote}/{branch}"
        if fetch:
            self.fetch(f"+refs/heads/{branch}:{ref}")
        if not self._exists(ref):
            return "missing"
        if run_git(folder, "status", "--porcelain").strip():
            return "diverged"
        remote = run_git(folder, "rev-parse", ref).strip()
        head = run_git(folder, "rev-parse", "HEAD").strip()
        if self._ancestor(remote, head):
            return "current"
        if not self._ancestor(head, remote):
            return "diverged"
        run_git(folder, "merge", "--ff-only", ref)
        return "synced"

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

    def checkout_detached(self, start, folder, fetch=True):
        """`(folder, commit)`: a detached worktree at `folder` (made, else moved) at the head of the ref `start`; the remote is read first when `fetch`."""
        if fetch:
            run_git(self.repo, "fetch", self.remote)
        commit = run_git(self.repo, "rev-parse", f"{start}^{{commit}}").strip()
        target = self._folder_of(folder)
        if target.is_dir():
            run_git(target, "checkout", "--detach", commit)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            run_git(self.repo, "worktree", "add", "--detach", str(target), commit)
        return str(target), commit

    def prepare(self, task, base=None, base_from="remote", fetch=True):
        return self.worktree(self.branch(task), str(self.folder(task)), self.ref_of(base or self.base, base_from), fetch)

    def commit(self, branch):
        folder = self._worktrees().get(branch)
        if not folder or not Path(folder).is_dir():
            return None
        return run_git(folder, "rev-parse", "HEAD").strip()

    def status_outside(self, folder, keep):
        return status_outside(folder, keep)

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

    # ---- delivery into a target branch: every write to a target runs under the integration lock

    def main_checkout(self):
        return str(self.repo)

    @contextmanager
    def integration_lock(self, wait):
        """The lock of every write to a target (a file lock in the repository's git directory, no state): `LockTimeout` when it stays held for `wait` seconds."""
        path = Path(run_git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "singlepane-integration.lock"
        deadline = time.monotonic() + wait
        with path.open("w") as handle:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout(f"the integration lock of {self.repo} is held") from None
                    time.sleep(0.05)
            yield

    def _ancestor(self, ancestor, descendant):
        return subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", ancestor, descendant], capture_output=True).returncode == 0

    def _identity(self):
        has = subprocess.run(["git", "-C", str(self.repo), "config", "user.email"], capture_output=True).returncode == 0
        return () if has else IDENTITY

    def checkout_busy(self, target, checkout):
        """`checkout` is not on `target`, or has changes (modified, staged or untracked files): a merge into `target` waits."""
        return self.checkout_state(target, checkout) is not True

    def _on(self, target, checkout):
        done = subprocess.run(["git", "-C", str(checkout), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True)
        return done.returncode == 0 and done.stdout.strip() == target

    def _equals(self, checkout, commit):
        """The tracked files of `checkout`, in the index and on disk, are exactly those of `commit`."""
        return all(subprocess.run(["git", "-C", str(checkout), *args, "--quiet", commit], capture_output=True).returncode == 0
                   for args in (("diff",), ("diff", "--cached")))

    def checkout_state(self, target, checkout):
        """None when `checkout` is not on `target`; else whether it is the target's head with no change at all (untracked files count)."""
        if not self._on(target, checkout):
            return None
        head = self.branch_head(target, "local")
        return run_git(checkout, "rev-parse", "HEAD") == head and run_git(checkout, "status", "--porcelain", "--untracked-files=all") == ""

    def prepare_merge(self, target, head, message, up_to_date, checkout):
        """Under the lock: read the target and decide. `already` (head is in the target), `busy` (the checkout is not on the target or has changes),
        `behind` (`up_to_date` and the target has what head has not), `conflict` (nothing written), else `ready` with the merge commit built
        (an object, no ref moves). Writes no ref."""
        old = self.branch_head(target, "local")
        if old is None:
            raise ValueError(f"the target {target} has no local branch")
        if self._ancestor(head, old):
            return MergePlan(old, None, "already")
        if self.checkout_busy(target, checkout):
            return MergePlan(old, None, "busy")
        if up_to_date and not self._ancestor(old, head):
            return MergePlan(old, None, "behind")
        new = self._merge_commit(old, head, message)
        return MergePlan(old, new, "ready" if new else "conflict")

    def _merge_commit(self, base, head, message):
        """A commit with exactly the parents `base` and `head` and the merged tree; None on a conflict. Writes objects only."""
        found = subprocess.run(["git", "-C", str(self.repo), "merge-tree", "--write-tree", base, head], capture_output=True, text=True)
        if found.returncode == 1:
            return None
        if found.returncode != 0:
            raise subprocess.CalledProcessError(found.returncode, found.args, found.stdout, found.stderr)
        tree = found.stdout.splitlines()[0]
        return run_git(self.repo, *self._identity(), "commit-tree", tree, "-p", base, "-p", head, "-m", message)

    def build_merge(self, base, head, message):
        return self._merge_commit(base, head, message)

    def apply_merge(self, target, old, new, checkout):
        """Move the target from `old` to `new` (a compare-and-swap) and the checkout's files with it. `moved`: the target was not `old` any
        more, nothing changed. `checkout not updated`: the ref moved but the files did not (they changed meanwhile, or git refused)."""
        try:
            run_git(self.repo, "update-ref", f"refs/heads/{target}", new, old)
        except subprocess.CalledProcessError:
            return "moved"
        return self._follow(old, new, checkout)

    def _follow(self, old, new, checkout):
        if not self._equals(checkout, old):
            return "checkout not updated"
        try:
            run_git(checkout, "read-tree", "-m", "-u", old, new)
        except subprocess.CalledProcessError:
            return "checkout not updated"
        return "applied"

    def recover_merge(self, target, old, new, checkout):
        """What a merge killed after its `started` entry left: `applied` (target and files are `new`; the files are brought there when they
        still are `old`), `not applied` (the target is `old`: start again), else `checkout not updated`."""
        now = self.branch_head(target, "local")
        if now == old:
            return "not applied"
        if now != new:
            return "checkout not updated"
        if self._equals(checkout, new):
            return "applied"
        return self._follow(old, new, checkout)

    def contains(self, ancestor, head, fetch):
        if fetch:
            run_git(self.repo, "fetch", self.remote)
        return self._ancestor(ancestor, head)

    def changed_paths(self, base, head):
        return run_git(self.repo, "diff", "--name-only", f"{base}...{head}").splitlines()

    def changed_lines(self, base, head, path):
        found = []
        for line in run_git(self.repo, "diff", "-U0", "--no-color", f"{base}...{head}", "--", path).splitlines():
            hunk = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            for first, count in ((hunk[1], hunk[2]), (hunk[3], hunk[4])) if hunk else ():
                size = 1 if count is None else int(count)
                if size:
                    found.append((int(first), int(first) + size - 1))
        return found

    def fetch(self, *refs):
        run_git(self.repo, "fetch", self.remote, *refs)

    def merge_outgoing(self, target, new):
        log = run_git(self.repo, "log", "--format=%B%x00", new, "--not", f"--remotes={self.remote}")
        return [target, *(message.strip() for message in log.split("\0") if message.strip())]

    def push_merge(self, target, expected, new):
        """`new` as the remote `target`, over exactly `expected` (a lease on it: a target that moved anywhere, even to an ancestor of `new`, rejects the push)."""
        return self._lease_push(target, expected, new)

    def push_branch(self, name, source, expected):
        """`source` (an exact commit, never a branch name) as the remote branch `name`, over exactly `expected` (None: the remote has no such branch):
        a compare-and-swap that is never a force in effect, because `source` must descend from `expected`. False when the remote head is `source` already;
        RemoteMoved when the remote head is not `expected` or `source` does not descend from it."""
        found = run_git(self.repo, "ls-remote", self.remote, f"refs/heads/{name}").split()
        current = found[0] if found else None
        if current == source:
            return False
        if current != expected:
            raise RemoteMoved(f"{name}: the remote head is {current}, expected {expected}")
        if expected and not self._ancestor(expected, source):
            raise RemoteMoved(f"{name}: {source} does not descend from the remote head {expected}")
        return self._lease_push(name, expected, source)

    def _lease_push(self, name, expected, source):
        try:
            run_git(self.repo, "push", f"--force-with-lease=refs/heads/{name}:{expected or ''}", self.remote, f"{source}:refs/heads/{name}")
        except subprocess.CalledProcessError as error:
            text = (error.stderr or "").strip()
            if "protected branch" in text or "GH006" in text or "hook declined" in text:
                raise PushRefused(f"{name}: the remote refuses direct pushes: {text[-200:]}") from error
            raise RemoteMoved(f"{name}: the push was refused: {text[-200:]}") from error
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
