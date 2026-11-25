#!/usr/bin/env python3
"""A pool on a local model (`kind = "endpoint"`): open while `GET <check_url>/models` answers 200."""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import CONFIG_REPO  # noqa: E402,F401
from agent_harness import cli  # noqa: E402
from agent_harness.accounts import assign, endpoint, usage  # noqa: E402
from agent_harness.accounts.governor import Limits  # noqa: E402
from agent_harness.accounts.usage import Window  # noqa: E402
from agent_harness.settings import config  # noqa: E402
from agent_harness.settings.config import Pool  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
LIMITS = Limits(five_hour_max=85, weekly_max=95, weekly_buffer=10)


class Endpoint:
    """A real HTTP server standing in for an OpenAI-compatible endpoint; `status` and `delay` are its behaviour."""

    def __init__(self, status=200, delay=0.0, location=None):
        outer = self
        self.status, self.delay, self.location, self.seen = status, delay, location, []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append((self.path, self.headers.get("Authorization")))
                time.sleep(outer.delay)
                try:
                    self.send_response(outer.status)
                    if outer.location:
                        self.send_header("Location", outer.location)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def local(url, **kwargs):
    return Pool("local", "local", "hermes", profile="local-profile", kind="endpoint", check_url=url, **kwargs)


class Check(unittest.TestCase):
    def serve(self, **kwargs):
        server = Endpoint(**kwargs)
        self.addCleanup(server.close)
        return server

    def test_up_when_models_answers_200(self):
        server = self.serve()
        reading = endpoint.check(local(server.url))
        self.assertTrue(reading.up)
        self.assertEqual(server.seen[0][0], "/v1/models")

    def test_the_key_file_is_sent_as_a_bearer_token(self):
        server = self.serve()
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            key.write_text("sekret\n")
            endpoint.check(local(server.url, check_key_file=str(key)))
        self.assertEqual(server.seen[0][1], "Bearer sekret")

    def test_down_when_nothing_listens(self):
        server = Endpoint()
        url = server.url
        server.close()
        reading = endpoint.check(local(url))
        self.assertFalse(reading.up)
        self.assertIn("endpoint not answering", reading.reason)

    def test_down_when_the_answer_is_not_200(self):
        server = self.serve(status=503)
        reading = endpoint.check(local(server.url))
        self.assertFalse(reading.up)
        self.assertIn("endpoint not answering", reading.reason)
        self.assertIn("503", reading.reason)

    def test_a_redirect_is_not_an_answer_of_the_endpoint(self):
        target = self.serve()
        server = self.serve(status=302, location=target.url + "/models")
        reading = endpoint.check(local(server.url))
        self.assertFalse(reading.up)
        self.assertIn("endpoint not answering (HTTP 302)", reading.reason)
        self.assertEqual(target.seen, [])

    def test_down_when_it_does_not_answer_within_the_timeout(self):
        server = self.serve(delay=2.0)
        started = time.monotonic()
        reading = endpoint.check(local(server.url, check_timeout=0.3))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(reading.up)
        self.assertIn("endpoint not answering", reading.reason)

    def test_a_missing_key_file_closes_the_pool_with_a_reason(self):
        reading = endpoint.check(local("http://127.0.0.1:9/v1", check_key_file="/nonexistent/key"))
        self.assertFalse(reading.up)
        self.assertIn("key", reading.reason)

    def test_read_pool_dispatches_on_the_kind(self):
        server = self.serve()
        self.assertTrue(usage.read_pool(local(server.url), NOW).up)


