"""`harness retro collect|status` on the ports: rows reach the store only through `events.record`, what is already
collected is read from the `retro_store`, `harness watch` starts an incremental collect on a new ETag.

The GitHub side is a fake `gh` executable on PATH that answers the calls collect makes with the JSON shapes `gh`
gives (`pr list --json number,author`, `api <path> --paginate --jq .[]` as one object per line, `api search/issues
--jq {n: .total_count}`); its state is a JSON file and every argv it saw is appended to a log.
"""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.adapters.github import watch  # noqa: E402
from singlepane.retro import collect, dir_store, events, registry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FAKE_GH = '''#!%(python)s
import json, os, sys
state = json.load(open(os.environ["FAKE_GH_STATE"]))
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps(state["prs"]))
elif args[:2] == ["repo", "view"]:
    print(state.get("slug", "o/n"))
elif args[0] == "api" and "search/issues" in args:
    print(json.dumps({"n": state["total"]}))
elif args[0] == "api":
    path = args[1]
    number = path.split("/")[4]
    key = "comments" if path.endswith("/comments") else "reviews"
    for item in state[key].get(number, []):
        print(json.dumps(item))
else:
    sys.exit("fake gh: unexpected " + repr(args))
'''


def comment(url, body="fix this", login="reviewer", created="2026-11-20T10:00:00Z", reply=None, kind="User"):
    return {"user": {"login": login, "type": kind}, "path": "a.py", "original_commit_id": "abc", "html_url": url,
            "in_reply_to_id": reply, "created_at": created, "body": body}


def review(url, body, login="reviewer", at="2026-11-20T11:00:00Z"):
    return {"user": {"login": login, "type": "User"}, "commit_id": "abc", "html_url": url, "submitted_at": at,
            "body": body}


