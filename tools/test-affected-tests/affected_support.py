"""Common rig of the `tools/test-affected` checks: throwaway repositories, stub suites and the base classes of the parts."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


HERE = Path(__file__).resolve().parent.parent


TOOL = HERE / "test-affected"


REPO_ROOT = HERE.parent


REAL_CONFIG = HERE / "test-affected.json"


def setUpModule():
    isolated = tempfile.mkdtemp(prefix="test-affected-tmpdir-")
    previous = os.environ.get("TMPDIR")
    os.environ["TMPDIR"] = isolated

    def restore():
        if previous is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = previous
        shutil.rmtree(isolated, ignore_errors=True)
    unittest.addModuleCleanup(restore)


def git(repo, *args, env=None, check=True):
    result = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, env=env,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {args} failed: {result.stdout}\n{result.stderr}")
    return result


def write(repo, rel, content):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


SERIAL = {"TEST_AFFECTED_CAPACITY": "1", "TEST_AFFECTED_PARALLEL": "1", "TEST_AFFECTED_STOP_GRACE": "1"}


class Launched(subprocess.Popen[str]):
    out_path: Path
    err_path: Path


def must(found: re.Match[str] | None) -> re.Match[str]:
    assert found is not None
    return found


def subuid_namespace_available():
    if not shutil.which("unshare"):
        return False
    probe = subprocess.run(["unshare", "--map-root-user", "--map-auto", "true"], capture_output=True)
    return probe.returncode == 0


class ToolTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-affected-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def own_queue_env(self):
        return dict({k: v for k, v in os.environ.items() if not k.startswith("TEST_AFFECTED")}, **SERIAL)

    def seed_peaks(self, repo, peaks, at=None):
        """A memory.peak measurement of a green full run of a suite, by default newer than any run of the test itself."""
        common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        for name, mib in peaks.items():
            digest = hashlib.sha1(f"seed {name} {mib} {at}".encode()).hexdigest()
            entry = common / "test-affected-results" / f"{digest}-{digest[:16]}"
            entry.mkdir(parents=True, exist_ok=True)
            (entry / "all.json").write_text(json.dumps({
                "suite": name, "ok": True, "modules": None, "at": at or time.time() + 86400,
                "line": f"OK   {name}, peak {mib} MiB"}), encoding="utf-8")

    def make_repo(self):
        repo = self.tmp / f"repo-{len(list(self.tmp.iterdir()))}"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "test@example.invalid")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "commit.gpgsign", "false")
        return repo

    def commit_all(self, repo, message):
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", message)
        return git(repo, "rev-parse", "HEAD").stdout.strip()

    def write_config(self, repo, config):
        path = repo / "affected.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path

    def run_tool(self, repo, config_path, *args, timeout=20, env=None):
        return subprocess.run(
            [sys.executable, str(TOOL), "--config", str(config_path), *args],
            cwd=str(repo), capture_output=True, text=True, timeout=timeout,
            env=dict(self.own_queue_env(), **(env or {})),
        )

    def suite_line(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("suites:"):
                rest = line[len("suites:"):].strip()
                if rest == "none":
                    return []
                return [part.strip() for part in rest.split(",")]
        self.fail(f"no 'suites:' line in the output: {stdout!r}")

    def container_line(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("container:"):
                return line[len("container:"):].strip()
        self.fail(f"no 'container:' line in the output: {stdout!r}")

    def has_line(self, stdout, pattern):
        regex = re.compile(pattern)
        return any(regex.match(line) for line in stdout.splitlines())


MARK_SCRIPT = (
    "import os, sys, time\n"
    "marks, name, gates = sys.argv[1:4]\n"
    "def mark(kind):\n"
    "    with open(marks, 'a') as f:\n"
    "        f.write(kind + ' ' + name + ' ' + repr(time.time()) + '\\n')\n"
    "mark('start')\n"
    "deadline = time.time() + 60\n"
    "while not os.path.exists(os.path.join(gates, name)) and time.time() < deadline:\n"
    "    time.sleep(0.01)\n"
    "mark('end')\n"
)


class QueueHarness(ToolTestCase):
    """Queue rig: runs in the background, a stub suite holds until release(name), start and end marks in time."""

    QUIET = 0.5

    def setUp(self):
        super().setUp()
        self.tmp = self.tmp.resolve()
        self.marks = self.tmp / "marks.txt"
        self.gates = self.tmp / "gates"
        self.gates.mkdir()
        self.launched = []
        self.addCleanup(self.kill_launched)

    def kill_launched(self):
        import signal
        for proc in self.launched:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()

    def clean_env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TEST_AFFECTED")}
        env.update(SERIAL)
        env.update(extra)
        return env

    def run_tool(self, repo, config_path, *args, timeout=20):
        return subprocess.run(
            [sys.executable, str(TOOL), "--config", str(config_path), *args],
            cwd=str(repo), capture_output=True, text=True, timeout=timeout, env=self.clean_env(),
        )

    def marker_suite(self, name):
        return {"cmd": [sys.executable, "-c", MARK_SCRIPT, str(self.marks), name, str(self.gates)]}

    def marker_config(self, file_name, names):
        path = self.tmp / file_name
        path.write_text(json.dumps({
            "suites": {n: self.marker_suite(n) for n in names},
            "order": list(names),
            "rules": [{"glob": "src/**", "suites": list(names)}],
            "ignore": [],
        }), encoding="utf-8")
        return path

    def release(self, *names):
        for name in names:
            (self.gates / name).touch()

    def reset_marks(self):
        self.marks.unlink(missing_ok=True)
        for gate in self.gates.iterdir():
            gate.unlink()

    def committed_repo(self):
        repo = self.make_repo()
        write(repo, "src/f.txt", "0")
        self.commit_all(repo, "base")
        write(repo, "src/f.txt", "1")
        self.commit_all(repo, "touch")
        return repo

    def add_worktree(self, repo):
        path = self.tmp / f"wt-{len(list(self.tmp.iterdir()))}"
        git(repo, "worktree", "add", "-q", "--detach", str(path), "HEAD")
        return path

    def launch(self, repo, cfg, *args, env=None):
        index = len(self.launched)
        out_path = self.tmp / f"out-{index}.txt"
        err_path = self.tmp / f"err-{index}.txt"
        with open(out_path, "w") as out, open(err_path, "w") as err:
            proc = Launched(
                [sys.executable, str(TOOL), "--config", str(cfg), *args],
                cwd=str(repo), stdout=out, stderr=err, text=True,
                env=env if env is not None else self.clean_env(), start_new_session=True,
            )
        proc.out_path = out_path
        proc.err_path = err_path
        self.launched.append(proc)
        return proc

    def finish(self, proc, timeout=40):
        import signal
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            self.fail(f"the run did not end within {timeout} s: {proc.out_path.read_text()!r}")
        return proc.out_path.read_text(encoding="utf-8")

    def read_marks(self):
        result = []
        if self.marks.exists():
            for line in self.marks.read_text().splitlines():
                kind, name, stamp = line.split()
                result.append((kind, name, float(stamp)))
        return result

    def has_mark(self, kind, name):
        return any(k == kind and n == name for k, n, _ in self.read_marks())

    def wait_until(self, condition, failure, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail(f"{failure} within {timeout} s")

    def wait_for_start(self, name, timeout=10):
        self.wait_until(lambda: self.has_mark("start", name), f"suite {name} did not start", timeout)

    def wait_for_end(self, name, timeout=10):
        self.wait_until(lambda: self.has_mark("end", name), f"suite {name} did not end", timeout)

    def is_waiting(self, proc):
        return bool(self.queue_lines(proc.out_path.read_text(encoding="utf-8"), "queue: waiting"))

    def wait_for_waiting(self, proc, timeout=10):
        self.wait_until(lambda: self.is_waiting(proc), "no 'queue: waiting' line", timeout)

    def span(self, names):
        marks = self.read_marks()
        starts = [t for k, n, t in marks if k == "start" and n in names]
        ends = [t for k, n, t in marks if k == "end" and n in names]
        self.assertEqual(len(starts), len(names), marks)
        self.assertEqual(len(ends), len(names), marks)
        return min(starts), max(ends)

    def assert_serial(self, first_names, second_names):
        first_start, first_end = self.span(first_names)
        second_start, _ = self.span(second_names)
        self.assertGreaterEqual(second_start, first_end, "the second run started a suite before the first ended")
        self.assertLess(first_start, second_start)

    def queue_lines(self, text, prefix="queue:"):
        return [line for line in text.splitlines() if line.startswith(prefix)]

    def two_worktrees(self):
        repo = self.committed_repo()
        return repo, self.add_worktree(repo)

    def run_pair(self, repo_a, repo_b, env_a=None, env_b=None, args_b=("--all",), together=False):
        cfg_a = self.marker_config("cfg-a.json", ["a1", "a2"])
        cfg_b = self.marker_config("cfg-b.json", ["b1", "b2"])
        first = self.launch(repo_a, cfg_a, "--all", env=env_a)
        self.wait_for_start("a1")
        second = self.launch(repo_b, cfg_b, *args_b, env=env_b)
        if together:
            self.wait_for_start("b1")
        else:
            self.wait_for_waiting(second)
            self.assertFalse(self.has_mark("start", "b1"), "the waiting run started a suite")
        self.release("a1", "a2", "b1", "b2")
        out_a = self.finish(first)
        out_b = self.finish(second)
        self.assertEqual(first.returncode, 0, out_a + first.err_path.read_text())
        self.assertEqual(second.returncode, 0, out_b + second.err_path.read_text())
        return out_a, out_b


PASS_CMD = [sys.executable, "-c", "pass"]


def load_planner():
    loader = importlib.machinery.SourceFileLoader("test_affected_under_scope_test", str(TOOL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ScopeTestCase(ToolTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = self.tmp.resolve()
        self.logs = self.tmp / "logs"
        self.logs.mkdir()

    def tool_env(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("TEST_AFFECTED") and not k.startswith("GIT_")}
        env["TMPDIR"] = str(self.logs)
        return env

    def run_tool(self, repo, config_path, *args, timeout=20):
        return subprocess.run(
            [sys.executable, str(TOOL), "--config", str(config_path), *args],
            cwd=str(repo), capture_output=True, text=True, timeout=timeout, env=self.tool_env(),
        )

    def ran(self, stdout):
        return [m.group(1) for m in (re.match(r"^OK\s+(\S+)", line) for line in stdout.splitlines()) if m]

    def current_branch(self, repo):
        return git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


SNAPSHOT_PROBE = r'''
import json, os, subprocess, sys, time
spec = json.loads(sys.argv[1])

def snap():
    files = {}
    for rel in spec.get("read", []):
        if os.path.exists(rel):
            with open(rel, encoding="utf-8") as handle:
                files[rel] = {"text": handle.read(), "mode": os.stat(rel).st_mode & 0o777}
        else:
            files[rel] = None
    return files

def git(*args, cwd=None):
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd).stdout

rec = {
    "cwd": os.path.realpath(os.getcwd()),
    "head": git("rev-parse", "HEAD").strip(),
    "argv": sys.argv[2:],
    "env": {name: os.environ.get(name) for name in spec.get("env", [])},
    "worktrees": git("worktree", "list", "--porcelain"),
    "reads": [snap()],
}
if spec.get("main"):
    rec["main_status"] = git("status", "--porcelain", cwd=spec["main"])
if spec.get("ready"):
    with open(spec["ready"] + ".tmp", "w") as handle:
        handle.write(rec["cwd"])
    os.replace(spec["ready"] + ".tmp", spec["ready"])
    deadline = time.time() + 30
    while not os.path.exists(spec["go"]) and time.time() < deadline:
        time.sleep(0.05)
    rec["reads"].append(snap())
with open(spec["out"], "w") as handle:
    json.dump(rec, handle)
sys.exit(spec.get("exit", 0))
'''


SNAPSHOT_HANG = r'''
import json, os, subprocess, sys
child = subprocess.Popen(["sleep", "120"])
with open(sys.argv[1] + ".tmp", "w") as handle:
    json.dump({"pid": os.getpid(), "pgid": os.getpgrp(), "child": child.pid,
               "cwd": os.path.realpath(os.getcwd())}, handle)
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
child.wait()
'''


def process_alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


class SnapshotTestCase(ToolTestCase):
    """Rig of runs in a copy of the commit: a probe suite writes into sync what it saw inside the copy."""

    def setUp(self):
        super().setUp()
        self.tmp = self.tmp.resolve()
        self.sync = self.tmp / "sync"
        self.sync.mkdir()
        self.tmpdir = self.tmp / "tmpdir"
        self.tmpdir.mkdir()
        self.queue = self.tmp / "queue"
        self.launched = []
        self.addCleanup(self.kill_launched)

    def kill_launched(self):
        for path in self.sync.glob("hang*.json"):
            try:
                rec = json.loads(path.read_text())
            except ValueError:
                continue
            if rec["pgid"] != os.getpgrp():
                try:
                    os.killpg(rec["pgid"], signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.kill(rec["child"], signal.SIGKILL)
            except OSError:
                pass
        for proc in self.launched:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait()

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("TEST_AFFECTED") and not k.startswith("GIT_")}
        env["TMPDIR"] = str(self.tmpdir)
        env["TEST_AFFECTED_QUEUE"] = str(self.queue)
        env.update(SERIAL)
        env.update(extra)
        return env

    def tool_cmd(self, *args, config=None):
        cmd = [sys.executable, str(TOOL)]
        if config is not None:
            cmd += ["--config", str(config)]
        return cmd + list(args)

    def invoke(self, cwd, *args, config=None, env=None, timeout=60):
        return subprocess.run(
            self.tool_cmd(*args, config=config), cwd=str(cwd), capture_output=True, text=True,
            timeout=timeout, env=self.env(**(env or {})),
        )

    def launch(self, cwd, *args, config=None, env=None, ignored=()):
        out_path = self.tmp / f"launch-{len(self.launched)}.out"

        def inherit_ignored():
            for signum in ignored:
                signal.signal(signum, signal.SIG_IGN)
        with open(out_path, "w") as out:
            proc = Launched(
                self.tool_cmd(*args, config=config), cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT,
                text=True, env=self.env(**(env or {})), start_new_session=True, preexec_fn=inherit_ignored,
            )
        proc.out_path = out_path
        self.launched.append(proc)
        return proc

    def finish(self, proc, timeout=60):
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            self.fail(f"the run did not end within {timeout} s: {proc.out_path.read_text()!r}")
        return proc.out_path.read_text(encoding="utf-8")

    def wait_for(self, path, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and path.read_text():
                return path.read_text()
            time.sleep(0.02)
        self.fail(f"{path.name} did not appear within {timeout} s")

    def wait_dead(self, pids, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not any(process_alive(pid) for pid in pids):
                return True
            time.sleep(0.05)
        return False

    def probe(self, name, argv=(), **spec):
        spec["out"] = str(self.sync / f"{name}.json")
        return {"cmd": [sys.executable, "-c", SNAPSHOT_PROBE, json.dumps(spec), *argv]}

    def seen(self, name):
        path = self.sync / f"{name}.json"
        self.assertTrue(path.exists(), f"suite {name} was not run")
        return json.loads(path.read_text())

    def not_run(self, name):
        return not (self.sync / f"{name}.json").exists()

    def hang_suite(self, name="hang"):
        return {"cmd": [sys.executable, "-c", SNAPSHOT_HANG, str(self.sync / f"{name}.json")]}

    def config(self, suites, **extra):
        cfg = {
            "suites": suites,
            "order": list(suites),
            "rules": [{"glob": "src/**", "suites": list(suites)}],
            "ignore": [],
        }
        cfg.update(extra)
        return cfg

    def committed_repo(self, cfg, files=None):
        repo = self.make_repo()
        write(repo, "tools/test-affected.json", json.dumps(cfg))
        write(repo, "src/f", "base")
        for rel, text in (files or {}).items():
            write(repo, rel, text)
        base = self.commit_all(repo, "base")
        write(repo, "src/f", "head")
        head = self.commit_all(repo, "head")
        return repo, base, head

    def add_worktree(self, repo, rev):
        path = self.tmp / f"linked-{len(list(self.tmp.iterdir()))}"
        git(repo, "worktree", "add", "-q", "--detach", str(path), rev)
        return path

    def worktree_paths(self, repo):
        out = git(repo, "worktree", "list", "--porcelain").stdout
        return [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]

    def copies_left(self, repo, rel=".worktrees/.test-affected"):
        root = repo / rel
        if not root.exists():
            return []
        return sorted(p.name for p in root.iterdir() if p.is_dir())

    def common_dir(self, repo):
        return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())

    def logs_root(self, repo):
        return self.common_dir(repo) / "test-affected-logs"

    def logs_listing(self, repo):
        root = self.logs_root(repo)
        return sorted(p.name for p in root.iterdir()) if root.exists() else []

    def logs_path(self, text):
        for line in text.splitlines():
            found = re.search(r"; logs (.+)$", line)
            if found:
                return Path(found.group(1).strip())
        self.fail(f"no '; logs <path>' in the output: {text!r}")

    def last_line(self, text):
        return text.rstrip("\n").splitlines()[-1]

    def fail_line(self, stdout, name):
        for line in stdout.splitlines():
            if re.match(rf"^FAIL\s+{re.escape(name)}\b", line):
                return line
        self.fail(f"no FAIL {name} line in the output: {stdout!r}")


IGNORES_SIGTERM = (
    "import json, os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "open(sys.argv[1], 'w').write(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp(), 'child': os.getpid()}))\n"
    "time.sleep(300)\n"
)


SURVIVOR_SCRIPT = (
    "import os, sys, time\n"
    "def mark(kind):\n"
    "    with open(sys.argv[1], 'a') as f:\n"
    "        f.write(kind + ' ' + sys.argv[2] + ' ' + repr(time.time()) + '\\n')\n"
    "mark('start')\n"
    "with open(sys.argv[4], 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "time.sleep(float(sys.argv[3]))\n"
    "mark('end')\n"
)


class SeatQueueCase(QueueHarness):
    """Queue seats: a common queue file per test; a suite's weight is a measurement of its peak of weight GiB, capacity and
    parallel of the config are the TEST_AFFECTED_CAPACITY and TEST_AFFECTED_PARALLEL of the run; free — the suite does not hold."""

    def setUp(self):
        super().setUp()
        self.sidecars = {}

    def clean_env(self, **extra):
        env = super().clean_env()
        env["TEST_AFFECTED_QUEUE"] = str(self.tmp / "queue")
        env.update(extra)
        return env

    def seat_config(self, file_name, specs, capacity=None, parallel=None, **top):
        suites, peaks = {}, {}
        for name, spec in specs.items():
            suite = dict(spec.get("suite") or self.marker_suite(name))
            weight = suite.pop("weight", spec.get("weight"))
            if weight is not None:
                peaks[name] = weight * 1024
            if spec.get("needs_env") is not None:
                suite["needs_env"] = spec["needs_env"]
            if spec.get("free"):
                self.release(name)
            suites[name] = suite
        cfg = {
            "suites": suites,
            "order": list(specs),
            "rules": [{"glob": "src/**", "suites": list(specs)}],
            "ignore": [],
        }
        cfg.update(top)
        path = self.tmp / file_name
        path.write_text(json.dumps(cfg), encoding="utf-8")
        env = {}
        if capacity is not None:
            env["TEST_AFFECTED_CAPACITY"] = str(capacity)
        if parallel is not None:
            env["TEST_AFFECTED_PARALLEL"] = str(parallel)
        self.sidecars[str(path)] = (peaks, env)
        return path

    def applied(self, repo, cfg, env):
        peaks, extra = self.sidecars.get(str(cfg), ({}, {}))
        self.seed_peaks(repo, peaks)
        return dict(env if env is not None else self.clean_env(), **extra)

    def launch(self, repo, cfg, *args, env=None):
        return super().launch(repo, cfg, *args, env=self.applied(repo, cfg, env))

    def run_tool(self, repo, config_path, *args, timeout=20, env=None):
        return subprocess.run(
            [sys.executable, str(TOOL), "--config", str(config_path), *args],
            cwd=str(repo), capture_output=True, text=True, timeout=timeout,
            env=self.applied(repo, config_path, env),
        )

    def trees(self, count):
        repo = self.committed_repo()
        return [repo] + [self.add_worktree(repo) for _ in range(count - 1)]

    def times(self):
        result = {}
        for kind, name, stamp in self.read_marks():
            start, end = result.get(name, (None, None))
            result[name] = (stamp, end) if kind == "start" else (start, stamp)
        return result

    def done(self, proc):
        out = self.finish(proc)
        self.assertEqual(proc.returncode, 0, out + proc.err_path.read_text())
        return out

    def waiting_lines(self, out):
        return self.queue_lines(out, "queue: waiting")

    def kill_pid(self, pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    def settle(self, proc, name, together):
        if together:
            self.wait_for_start(name)
        else:
            self.wait_for_waiting(proc)
            self.assertFalse(self.has_mark("start", name), f"{name} started although its run waits for the queue")

    def two_runs(self, capacity, weight_a, weight_b, together, env=None):
        repo, other = self.trees(2)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {"weight": weight_a}}, capacity)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {"weight": weight_b}}, capacity)
        first = self.launch(repo, cfg_a, "--all", env=env)
        self.wait_for_start("a1")
        second = self.launch(other, cfg_b, "--all", env=env)
        self.settle(second, "b1", together)
        self.release("a1", "b1")
        out_a = self.done(first)
        out_b = self.done(second)
        return repo, out_a, out_b, self.times()

    def survivor_run(self, tree, cfg_name, name="a1"):
        pid_file = self.tmp / f"{name}.pid"
        survivor = {"cmd": [sys.executable, "-c", SURVIVOR_SCRIPT, str(self.marks), name, "20", str(pid_file)]}
        cfg = self.seat_config(cfg_name, {name: {"suite": survivor}})
        holder = self.launch(tree, cfg, "--all")
        self.wait_for_start(name)
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.05)
        pid = int(pid_file.read_text())
        self.addCleanup(self.kill_pid, pid)
        return holder, cfg, pid


VERDICT_SCRIPT = r"""
import os, sys, time
sync, name, tag = sys.argv[1:4]
modules = sys.argv[4:]
with open(os.path.join(sync, name + ".runs"), "a") as handle:
    handle.write(" ".join([tag] + modules) + "\n")