class Settings(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "machine.toml"
            path.write_text(text)
            return config.load(shared=None, path=path)

    def test_an_endpoint_pool_needs_no_client_and_defaults_to_one_task_at_a_time(self):
        machine = self.load('''
[pools.local-qwen]
profile = "local-qwen"
kind = "endpoint"
check_url = "http://127.0.0.1:18434/v1"
check_key_file = "~/key"
''')
        pool = machine.pools["local-qwen"]
        self.assertEqual((pool.kind, pool.check_url, pool.concurrency, pool.check_timeout, pool.roles),
                         ("endpoint", "http://127.0.0.1:18434/v1", 1, 5.0, None))

    def test_timeout_concurrency_and_roles_are_settings(self):
        pool = self.load('''
[pools.l]
profile = "l"
kind = "endpoint"
check_url = "http://x/v1"
check_timeout = 2
concurrency = 3
roles = ["reviewer", "worker"]
''').pools["l"]
        self.assertEqual((pool.check_timeout, pool.concurrency, pool.roles), (2.0, 3, ("reviewer", "worker")))

    def test_an_endpoint_pool_without_check_url_is_refused(self):
        with self.assertRaisesRegex(config.ConfigError, "check_url"):
            self.load('[pools.l]\nprofile = "l"\nkind = "endpoint"\n')

    def test_an_unknown_kind_or_role_is_refused(self):
        with self.assertRaisesRegex(config.ConfigError, "kind"):
            self.load('[pools.l]\nclient = "claude"\nkind = "weird"\n')
        with self.assertRaisesRegex(config.ConfigError, "role"):
            self.load('[pools.l]\nclient = "claude"\nroles = ["boss"]\n')

    def test_a_subscription_pool_still_needs_a_known_client(self):
        with self.assertRaisesRegex(config.ConfigError, "client"):
            self.load('[pools.l]\nclient = "nope"\n')

    def test_a_subscription_pool_has_no_concurrency_cap(self):
        pool = self.load('[pools.c]\nclient = "claude"\n').pools["c"]
        self.assertEqual((pool.kind, pool.concurrency, pool.roles), ("subscription", None, None))


def idle():
    return (Window(0, None), Window(5, None))


class Choice(unittest.TestCase):
    def pools(self, **kwargs):
        return {"claude": Pool("claude", "claude", "claude", profile="c-profile"),
                "local": local("http://x/v1", **kwargs)}

    def pick(self, pools, local_up=True, **kwargs):
        usage_of = {"claude": idle(), "local": endpoint.Reading(local_up, "ok" if local_up else "endpoint not answering")}
        return assign.pick_pair(pools, usage_of, NOW, LIMITS, **kwargs)

    def test_an_up_endpoint_takes_part_like_any_pool(self):
        pools = self.pools()
        self.assertEqual(self.pick(pools, worker="c-profile"), ("c-profile", "local-profile"))
        self.assertEqual(self.pick(pools, reviewer="c-profile"), ("local-profile", "c-profile"))

    def test_a_down_endpoint_is_never_chosen_and_the_reason_is_reported(self):
        pools = self.pools()
        self.assertEqual(self.pick(pools, local_up=False), ("c-profile", "c-profile"))
        with self.assertRaisesRegex(assign.AssignError, "local: endpoint not answering"):
            self.pick(pools, local_up=False, other_account="require")

    def test_a_pool_at_its_concurrency_gets_no_second_task(self):
        pools = self.pools()
        self.assertEqual(self.pick(pools, worker="c-profile", busy=["local-profile"]),
                         ("c-profile", "c-profile"))
        self.assertEqual(self.pick(pools, reviewer="c-profile", busy=["local-profile"]),
                         ("c-profile", "c-profile"))

    def test_concurrency_two_allows_a_second_task_but_not_a_third(self):
        pools = self.pools(concurrency=2)
        self.assertEqual(self.pick(pools, worker="c-profile", busy=["local-profile"]), ("c-profile", "local-profile"))
        self.assertEqual(self.pick(pools, worker="c-profile", busy=["local-profile"] * 2), ("c-profile", "c-profile"))

    def test_roles_restrict_where_a_pool_may_work(self):
        pools = self.pools(roles=("reviewer",))
        self.assertEqual(self.pick(pools, reviewer="c-profile"), ("c-profile", "c-profile"))   # not a writer
        self.assertEqual(self.pick(pools, worker="c-profile"), ("c-profile", "local-profile"))
        pools = self.pools(roles=("worker",))
        self.assertEqual(self.pick(pools, worker="c-profile"), ("c-profile", "c-profile"))     # not a reviewer
        self.assertEqual(self.pick(pools, reviewer="c-profile"), ("local-profile", "c-profile"))

    def test_the_qa_respects_roles_and_concurrency(self):
        usage_of = {"claude": idle(), "local": endpoint.Reading(True, "ok")}
        pools = self.pools()
        self.assertEqual(assign.pick_qa(pools, usage_of, NOW, LIMITS, taken=["c-profile"]), "local-profile")
        self.assertEqual(assign.pick_qa(pools, usage_of, NOW, LIMITS, taken=["c-profile"], busy=["local-profile"]),
                         "c-profile")
        self.assertEqual(assign.pick_qa(self.pools(roles=("worker",)), usage_of, NOW, LIMITS, taken=["c-profile"]),
                         "c-profile")


class RoleFallback(unittest.TestCase):
    """`roles` holds for the fallback to the writer's own pool and for a named profile too."""

    def pick(self, roles, **kwargs):
        pools = {"local": local("http://x/v1", roles=roles)}
        return assign.pick_pair(pools, {"local": endpoint.Reading(True, "ok")}, NOW, LIMITS, **kwargs)

    def test_a_worker_only_endpoint_is_not_its_own_reviewer(self):
        with self.assertRaisesRegex(assign.AssignError, "no open pool for the reviewer"):
            self.pick(("worker",))

    def test_a_reviewer_only_endpoint_is_not_the_writer(self):
        with self.assertRaisesRegex(assign.AssignError, "no open pool for the worker"):
            self.pick(("reviewer",))
        with self.assertRaisesRegex(assign.AssignError, "no open pool for the worker"):
            self.pick(("reviewer",), reviewer="local-profile")

    def test_a_named_profile_must_be_allowed_the_role(self):
        with self.assertRaisesRegex(assign.AssignError, "may not work as the reviewer"):
            self.pick(("worker",), worker="local-profile", reviewer="local-profile")
        with self.assertRaisesRegex(assign.AssignError, "may not work as the worker"):
            self.pick(("reviewer",), worker="local-profile")

    def test_a_pool_allowed_both_roles_still_does_both(self):
        self.assertEqual(self.pick(("worker", "reviewer")), ("local-profile", "local-profile"))


class Occupancy(unittest.TestCase):
    """What holds an endpoint: the writer and the reviewer of an active run and a QA task that has not ended, not a
    task blocked or waiting for triage."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-occupancy-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.status = {}

    def write(self, name, **run):
        path = self.dir / f"{name}.json"
        path.write_text(json.dumps(run))
        return path

    def board(self, ids):
        return [{"task": {"id": i, "status": self.status.get(i, "running")}} for i in ids]

    def held(self, *paths):
        return sorted(cli.busy_profiles(list(paths), board=self.board))

    def test_a_blocked_run_releases_its_pool_and_a_resumed_one_holds_it_again(self):
        path = self.write("a", phase="RUNNING", worker="local-profile", reviewer="c", tasks=["t1"])
        self.assertEqual(self.held(path), ["c", "local-profile"])
        self.status["t1"] = "blocked"
        self.assertEqual(self.held(path), [])
        self.status["t1"] = "triage"
        self.assertEqual(self.held(path), [])
        self.status["t1"] = "running"
        self.assertEqual(self.held(path), ["c", "local-profile"])

    def test_a_finished_board_task_holds_nothing_though_the_run_is_still_running(self):
        path = self.write("a", phase="RUNNING", worker="local-profile", reviewer="c", tasks=["t1"])
        for ended in ("done", "archived"):
            self.status["t1"] = ended
            self.assertEqual(self.held(path), [], ended)
        for live in ("running", "ready", "todo", "review"):
            self.status["t1"] = live
            self.assertEqual(self.held(path), ["c", "local-profile"], live)

    def test_qa_may_use_the_endpoint_after_its_run_task_is_done(self):
        from agent_harness.core import kanban_run, local_delivery
        repo = self.dir / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        state = kanban_run.runs_dir(cli.state_dir_of(repo))
        state.mkdir(parents=True)
        (state / "r.json").write_text(json.dumps({"phase": "RUNNING", "worker": "local-profile",
                                                  "reviewer": "local-profile", "tasks": ["t1"]}))
        machine = config.Machine({"local": local("http://x/v1")}, {}, LIMITS, {"p": types.SimpleNamespace(repo=repo)})
        read = lambda pool, now: endpoint.Reading(True, "ok")
        self.status["t1"] = "done"
        with mock.patch.object(kanban_run, "board_tasks", self.board):
            self.assertEqual(local_delivery.choose_qa({"local-profile"}, machine, read, NOW), "local-profile")

    def test_concurrency_above_one_counts_only_unfinished_tasks(self):
        pools = {"local": local("http://x/v1", concurrency=2)}
        usage_of = {"local": endpoint.Reading(True, "ok")}
        a = self.write("a", phase="RUNNING", worker="local-profile", reviewer="local-profile", tasks=["t1"])
        b = self.write("b", phase="RUNNING", worker="local-profile", reviewer="local-profile", tasks=["t2"])
        self.status["t1"] = "done"
        busy = cli.busy_profiles([a, b], board=self.board)
        self.assertEqual(assign.pick_qa(pools, usage_of, NOW, LIMITS, taken=[], busy=busy), "local-profile")
        self.status["t1"] = "running"
        busy = cli.busy_profiles([a, b], board=self.board)
        with self.assertRaisesRegex(assign.AssignError, "concurrency of 2"):
            assign.pick_qa(pools, usage_of, NOW, LIMITS, taken=[], busy=busy)

    def test_a_qa_task_holds_the_profile_it_runs_on_until_it_ends(self):
        path = self.write("a", phase="RUNNING", worker="c", reviewer="c", tasks=["t1"],
                        qa={"sha": "h", "stage": "before", "task": "q1", "profile": "local-profile"})
        self.assertEqual(self.held(path), ["c", "local-profile"])
        self.status["q1"] = "blocked"
        self.assertEqual(self.held(path), ["c"])
        self.status["q1"] = "done"
        self.assertEqual(self.held(path), ["c"])

    def test_a_qa_with_a_verdict_holds_nothing_and_a_finished_run_holds_nothing(self):
        done = self.write("a", phase="PR_OPEN", worker="c", reviewer="c", tasks=["t1"],
                        qa={"task": "q1", "profile": "local-profile", "verdict": {"outcome": "pass"}})
        self.assertEqual(self.held(done), [])

    def test_a_qa_of_a_run_in_any_phase_counts(self):
        path = self.write("a", phase="WAITING_DECISION", worker="c", reviewer="c", tasks=["t1"],
                        qa={"sha": "h", "stage": "before", "task": "q1", "profile": "local-profile"})
        self.assertEqual(self.held(path), ["local-profile"])

    def test_the_cap_holds_in_both_directions(self):
        pools = {"claude": Pool("claude", "claude", "claude", profile="c-profile"), "local": local("http://x/v1")}
        usage_of = {"claude": idle(), "local": endpoint.Reading(True, "ok")}
        qa_running = self.write("a", phase="WAITING_DECISION", worker="c-profile", reviewer="c-profile", tasks=["t1"],
                              qa={"task": "q1", "profile": "local-profile"})
        busy = cli.busy_profiles([qa_running], board=self.board)
        self.assertEqual(assign.pick_pair(pools, usage_of, NOW, LIMITS, worker="c-profile", busy=busy),
                         ("c-profile", "c-profile"))
        worker_running = self.write("b", phase="RUNNING", worker="local-profile", reviewer="c-profile", tasks=["t2"])
        busy = cli.busy_profiles([worker_running], board=self.board)
        self.assertEqual(assign.pick_qa(pools, usage_of, NOW, LIMITS, taken=["c-profile"], busy=busy), "c-profile")

    def test_choose_qa_counts_the_runs_of_the_machine(self):
        from agent_harness.core import kanban_run, local_delivery
        repo = self.dir / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        state = kanban_run.runs_dir(cli.state_dir_of(repo))
        state.mkdir(parents=True)
        (state / "r.json").write_text(json.dumps({"phase": "RUNNING", "worker": "local-profile", "reviewer": "c-profile",
                                                  "tasks": ["t1"]}))
        machine = config.Machine({"claude": Pool("claude", "claude", "claude", profile="c-profile"),
                                  "local": local("http://x/v1")}, {}, LIMITS, {"p": types.SimpleNamespace(repo=repo)})
        read = lambda pool, now: endpoint.Reading(True, "ok") if pool.kind == "endpoint" else idle()
        with mock.patch.object(kanban_run, "board_tasks", self.board):
            self.assertEqual(local_delivery.choose_qa({"c-profile"}, machine, read, NOW), "c-profile")
        (state / "r.json").unlink()
        with mock.patch.object(kanban_run, "board_tasks", self.board):
            self.assertEqual(local_delivery.choose_qa({"c-profile"}, machine, read, NOW), "local-profile")


class Status(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-endpoint-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def machine(self, url):
        return config.Machine({"local": local(url)}, {}, LIMITS)

    def test_pool_status_shows_up_and_down_without_windows(self):
        server = Endpoint()
        row, = cli.pool_status(self.machine(server.url), NOW)
        self.assertEqual((row["state"], row["open"], row["five_hour"], row["week"]), ("up", True, None, None))
        server.close()
        row, = cli.pool_status(self.machine(server.url), NOW)
        self.assertEqual((row["state"], row["open"]), ("down", False))
        self.assertIn("endpoint not answering", row["reason"])

    def test_the_status_command_prints_up_and_down(self):
        server = Endpoint()
        self.addCleanup(server.close)
        path = self.dir / "machine.toml"
        path.write_text(f'[pools.local-qwen]\nprofile = "local-qwen"\nkind = "endpoint"\ncheck_url = "{server.url}"\n'
                        f'[limits]\nfive_hour_max = 85\nweekly_max = 95\nweekly_buffer = 10\n')
        run = lambda *a: subprocess.run([sys.executable, "-m", "agent_harness", "--config", str(path), "status", *a],
                                        capture_output=True, text=True, timeout=60, cwd=ROOT)
        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        line = next(l for l in result.stdout.splitlines() if l.startswith("local-qwen"))
        self.assertIn("up", line)
        self.assertNotIn("%", line)
        self.assertEqual(json.loads(run("--json").stdout)[0]["state"], "up")


class Busy(unittest.TestCase):
    def test_active_runs_hold_their_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            (runs / "1.json").write_text(json.dumps({"phase": "RUNNING", "worker": "a", "reviewer": "b"}))
            (runs / "2.json").write_text(json.dumps({"phase": "DONE", "worker": "c", "reviewer": "d"}))
            (runs / "3.json").write_text(json.dumps({"phase": "PREPARE", "worker": "a", "reviewer": "a"}))
            self.assertEqual(sorted(cli.busy_profiles(list(runs.glob("*.json")), board=lambda ids: [])), ["a", "a", "b"])


if __name__ == "__main__":
    unittest.main()
