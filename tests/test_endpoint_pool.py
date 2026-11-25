#!/usr/bin/env python3
"""A pool on a local model (`kind = "endpoint"`): open while `GET <check_url>/models` answers 200."""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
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

    def __init__(self, status=200, delay=0.0):
        outer = self
        self.status, self.delay, self.seen = status, delay, []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append((self.path, self.headers.get("Authorization")))
                time.sleep(outer.delay)
                try:
                    self.send_response(outer.status)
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
            self.assertEqual(sorted(cli.busy_profiles(list(runs.glob("*.json")))), ["a", "a", "b"])


if __name__ == "__main__":
    unittest.main()