if os.path.exists(os.path.join(sync, name + ".hold")):
    deadline = time.time() + 40
    go = os.path.join(sync, name + ".go")
    while not os.path.exists(go):
        if time.time() > deadline:
            sys.exit(7)
        time.sleep(0.05)
exit_file = os.path.join(sync, name + ".exit")
code = 0
if os.path.exists(exit_file):
    with open(exit_file) as handle:
        code = int(handle.read())
if code:
    print("FAIL: test_%s (verdict.Case)" % name, flush=True)
sys.exit(code)
"""


VERDICT_VAR = "VERDICT_CONTRACT_VAR_7c2a"


class VerdictCase(SnapshotTestCase):
    """Rig of suite results: a counting suite writes a line into <name>.runs at every start of its command.

    The suite is driven by files in sync: <name>.exit (exit code), <name>.hold and <name>.go (holding).
    """

    def setUp(self):
        super().setUp()
        self.names = 0
        self.addCleanup(self.release_all)

    def release_all(self):
        for hold in self.sync.glob("*.hold"):
            (self.sync / (hold.stem + ".go")).write_text("1")

    def fresh_name(self):
        self.names += 1
        return f"s{self.names}"

    def counting(self, name, tag="v1", **extra):
        suite = {"cmd": [sys.executable, "-c", VERDICT_SCRIPT, str(self.sync), name, tag]}
        suite.update(extra)
        return suite

    def runs(self, name):
        path = self.sync / f"{name}.runs"
        return path.read_text().splitlines() if path.exists() else []

    def set_exit(self, name, code):
        (self.sync / f"{name}.exit").write_text(str(code))

    def hold(self, name):
        (self.sync / f"{name}.hold").write_text("1")

    def release(self, name):
        (self.sync / f"{name}.go").write_text("1")

    def one_suite_repo(self, name, **extra):
        return self.committed_repo(self.config({name: self.counting(name, **extra)}))

    def external_config(self, suites, file_name="ext.json", **extra):
        path = self.tmp / file_name
        path.write_text(json.dumps(self.config(suites, **extra)), encoding="utf-8")
        return path

    def merge_repo(self, name):
        repo = self.make_repo()
        write(repo, "tools/test-affected.json", json.dumps(self.config({name: self.counting(name)})))
        write(repo, "src/f", "base")
        base = self.commit_all(repo, "base")
        git(repo, "branch", "side")
        write(repo, "src/m.txt", "main")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        write(repo, "src/s.txt", "side")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        return repo, base, head

    def head_of(self, repo):
        return git(repo, "rev-parse", "HEAD").stdout.strip()

    def row(self, out, name):
        for line in out.splitlines():
            if re.match(rf"^(?:OK|FAIL|SKIP)\s+{re.escape(name)}\b", line):
                return line
        self.fail(f"no line of suite {name} in the output: {out!r}")

    def queue_lines(self, text, prefix="queue:"):
        return [line for line in text.splitlines() if line.startswith(prefix)]

    def paths_in(self, line):
        return [Path(token.rstrip("),")) for token in re.findall(r"/[^\s;]+", line)]

    def assert_ran(self, out, name, kind="OK"):
        line = self.row(out, name)
        self.assertTrue(re.match(rf"^{kind}\s+{re.escape(name)}\b", line), line)
        self.assertNotIn("taken from run", line)

    def assert_taken(self, out, name, source_out):
        line = self.row(out, name)
        original = self.row(source_out, name)
        prefix = original[: original.index(name) + len(name)]
        self.assertTrue(line.startswith(prefix), f"{line!r} does not start like {prefix!r}")
        source = self.logs_path(source_out).name
        self.assertIn(f"; taken from run {source}", line)
        self.assertTrue(any(path.is_file() for path in self.paths_in(line)), f"no existing log in {line!r}")
        return source

    def pointer(self, status_out):
        for line in status_out.splitlines():
            found = re.search(r"; taken from run ([^\s;,]+)", line)
            if found:
                return found.group(1), line
        self.fail(f"no 'taken from run' line in the status: {status_out!r}")

    def wait_line(self, proc, prefix, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = proc.out_path.read_text(encoding="utf-8")
            if any(line.startswith(prefix) for line in text.splitlines()):
                return text
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        self.fail(f"no line {prefix!r} in the output: {proc.out_path.read_text(encoding='utf-8')!r}")

    def wait_runs(self, name, count, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.runs(name)) >= count:
                return
            time.sleep(0.05)
        self.fail(f"suite {name}: {len(self.runs(name))} starts, expected {count}")

    def done(self, proc, code=0):
        out = self.finish(proc)
        self.assertEqual(proc.returncode, code, out)
        return out


PEAK_HOLD_SCRIPT = r"""
import os, sys
import time
mib, code, runs = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
hold = float(sys.argv[4]) if len(sys.argv) > 4 else 0
if runs:
    with open(runs, "a") as handle:
        handle.write("run\n")