class Fixture(unittest.TestCase):
    """A temporary home, a fake gh, a directory store with the sources entry, an isolated outbox."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAKE_GH % {"python": sys.executable})
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.state = self.tmp / "gh-state.json"
        self.log = self.tmp / "gh.log"
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_STATE": str(self.state),
               "FAKE_GH_LOG": str(self.log)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        outbox = mock.patch.object(events, "DEFAULT_OUTBOX", self.tmp / "outbox.jsonl")
        outbox.start()
        self.addCleanup(outbox.stop)
        self.set_github(prs=[], comments={}, reviews={}, total=0)
        self.store = dir_store.DirStore(self.tmp / "data")
        self.store.ledger_put("sources", [{"repo": "o/n", "project": "proj", "stack": "python"}])
        registry.bind_store("retro", self.store)
        self.addCleanup(registry._store_registry.clear)

    def set_github(self, prs, comments, reviews, total=0):
        self.state.write_text(json.dumps({"prs": prs, "comments": comments, "reviews": reviews, "total": total}))

    def calls(self, *prefix):
        lines = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [call for call in lines if call[:len(prefix)] == list(prefix)]

    def rows(self, kind="pr_comment"):
        return list(self.store.read(kind))

    def outbox_rows(self):
        path = events.DEFAULT_OUTBOX
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def one_pr(self, **kw):
        self.set_github(prs=[{"number": 7, "author": {"login": "dev", "is_bot": False}}],
                        comments={"7": kw.get("comments", [])}, reviews={"7": kw.get("reviews", [])})


class CollectRows(Fixture):
    def test_a_new_comment_becomes_a_pr_comment_event_with_its_project(self):
        self.one_pr(comments=[comment("https://gh/c1", reply=3)])
        collect.collect_all(self.store)
        [row] = self.rows()
        self.assertEqual((row["kind"], row["source"], row["url"]), ("pr_comment", "github:o/n", "https://gh/c1"))
        self.assertEqual(row["payload"], {
            "repo": "o/n", "pr": 7, "pr_author": "dev", "user": "reviewer", "path": "a.py", "commit": "abc",
            "url": "https://gh/c1", "reply": True, "created_at": "2026-11-20T10:00:00Z", "body": "fix this",
            "project": "proj", "stack": "python"})

    def test_a_review_with_a_body_is_a_row_with_no_path_and_an_empty_one_is_not(self):
        self.one_pr(reviews=[review("https://gh/r1", "overall"), review("https://gh/r2", "")])
        collect.collect_all(self.store)
        [row] = self.rows()
        self.assertEqual((row["url"], row["payload"]["path"], row["payload"]["reply"]), ("https://gh/r1", None, False))

    def test_bots_are_left_out_both_the_pull_request_author_and_the_commenter(self):
        self.set_github(prs=[{"number": 7, "author": {"login": "dev", "is_bot": False}},
                             {"number": 8, "author": {"login": "bot", "is_bot": True}}],
                        comments={"7": [comment("https://gh/c1", login="ci[bot]", kind="Bot"), comment("https://gh/c2")],
                                  "8": [comment("https://gh/c3")]}, reviews={})
        collect.collect_all(self.store)
        self.assertEqual([r["url"] for r in self.rows()], ["https://gh/c2"])

    def test_a_comment_already_in_the_store_is_not_recorded_again(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        collect.collect_all(self.store)
        self.one_pr(comments=[comment("https://gh/c1"), comment("https://gh/c2", created="2026-11-21T10:00:00Z")])
        with mock.patch.object(events, "record", wraps=events.record) as record:
            collect.collect_all(self.store)
        recorded = [call.kwargs.get("url") for call in record.call_args_list if call.args[0] == "pr_comment"]
        self.assertEqual(recorded, ["https://gh/c2"])
        self.assertEqual(len(self.rows()), 2)

    def test_rows_are_recorded_oldest_first_so_an_interrupted_run_leaves_a_prefix(self):
        self.set_github(prs=[{"number": 1, "author": {"login": "d"}}, {"number": 2, "author": {"login": "d"}}],
                        comments={"1": [comment("https://gh/late", created="2026-11-22T10:00:00Z")],
                                  "2": [comment("https://gh/early", created="2026-11-20T10:00:00Z")]}, reviews={})
        collect.collect_all(self.store)
        self.assertEqual([r["url"] for r in self.rows()], ["https://gh/early", "https://gh/late"])

    def test_every_new_row_goes_through_events_record(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        with mock.patch.object(events, "record") as record:
            collect.collect_all(self.store)
        kinds = [call.args[0] for call in record.call_args_list]
        self.assertEqual(kinds, ["pr_comment", "collect_run"])
        self.assertEqual(record.call_args_list[0].args[1], "github:o/n")
        self.assertEqual(self.rows(), [])           # the store itself was not written to by collect

    def test_the_filters_pick_one_repository_or_project(self):
        self.store.ledger_put("sources", [{"repo": "o/n", "project": "proj", "stack": "python"},
                                          {"repo": "o/m", "project": "other", "stack": "go"}])
        self.one_pr(comments=[comment("https://gh/c1")])
        collect.collect_all(self.store, project="other")
        self.assertEqual({c[c.index("--repo") + 1] for c in self.calls("pr", "list")}, {"o/m"})
        self.log.unlink()
        collect.collect_all(self.store, repo="o/n")
        self.assertEqual({c[c.index("--repo") + 1] for c in self.calls("pr", "list")}, {"o/n"})


class Incremental(Fixture):
    def search(self):
        call = self.calls("pr", "list")[-1]
        return call[call.index("--search") + 1] if "--search" in call else ""

    def test_the_first_run_fetches_every_pull_request_then_the_next_those_updated_since(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        with mock.patch.object(collect, "now", return_value="2026-11-24T09:30:00+00:00"):
            collect.collect_all(self.store)
        self.assertEqual(self.search(), "")
        [marker] = self.rows("collect_run")
        self.assertEqual(marker["payload"], {"source": "o/n", "project": "proj", "collected_at": "2026-11-24T09:30:00+00:00"})
        collect.collect_all(self.store)
        self.assertEqual(self.search(), "updated:>=2026-11-24")

    def test_the_marker_is_read_from_the_store_not_from_the_environment_or_a_file(self):
        self.one_pr()
        with mock.patch.object(collect, "now", return_value="2026-11-24T09:30:00+00:00"):
            collect.collect_all(self.store)
        other = dir_store.DirStore(self.tmp / "empty")
        other.ledger_put("sources", [{"repo": "o/n", "project": "proj", "stack": "python"}])
        collect.collect_all(other)
        self.assertEqual(self.search(), "")

    def test_one_marker_per_source_and_day(self):
        self.one_pr()
        with mock.patch.object(collect, "now", return_value="2026-11-24T09:30:00+00:00"):
            collect.collect_all(self.store)
        with mock.patch.object(collect, "now", return_value="2026-11-24T18:00:00+00:00"):
            collect.collect_all(self.store)
        self.assertEqual(len(self.rows("collect_run")), 1)

    def test_a_failing_gh_records_no_marker(self):
        self.one_pr()
        with mock.patch.object(collect, "gh_json", side_effect=subprocess.CalledProcessError(1, ["gh"], stderr="x")):
            with self.assertRaises(subprocess.CalledProcessError):
                collect.collect_all(self.store)
        self.assertEqual(self.rows("collect_run"), [])

    def test_an_unreadable_store_means_a_full_fetch_and_the_rows_still_go_to_the_outbox(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        broken = mock.Mock(spec=dir_store.DirStore, wraps=self.store)
        broken.read.side_effect = OSError("store away")
        broken.append.side_effect = OSError("store away")
        registry.bind_store("retro", broken)
        collect.collect_all(broken)
        self.assertEqual(self.search(), "")
        self.assertEqual([r["url"] for r in self.outbox_rows() if r["kind"] == "pr_comment"], ["https://gh/c1"])


class StoreAway(Fixture):
    def test_the_row_stays_in_the_outbox_and_arrives_on_the_next_trigger(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        away = mock.Mock(spec=dir_store.DirStore, wraps=self.store)
        away.append.side_effect = OSError("store away")
        registry.bind_store("retro", away)
        collect.collect_all(away)
        self.assertEqual(self.rows(), [])
        self.assertEqual([r["url"] for r in self.outbox_rows() if r["kind"] == "pr_comment"], ["https://gh/c1"])
        registry.bind_store("retro", self.store)
        events.flush()
        self.assertEqual([r["url"] for r in self.rows()], ["https://gh/c1"])
        self.assertEqual(self.outbox_rows(), [])

    def test_a_repeated_run_while_the_store_is_away_queues_the_row_once(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        away = mock.Mock(spec=dir_store.DirStore, wraps=self.store)
        away.append.side_effect = OSError("store away")
        registry.bind_store("retro", away)
        collect.collect_all(away)
        collect.collect_all(away)
        self.assertEqual(len([r for r in self.outbox_rows() if r["kind"] == "pr_comment"]), 1)


class Sessions(Fixture):
    def test_owner_messages_and_role_reports_are_recorded_once_each(self):
        self.store.ledger_put("sources", [{"sessions": "proj", "stack": "python", "claude_projects": "/x",
                                           "claude_prefix": "p"}])
        found = [{"kind": "owner", "url": "session:claude:s:1", "body": "no, wrong"},
                 {"kind": "role", "url": "session:codex:r:1", "body": "GO"}]
        with mock.patch.object(collect.sessions, "session_rows", side_effect=lambda *a, **k: iter([dict(r) for r in found])):
            collect.collect_all(self.store)
            collect.collect_all(self.store)
        self.assertEqual([r["url"] for r in self.rows("owner_correction")], ["session:claude:s:1"])
        self.assertEqual([r["url"] for r in self.rows("role_report")], ["session:codex:r:1"])
        self.assertEqual(self.rows("owner_correction")[0]["payload"]["project"], "proj")
        self.assertEqual(len(self.rows("collect_run")), 1)

    def test_the_second_run_reads_only_journals_changed_since_the_marker(self):
        self.store.ledger_put("sources", [{"sessions": "proj", "stack": "python"}])
        seen = []
        with mock.patch.object(collect.sessions, "session_rows", side_effect=lambda s, since=None: seen.append(since) or iter([])), \
                mock.patch.object(collect, "now", return_value="2026-11-24T09:30:00+00:00"):
            collect.collect_all(self.store)
            collect.collect_all(self.store)
        self.assertIsNone(seen[0])
        self.assertEqual(seen[1], 1795512600.0)    # 2026-11-24T09:30:00Z


class Status(Fixture):
    def test_counts_what_the_ledger_has_not_assessed(self):
        self.one_pr(comments=[comment("https://gh/c1"), comment("https://gh/c2"),
                              comment("https://gh/c3", reply=1)])
        collect.collect_all(self.store)
        self.store.ledger_put("findings", [{"id": "f1", "url": "https://gh/c1"}])
        self.set_github(prs=[], comments={}, reviews={}, total=4)
        [item, _] = collect.status(self.store)
        self.assertEqual((item["repo"], item["project"], item["pending_comments"], item["prs_updated_since"]),
                         ("o/n", "proj", 1, 4))        # c1 assessed, c3 is a reply
        self.assertTrue(item["collected_at"])

    def test_review_rounds_the_real_producer_wrote_are_pending_until_a_finding_names_them(self):
        from singlepane.client import review_rounds
        shown = {"task": {"title": "t"}, "events": [{"kind": "review_requested"}],
                 "runs": [{"profile": "w", "outcome": "review_requested"}, {"profile": "r", "outcome": "completed"}]}
        for task in ("t1", "t2", "t3"):
            review_rounds.record({"hook_event_name": "kanban_task_completed", "extra": {"task_id": task}},
                                 board=lambda _task: shown)
        self.store.ledger_put("findings", [{"id": "f1", "run": "board:t1"}, {"id": "f2", "run": "t2"}])
        for project in (None, "proj", "other"):      # a round has no project: `--project` does not hide it
            with self.subTest(project=project):
                *_, agents = collect.status(self.store, project)
                self.assertEqual(agents, {"agent_runs": ["board:t3"]})

    def test_with_no_collection_yet_the_search_is_skipped(self):
        [item, _] = collect.status(self.store)
        self.assertIsNone(item["collected_at"])
        self.assertIsNone(item["prs_updated_since"])
        self.assertEqual(self.calls("api"), [])

    def test_a_failing_search_is_unknown_not_an_error(self):
        self.one_pr()
        collect.collect_all(self.store)
        with mock.patch.object(collect, "gh_json", side_effect=subprocess.CalledProcessError(1, ["gh"])):
            [item, _] = collect.status(self.store)
        self.assertIsNone(item["prs_updated_since"])

    def test_a_sessions_source_counts_unassessed_owner_messages_and_role_reports(self):
        self.store.ledger_put("sources", [{"sessions": "proj", "stack": "python"}])
        self.store.append({"kind": "owner_correction", "source": "claude", "url": "u1",
                           "payload": {"project": "proj", "url": "u1"}})
        self.store.append({"kind": "owner_correction", "source": "claude", "url": "u2",
                           "payload": {"project": "proj", "url": "u2"}})
        self.store.append({"kind": "role_report", "source": "codex", "url": "u3",
                           "payload": {"project": "proj", "url": "u3"}})
        self.store.ledger_put("findings", [{"id": "f", "url": "u1"}])
        [item, _] = collect.status(self.store)
        self.assertEqual((item["pending_owner_messages"], item["pending_role_reports"]), (1, 1))


class CliFixture(Fixture):
    """The machine file naming a directory store, `harness retro ...` run as a subprocess."""

    def setUp(self):
        super().setUp()
        registry._store_registry.clear()
        self.machine = self.tmp / ".config" / "singlepane" / "machine.toml"      # where HOME=tmp finds it
        self.machine.parent.mkdir(parents=True)
        self.machine.write_text('[pools.c]\nclient = "claude"\n[retro]\ntype = "dir"\npath = "%s"\n'
                                '[projects.proj]\nrepo = "%s"\nkey = "P"\ndelivery = "push"\n' % (self.tmp / "data", self.tmp))

    def run_cli(self, *args):
        out, err = subprocess.run([sys.executable, "-m", "singlepane", "--config", str(self.machine), "retro", *args],
                                  capture_output=True, text=True, cwd=ROOT,
                                  env={**os.environ, "HOME": str(self.tmp), "PYTHONPATH": str(ROOT)}), None
        return out


class Command(CliFixture):
    def test_collect_prints_a_line_per_source_and_the_row_lands_in_the_store(self):
        self.one_pr(comments=[comment("https://gh/c1")])
        done = self.run_cli("collect")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("o/n: 1 pull requests updated, 1 new comments", done.stdout)
        self.assertEqual([r["url"] for r in self.rows()], ["https://gh/c1"])

    def test_status_json_is_the_list_of_items(self):
        done = self.run_cli("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        [item, agents] = json.loads(done.stdout)
        self.assertEqual((item["project"], agents), ("proj", {"agent_runs": []}))

    def test_status_text_names_the_pending_counts(self):
        done = self.run_cli("status")
        self.assertRegex(done.stdout, r"proj: 0 comments not assessed; unknown pull requests updated since never\n0 agent review runs not assessed")

    def test_without_sources_it_says_so_and_exits_with_the_no_data_code(self):
        (self.tmp / "data" / "ledger" / "sources.jsonl").unlink()
        self.machine.write_text(self.machine.read_text().split("[projects")[0])
        done = self.run_cli("collect")
        self.assertEqual(done.returncode, collect.NO_DATA)
        self.assertIn("no sources", done.stderr)

    def test_without_a_configured_store_it_says_so(self):
        self.machine.write_text('[pools.c]\nclient = "claude"\n')
        done = self.run_cli("collect")
        self.assertEqual(done.returncode, collect.NO_DATA)
        self.assertIn("no retro store", done.stderr)

    def test_a_failing_gh_is_one_error_line_and_exit_1(self):
        self.state.write_text("not json")
        done = self.run_cli("collect")
        self.assertEqual(done.returncode, 1)

    def test_path_defaults_prints_the_defaults_directory_with_the_retro_files(self):
        done = subprocess.run([sys.executable, "-m", "singlepane", "path", "defaults"], capture_output=True,
                              text=True, cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})
        defaults = Path(done.stdout.strip())
        self.assertTrue((defaults / "retro" / "procedure.md").is_file())


class Acceptance20(CliFixture):
    """`harness watch` with a fake GitHub: a reply with a new ETag, then one new comment -> the row is in the store."""

    def watch_pass(self, hook=None):
        feeds = watch.Feeds(["n"])
        answers = iter([(200, "a", "60"), (200, "b", "60")])
        get = lambda url, etag: next(answers)     # noqa: E731
        env = {"HOME": str(self.tmp), "PYTHONPATH": str(ROOT)}
        with mock.patch.dict(os.environ, env), mock.patch.object(watch, "HOOK", [sys.executable, "-c", "pass"]):
            feeds.check(get, lambda: watch.fire(self.machine))      # first look: learns the ETag
            self.assertEqual(self.rows(), [])
            self.one_pr(comments=[comment("https://gh/c1")])
            feeds.check(get, lambda: watch.fire(self.machine))      # a new ETag: the unpatched collect runs

    def test_a_new_etag_runs_collect_and_the_comment_row_appears_in_the_store(self):
        self.watch_pass()
        self.assertEqual([r["url"] for r in self.rows()], ["https://gh/c1"])

    def network_up(self):
        env = {**os.environ, "HOME": str(self.tmp), "PYTHONPATH": str(ROOT)}
        return subprocess.run([sys.executable, "-m", "singlepane", "--config", str(self.machine), "hook", "network-up"],
                              capture_output=True, text=True, cwd=ROOT, env=env)

    def test_with_the_store_away_the_row_waits_in_the_outbox_and_arrives_on_the_next_trigger(self):
        data = self.tmp / "data"
        data.rename(self.tmp / "data.away")
        data.write_text("not a directory")             # the store cannot be opened or created: it is away, sources and all
        self.watch_pass()
        outbox = self.tmp / ".local" / "state" / "harness" / "outbox.jsonl"
        self.assertIn("https://gh/c1", outbox.read_text())
        data.unlink()
        (self.tmp / "data.away").rename(data)           # the store is back
        self.assertEqual(self.rows(), [])
        done = self.network_up()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["url"] for r in self.rows()], ["https://gh/c1"])
        self.assertFalse(outbox.exists())


class WatchFire(unittest.TestCase):
    def done(self, code=0, err=b""):
        return mock.Mock(returncode=code, stderr=err)

    def test_fire_runs_the_hook_and_the_collect_with_the_selected_configuration(self):
        with mock.patch.object(watch.subprocess, "run", return_value=self.done()) as run:
            watch.fire("/etc/m.toml")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands, [watch.HOOK, [sys.executable, "-m", "singlepane", "--config", "/etc/m.toml",
                                                 "poll", "--force"],
                                    [sys.executable, "-m", "singlepane", "--config", "/etc/m.toml", "retro", "collect"]])

    def test_without_a_configuration_collect_takes_the_default(self):
        with mock.patch.object(watch.subprocess, "run", return_value=self.done()) as run:
            watch.fire()
        self.assertEqual(run.call_args_list[2].args[0], [sys.executable, "-m", "singlepane", "retro", "collect"])

    def test_run_hands_its_configuration_to_the_collect(self):
        machine = mock.Mock(projects={})
        now, naps = [1000.0], []

        def sleep(seconds):                 # the clock moves past the feed's interval, so the next pass finds it due
            naps.append(seconds)
            if len(naps) > 1:
                raise StopIteration
            now[0] += 100

        with mock.patch.object(watch, "gh_token"), mock.patch.object(watch, "scheduled_poll"), \
                mock.patch.object(watch.pr_events, "poll_all", return_value=True), \
                mock.patch.object(watch.subprocess, "run", return_value=self.done()) as run, \
                mock.patch.object(watch.Feeds, "check", side_effect=[60, 60]) as check:
            check.side_effect = lambda get, fire: fire() or 60
            with self.assertRaises(StopIteration):
                watch.run(machine, sleep=sleep, config="/etc/m.toml", clock=lambda: now[0])
        self.assertEqual(run.call_args_list[-1].args[0],
                         [sys.executable, "-m", "singlepane", "--config", "/etc/m.toml", "retro", "collect"])

    def test_a_failing_collect_is_reported_with_its_error_and_the_watch_goes_on(self):
        with mock.patch.object(watch.subprocess, "run", side_effect=[self.done(), self.done(), self.done(1, b"harness: gh failed: boom")]), \
                mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
            watch.fire()
        self.assertIn("retro collect exited 1", err.getvalue())
        self.assertIn("gh failed: boom", err.getvalue())

    def test_a_collect_that_hangs_or_cannot_start_does_not_stop_the_watch(self):
        for error in (subprocess.TimeoutExpired(["x"], 1), OSError("no python")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(watch.subprocess, "run", side_effect=[self.done(), self.done(), error]):
                    watch.fire()


class Workflow(CliFixture):
    """What the procedure does with the data, only through `harness retro`."""

    def retro(self, *args, stdin=""):
        env = {**os.environ, "HOME": str(self.tmp), "PYTHONPATH": str(ROOT)}
        return subprocess.run([sys.executable, "-m", "singlepane", "--config", str(self.machine), "retro", *args],
                              input=stdin, capture_output=True, text=True, cwd=ROOT, env=env)

    def test_sources_are_set_up_on_a_fresh_store_and_read_back(self):
        (self.tmp / "data" / "ledger" / "sources.jsonl").unlink()
        entries = [{"sessions": "p", "stack": "python"}]
        self.assertEqual(self.retro("ledger", "put", "sources", stdin=json.dumps(entries)).returncode, 0)
        done = self.retro("ledger", "get", "sources")
        self.assertEqual(json.loads(done.stdout), entries)

    def test_ledger_add_appends_and_put_replaces(self):
        self.retro("ledger", "put", "findings", stdin='[{"id": "f1", "url": "u1"}]')
        self.retro("ledger", "add", "findings", stdin='[{"id": "f2", "url": "u2"}]')
        self.assertEqual([f["id"] for f in json.loads(self.retro("ledger", "get", "findings").stdout)], ["f1", "f2"])
        self.retro("ledger", "put", "findings", stdin='[{"id": "f3"}]')
        self.assertEqual([f["id"] for f in json.loads(self.retro("ledger", "get", "findings").stdout)], ["f3"])

    def test_a_ledger_input_that_is_not_a_list_of_objects_is_refused_and_changes_nothing(self):
        self.retro("ledger", "put", "findings", stdin='[{"id": "f1"}]')
        done = self.retro("ledger", "put", "findings", stdin='{"id": "f9"}')
        self.assertEqual(done.returncode, 1)
        self.assertEqual([f["id"] for f in self.store.ledger_get("findings")], ["f1"])

    def test_read_gives_bodies_and_unassessed_leaves_out_cited_rows_and_replies(self):
        self.one_pr(comments=[comment("https://gh/c1", body="one"), comment("https://gh/c2", body="two"),
                              comment("https://gh/c3", body="three", reply=1)])
        self.assertEqual(self.retro("collect").returncode, 0)
        self.store.ledger_put("findings", [{"id": "f", "url": "https://gh/c1"}])
        rows = [json.loads(line) for line in self.retro("read", "pr_comment", "--unassessed").stdout.splitlines()]
        self.assertEqual([(r["url"], r["payload"]["body"]) for r in rows], [("https://gh/c2", "two")])
        every = self.retro("read", "pr_comment", "--project", "proj").stdout.splitlines()
        self.assertEqual(len(every), 3)

    def test_report_stores_the_text_through_the_port(self):
        done = self.retro("report", "retro/2026-11-25.md", stdin="# Retro\nall good\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        [row] = self.store.read("report")
        self.assertEqual((row["name"], row["payload"]), ("retro/2026-11-25.md", {"markdown": "# Retro\nall good\n"}))


class NoBypass(unittest.TestCase):
    def test_collect_never_writes_to_the_store_or_reads_the_data_directory_variable(self):
        source = (ROOT / "singlepane" / "retro" / "collect.py").read_text()
        code = re.sub(r'""".*?"""', "", source, flags=re.S)
        for forbidden in (r"store\w*\.append\(", r"ledger_put", r"report_put", r"\.write\(", r"write_text", r"open\(", r"AGENT_DATA_DIR",
                          r"agent-data", r"environ", r"getenv"):
            with self.subTest(forbidden=forbidden):
                self.assertIsNone(re.search(forbidden, code), forbidden)

    def test_the_scripts_it_replaces_are_not_mentioned_in_the_retro_texts(self):
        for name in ("defaults/retro/procedure.md", "defaults/retro/taxonomy.md", "skills/retro/SKILL.md"):
            with self.subTest(name=name):
                text = (ROOT / name).read_text()
                self.assertNotIn("scripts/collect.py", text)
                self.assertNotIn("AGENT_DATA_DIR", text)

    def test_the_procedure_and_the_skill_name_the_commands_and_places(self):
        procedure = (ROOT / "defaults/retro/procedure.md").read_text()
        self.assertIn("singlepane retro collect", procedure)
        self.assertIn("singlepane retro status", procedure)
        skill = (ROOT / "skills/retro/SKILL.md").read_text()
        for needle in ("$(singlepane path defaults)/retro/", "config_repo", "retro_store", "core/", "stacks/", "projects/"):
            self.assertIn(needle, skill)


if __name__ == "__main__":
    unittest.main()