size = mib * 2 ** 20
data = bytearray(size)
for offset in range(0, size, 4096):
    data[offset] = 1
deadline = time.monotonic() + hold
while time.monotonic() < deadline:
    pass
if code:
    print("FAIL: test_hold (peak.Case)", flush=True)
sys.exit(code)
"""


PEAK_ROW = r"^{kind}\s+{name}\s+\d+ tests\s+\d+(?:[.,]\d+)? s, peak (\d+) MiB(?:, cores \d+\.\d)?$"


PEAK_FAIL_ROW = r"^FAIL\s+{name}\s+exit (-?\d+)\s+\d+(?:[.,]\d+)? s, peak (\d+) MiB(?:, cores \d+\.\d)?; log (/\S+?); "


NO_PEAK_NOTE = "suite memory is measured by their processes, without a cgroup of their own: "


_SYSTEMD_SCOPE = []


def bus_env(env):
    runtime = f"/run/user/{os.getuid()}"
    if not env.get("XDG_RUNTIME_DIR") and not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.isdir(runtime):
        env["XDG_RUNTIME_DIR"] = runtime
    return env


def systemd_scope_available():
    if not _SYSTEMD_SCOPE:
        if not shutil.which("systemd-run"):
            _SYSTEMD_SCOPE.append(False)
        else:
            probe = subprocess.run(
                ["systemd-run", "--user", "--scope", "--", "true"], capture_output=True, timeout=30,
                env=bus_env({k: v for k, v in os.environ.items()}),
            )
            _SYSTEMD_SCOPE.append(probe.returncode == 0)
    return _SYSTEMD_SCOPE[0]


class PeakCase(VerdictCase):
    """Memory peak rig: a suite holds a given number of MiB in memory, a fake systemd-run is a script at the front of PATH."""

    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()

    def need_systemd(self):
        if not systemd_scope_available():
            self.skipTest("systemd-run --user --scope -- true does not pass on this machine")

    def holding(self, mib, code=0, runs=None, hold: float = 0, **extra):
        suite = {"cmd": [sys.executable, "-c", PEAK_HOLD_SCRIPT, str(mib), str(code), str(runs or ""), str(hold)]}
        suite.update(extra)
        return suite

    def serial(self, **extra):
        return dict(extra, TEST_AFFECTED_CAPACITY="1")

    def peak_row(self, out, name, kind="OK"):
        line = self.row(out, name)
        found = re.match(PEAK_ROW.format(kind=kind, name=re.escape(name)), line)
        assert found, f"the line is not of the form '{kind} name N tests T s, peak N MiB': {line!r}"
        return int(found.group(1))

    def peak_fail_row(self, out, name):
        line = self.row(out, name)
        found = re.match(PEAK_FAIL_ROW.format(name=re.escape(name)), line)
        assert found, f"the line is not of the form 'FAIL name exit K T s, peak N MiB; log P; …': {line!r}"
        return int(found.group(1)), int(found.group(2)), line

    def peak_in(self, line):
        found = re.search(r", peak (\d+) MiB", line)
        return int(found.group(1)) if found else None

    def fake_systemd_run(self, *stderr_lines, code=1):
        calls = self.sync / "fake-systemd-run.calls"
        script = self.bin / "systemd-run"
        body = "\n".join(f"echo '{line}' >&2" for line in stderr_lines)
        script.write_text(f"#!/bin/sh\necho \"$@\" >> '{calls}'\n{body}\nexit {code}\n")
        script.chmod(0o755)
        return calls

    def path_with_fake(self):
        return f"{self.bin}{os.pathsep}{os.environ['PATH']}"

    def path_without_systemd_run(self):
        bare = self.tmp / "bare-bin"
        bare.mkdir(exist_ok=True)
        wanted = ("git", "sh", "bash", "env", "python3", "python", "unshare", "cp", "mv", "rm", "mkdir", "ln",
                  "cat", "sleep", "true", "false", "nice", "ionice", "setsid", "flock", "timeout", "chmod",
                  "find", "rsync", "tar", "date", "uname", "id", "readlink", "realpath", "dirname", "basename",
                  "ls", "touch", "sed", "grep", "awk", "sort", "head", "tail", "wc", "tr", "kill", "free", "nproc")
        for program in wanted:
            found = shutil.which(program)
            if found and not (bare / program).exists():
                (bare / program).symlink_to(found)
        self.assertFalse((bare / "systemd-run").exists())
        return str(bare)

    def notes(self, out):
        return [line for line in out.splitlines() if line.startswith(NO_PEAK_NOTE)]


class AncestorVerdictCase(VerdictCase):
    """Rig of the ancestor's result: a chain of commits where changes in other/ do not select the suite and in src/ do."""

    def lineage(self, name, tag="v1", **suite_extra):
        cfg = self.config({name: self.counting(name, tag, **suite_extra)})
        return self.lineage_with(cfg)

    def lineage_with(self, cfg, files=None):
        repo = self.make_repo()
        write(repo, "tools/test-affected.json", json.dumps(cfg))
        write(repo, "src/f", "base")
        write(repo, "other/f", "base")
        for rel, text in (files or {}).items():
            write(repo, rel, text)
        base = self.commit_all(repo, "base")
        return repo, base

    def commit_change(self, repo, rel, text, message="change"):
        write(repo, rel, text)
        return self.commit_all(repo, message)

    def modes(self, base, head):
        return {
            "all": ("--all",),
            "range": ("--range", f"{base}..{head}"),
            "range3": ("--range", f"{base}...{head}"),
        }

    def plan_names(self, repo, first, second, config=None):
        result = self.invoke(repo, "--dry-run", "--range", f"{first}..{second}", config=config)
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    def assert_diff_selects(self, repo, first, second, name, config=None):
        self.assertRegex(self.plan_names(repo, first, second, config), rf"\b{re.escape(name)}\b",
                         "test precondition broken: the ancestor's diff must select the suite")

    def assert_diff_does_not_select(self, repo, first, second, name, config=None):
        self.assertNotRegex(self.plan_names(repo, first, second, config), rf"\b{re.escape(name)}\b",
                            "test precondition broken: the ancestor's diff must not select the suite")

    def assert_taken_from_ancestor(self, out, name, source_out, ancestor):
        self.assert_taken(out, name, source_out)
        self.assertIn(f"at ancestor {ancestor[:12]}", self.row(out, name))


COVERAGE_SYNC = "COVERAGE_CONTRACT_SYNC_9d41"


COVERAGE_SOURCES = {
    "src/mod.py": ("CONST = 1\n\n\ndef used_by_a():\n    return 1\n\n\ndef used_by_b():\n    return 2\n\n\n"
                   "def used_by_child():\n    return 3\n\n\ndef nobody():\n    return 4\n"),
    "src/child.py": ("import os, sys\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\nimport mod\n\n\n"
                     "def main():\n    print(mod.used_by_child())\n\n\nmain()\n"),
}


COVERAGE_TEST = '''import os, subprocess, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import mod


def mark(name):
    sync = os.environ["{sync}"]
    with open(os.path.join(sync, "ran.log"), "a") as out:
        out.write(name + "\\n")
    return not os.path.exists(os.path.join(sync, name + ".red"))


class Case(unittest.TestCase):
    def test_it(self):
        self.assertTrue(mark("{name}"))
        {body}
'''


COVERAGE_BODIES = {
    "a": "self.assertEqual(mod.used_by_a(), 1)",
    "b": "self.assertEqual(mod.used_by_b(), 2)",
    "c": ('out = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", '
          '"child.py")], env={"PATH": os.environ["PATH"]}, capture_output=True, text=True)\n'
          '        self.assertEqual(out.stdout.strip(), "3", out.stderr)'),
}


class CoverageCase(AncestorVerdictCase):
    """A python suite with a coverage map in a temporary repository: the test files write their name into ran.log."""

    def coverage_config(self, **suite_extra):
        suite = {"cmd": [sys.executable, "tools/unittest-files", "tests"],
                 "partial": {"files": ["tests/test_*.py"], "cmd": [sys.executable, "tools/unittest-files", "tests", "{files}"],
                             "relative_to": "tests"},
                 "comment_only": {}, "coverage": {"collector": "python"}}
        for key, value in suite_extra.items():
            if key == "coverage":
                suite["coverage"] = dict(suite["coverage"], **value)
            else:
                suite[key] = value
        return self.config({"py": suite}, rules=[{"glob": "src/**", "suites": ["py"]}, {"glob": "tests/**", "suites": ["py"]}],
                           coverage={"collectors": {"python": {"languages": ["python"],
                                                               "prepend": {"PYTHONPATH": "tools/coverage/python"}}}})

    def coverage_repo(self, tests=("a", "b", "c"), bodies=None, **suite_extra):
        files = dict(COVERAGE_SOURCES)
        for name in tests:
            body = (bodies or {}).get(name, COVERAGE_BODIES.get(name, "pass"))
            files["tests/test_%s.py" % name] = COVERAGE_TEST.format(sync=COVERAGE_SYNC, name=name, body=body)
        for path in sorted((REPO_ROOT / "tools" / "coverage" / "python").glob("*.py")):
            files["tools/coverage/python/" + path.name] = path.read_text(encoding="utf-8")
        files["tools/unittest-files"] = (REPO_ROOT / "tools" / "unittest-files").read_text(encoding="utf-8")
        repo, base = self.lineage_with(self.coverage_config(**suite_extra), files)
        return repo, base

    def go(self, repo, *args, code=0):
        (self.sync / "ran.log").unlink(missing_ok=True)
        out = self.invoke(repo, *args, env={COVERAGE_SYNC: str(self.sync)}, timeout=120)
        self.assertEqual(out.returncode, code, out.stdout + out.stderr)
        return out.stdout

    def ran(self):
        path = self.sync / "ran.log"
        return sorted(path.read_text().split()) if path.exists() else []

    def edit(self, repo, rel, old, new):
        text = (repo / rel).read_text(encoding="utf-8")
        self.assertIn(old, text)
        return self.commit_change(repo, rel, text.replace(old, new, 1))

    def started(self, **suite_extra):
        repo, base = self.coverage_repo(**suite_extra)
        self.go(repo, "--all")
        self.assertEqual(self.ran(), ["a", "b", "c"])
        return repo, base


SPLIT_SCRIPT = r"""
import json, os, sys, time
sync, name = sys.argv[1:3]
items = sys.argv[3:]
def control(suffix, default):
    path = os.path.join(sync, name + suffix)
    return json.load(open(path)) if os.path.exists(path) else default
started = time.time()
with open(os.path.join(sync, name + ".runs"), "a") as handle:
    handle.write(json.dumps({"items": items, "start": started}) + "\n")
barrier = control(".barrier", 0)
deadline = time.time() + 20
while barrier and len(open(os.path.join(sync, name + ".runs")).read().splitlines()) < barrier:
    if time.time() > deadline:
        print("barrier: parts did not run at once")
        sys.exit(3)
    time.sleep(0.02)
times, red = control(".times", {}), control(".red", [])
for item in items:
    print(control(".line", "file {item}: {seconds} s").format(item=item, seconds=times.get(item, 0.5)))
for item in items:
    if item in red:
        print("FAIL: test_red (%s)" % item)
print("Ran %d tests in 0.1s" % len(items))
with open(os.path.join(sync, name + ".ends"), "a") as handle:
    handle.write(json.dumps({"items": items, "end": time.time()}) + "\n")
sys.exit(1 if any(item in red for item in items) else 0)
"""


PY_TIMES = r"^file (?P<item>\S+): (?P<seconds>[\d.]+) s$"


class SplitCase(AncestorVerdictCase):
    """A split suite in a temporary repository: the command writes its items and start time into <name>.runs, into
    <name>.ends the end time; <name>.times — seconds of items in the output, <name>.red — red items, <name>.barrier — how
    many starts to wait for before ending (parts run at once)."""

    WIDE = {"TEST_AFFECTED_PARALLEL": "3", "TEST_AFFECTED_CAPACITY": "8"}

    def split_suite(self, name, part_seconds: object = 1, first=None, **extra):
        suite = {"cmd": [sys.executable, "-c", SPLIT_SCRIPT, str(self.sync), name],
                 "partial": {"files": ["src/t/*.spec"], "except": ["src/t/shared.spec"], "relative_to": "src"},
                 "split": {"part_seconds": part_seconds, "times": PY_TIMES}}
        if first:
            suite["split"]["first"] = first
        suite.update(extra)
        return suite

    def split_repo(self, suites, files=("a", "b", "c", "d", "shared")):
        return self.lineage_with(self.config(suites), {f"src/t/{f}.spec": f for f in files})

    def control(self, name, suffix, value):
        (self.sync / f"{name}{suffix}").write_text(json.dumps(value))

    def part_runs(self, name):
        path = self.sync / f"{name}.runs"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def ends(self, name):
        path = self.sync / f"{name}.ends"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def go(self, repo, *args, code=0, env=None):
        out = self.invoke(repo, *args, env=dict(self.WIDE, **(env or {})), timeout=90)
        self.assertEqual(out.returncode, code, out.stdout + out.stderr)
        return out.stdout
