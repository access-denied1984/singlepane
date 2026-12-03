#!/usr/bin/env python3
"""GitHub watch: conditional requests (ETag) to the owner's notifications and each project repository's events; a
304 costs no rate limit and changes nothing, a new ETag after the first look fires one tick for the whole pass;
an error waits for the next pass; the interval follows X-Poll-Interval, never under 60 s."""
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.adapters.github import watch  # noqa: E402


class Get:
    def __init__(self, answers):
        self.answers, self.sent = answers, []      # url -> list of (status, etag, poll)

    def __call__(self, url, etag):
        self.sent.append((url, etag))
        status, new, poll = self.answers[url].pop(0)
        if status == "error":
            raise OSError("network down")
        return status, new, poll


class Pass(unittest.TestCase):
    def setUp(self):
        self.ticks = []

    def test_the_first_look_only_learns_the_etags(self):
        get = Get({"n": [(200, "a", "60")], "e": [(200, "x", "60")]})
        feeds = watch.Feeds(["n", "e"])
        self.assertEqual(feeds.check(get, lambda: self.ticks.append(1)), 60)
        self.assertEqual(self.ticks, [])

    def test_a_304_sends_the_etag_and_fires_nothing(self):
        get = Get({"n": [(200, "a", "60"), (304, "a", "60")], "e": [(200, "x", "60"), (304, "x", "60")]})
        feeds = watch.Feeds(["n", "e"])
        feeds.check(get, lambda: None)
        feeds.check(get, lambda: self.ticks.append(1))
        self.assertEqual(get.sent[-2:], [("n", "a"), ("e", "x")])
        self.assertEqual(self.ticks, [])

    def test_news_on_any_feed_fires_one_tick(self):
        get = Get({"n": [(200, "a", "60"), (200, "b", "60")], "e": [(200, "x", "60"), (200, "y", "60")]})
        feeds = watch.Feeds(["n", "e"])
        feeds.check(get, lambda: None)
        feeds.check(get, lambda: self.ticks.append(1))
        self.assertEqual(self.ticks, [1])

    def test_an_error_keeps_the_old_etag_and_the_other_feeds_still_count(self):
        get = Get({"n": [(200, "a", "60"), ("error", None, None), (304, "a", "60")],
                   "e": [(200, "x", "60"), (200, "y", "60"), (304, "y", "60")]})
        feeds = watch.Feeds(["n", "e"])
        feeds.check(get, lambda: None)
        feeds.check(get, lambda: self.ticks.append(1))
        feeds.check(get, lambda: self.ticks.append(2))
        self.assertEqual(self.ticks, [1])
        self.assertEqual(get.sent[-2], ("n", "a"))

    def test_the_interval_follows_github_but_never_below_a_minute(self):
        for poll, expected in (("120", 120), ("30", 60), (None, 60)):
            with self.subTest(poll=poll):
                feeds = watch.Feeds(["n"])
                self.assertEqual(feeds.check(Get({"n": [(200, "a", poll)]}), lambda: None), expected)


class Recovery(unittest.TestCase):
    """A change is only seen to once the events of it were read: a read that failed is made again on the next pass, also
    when GitHub then answers 304, and nothing between the first look and the initial read is lost."""

    def test_a_failed_read_is_made_again_on_the_next_pass_though_github_answers_304(self):
        get = Get({"n": [(200, "a", "60"), (200, "b", "60"), (304, "b", "60"), (304, "b", "60")]})
        feeds, reads = watch.Feeds(["n"]), []
        feeds.check(get, lambda: None)
        feeds.check(get, lambda: reads.append("fire") or False)
        feeds.repoll = lambda: reads.append("again") or True
        feeds.check(get, lambda: reads.append("fire"))
        feeds.check(get, lambda: reads.append("fire"))
        self.assertEqual(reads, ["fire", "again"])

    def test_a_read_that_keeps_failing_is_made_on_every_pass_without_repeating_the_tick(self):
        get = Get({"n": [(200, "a", "60"), (200, "b", "60"), (304, "b", "60"), (304, "b", "60")]})
        feeds, reads = watch.Feeds(["n"]), []
        feeds.repoll = lambda: reads.append("again") or False
        feeds.check(get, lambda: None)
        feeds.check(get, lambda: reads.append("fire") or False)
        feeds.check(get, lambda: reads.append("fire"))
        feeds.check(get, lambda: reads.append("fire"))
        self.assertEqual(reads, ["fire", "again", "again"])

    def test_a_feed_seen_for_the_first_time_after_the_initial_read_is_news(self):
        feeds, fired = watch.Feeds(["n", "e"]), []
        feeds.check(Get({"n": [(200, "a", "60")], "e": [("error", None, None)]}), lambda: fired.append(1))
        feeds.armed = True
        feeds.check(Get({"n": [(304, "a", "60")], "e": [(200, "x", "60")]}), lambda: fired.append(2))
        self.assertEqual(fired, [2])

    def test_a_feed_added_later_is_looked_at_too(self):
        feeds = watch.Feeds(["n"])
        feeds.add(["n", "e"])
        self.assertEqual(sorted(feeds.etags), ["e", "n"])


class Start(unittest.TestCase):
    """`watch.run`: the ETags are learned first, then the initial read; a change between the two is seen by the next
    pass and a failed initial read is made again."""

    def run_watch(self, polls, gets, slugs=None):
        order, machine = [], mock.Mock(projects={"p": mock.Mock(repo="/p", delivery="pr", name="p", poll_every=300)})
        answers = iter(gets)

        def get(url, etag):
            order.append(("get", url, etag))
            return next(answers)

        def poll(machine, **more):
            order.append(("poll",))
            return polls.pop(0)
        with mock.patch.object(watch, "github_get", return_value=get), mock.patch.object(watch, "gh_token"), \
                mock.patch.object(watch, "repo_slug", side_effect=slugs or (lambda repo: "o/r")), \
                mock.patch.object(watch.pr_events, "poll_all", side_effect=poll), \
                mock.patch.object(watch, "fire", side_effect=lambda config=None: order.append(("tick",))):
            now, sleeps = [0.0], [None] * (len(gets) // 2 - 1) + [StopIteration]

            def sleep(seconds):
                now[0] += seconds
                if (outcome := sleeps.pop(0)) is not None:
                    raise outcome
            with self.assertRaises(StopIteration), mock.patch.object(watch, "scheduled_poll"):
                watch.run(machine, last=lambda path: None, sleep=sleep, clock=lambda: now[0])
        return order

    def test_the_etags_are_learned_before_the_initial_read(self):
        order = self.run_watch([True], [(200, "a", "60"), (200, "x", "60"), (304, "a", "60"), (304, "x", "60")])
        self.assertEqual([step[0] for step in order[:3]], ["get", "get", "poll"])

    def test_a_change_between_the_first_look_and_the_initial_read_is_read_on_the_next_pass(self):
        order = self.run_watch([True, True], [(200, "a", "60"), (200, "x", "60"), (200, "b", "60"), (304, "x", "60")])
        self.assertEqual([step[0] for step in order if step[0] != "get"], ["poll", "poll", "tick"])

    def test_a_failed_initial_read_is_made_again_on_the_next_pass(self):
        order = self.run_watch([False, True], [(200, "a", "60"), (200, "x", "60"), (304, "a", "60"), (304, "x", "60")])
        self.assertEqual([step[0] for step in order if step[0] != "get"], ["poll", "poll"])

    def test_a_repository_that_gives_no_slug_does_not_end_the_watch_and_is_asked_again(self):
        asked = []

        def slugs(repo):
            asked.append(repo)
            if len(asked) == 1:
                raise subprocess.CalledProcessError(1, ["gh"], stderr="no network")
            return "o/r"
        order = self.run_watch([True, True], [(200, "a", "60"), (200, "x", "60"), (304, "a", "60"), (200, "y", "60")], slugs)
        self.assertEqual(len(asked), 2)
        self.assertEqual([step[0] for step in order if step[0] != "get"], ["poll", "poll", "tick"])


class Slugs(unittest.TestCase):
    def test_a_project_whose_repository_cannot_be_read_is_left_out_of_the_feeds(self):
        projects = {k: mock.Mock(repo=f"/{k}", delivery="pr") for k in ("a", "b")}
        machine = mock.Mock(projects=projects)

        def slug(repo):
            if repo == "/a":
                raise subprocess.CalledProcessError(1, ["gh"], stderr="offline")
            return "o/b"
        with mock.patch.object(watch, "repo_slug", side_effect=slug):
            self.assertEqual(watch.urls(machine), [f"{watch.API}/notifications", f"{watch.API}/repos/o/b/events?per_page=1"])


class Fire(unittest.TestCase):
    def test_fire_runs_the_board_done_hook(self):
        with mock.patch.object(watch.subprocess, "run") as run:
            watch.fire()
        self.assertEqual(run.call_args_list[0].args[0], [sys.executable, "-m", "singlepane", "hook", "board-done"])

    def test_fire_forces_a_card_poll_after_the_hook_and_survives_its_failure(self):
        with mock.patch.object(watch.subprocess, "run") as run:
            watch.fire()
        self.assertEqual(run.call_args_list[1].args[0], [sys.executable, "-m", "singlepane", "poll", "--force"])
        with mock.patch.object(watch.subprocess, "run", side_effect=[mock.MagicMock(returncode=0, stdout=b"", stderr=b""),
                                                                     OSError("no"), mock.MagicMock(returncode=0, stdout=b"", stderr=b"")]) as run:
            watch.fire()
        self.assertEqual(run.call_count, 3)         # the collect still runs


class Schedule(unittest.TestCase):
    """The card poll runs on its own clock: every `poll_every` of the projects, whatever the feeds say."""

    def run_for(self, seconds, every, interval):
        now, polls, feed_checks = [0.0], [], []

        class Feeds:
            def check(self_, get, fire):
                feed_checks.append(now[0])
                return interval

        def sleep(n):
            now[0] += n
        steps = []
        state = watch.Pace(clock=lambda: now[0], every=every)
        while now[0] < seconds:
            wait = watch.step(Feeds(), None, lambda: None, lambda: polls.append(now[0]), state)
            steps.append(wait)
            sleep(wait)
        return polls, feed_checks

    def test_the_poll_runs_every_poll_every_although_the_feeds_wait_longer(self):
        polls, feeds = self.run_for(1000, every=300, interval=900)
        self.assertEqual(polls, [0.0, 300.0, 600.0, 900.0])
        self.assertEqual(feeds, [0.0, 900.0])

    def test_the_feeds_keep_their_own_interval_when_the_poll_is_rarer(self):
        polls, feeds = self.run_for(300, every=1000, interval=100)
        self.assertEqual(feeds, [0.0, 100.0, 200.0])
        self.assertEqual(polls, [0.0])

    def test_a_poll_that_raises_does_not_stop_the_watch(self):
        state = watch.Pace(clock=lambda: 0.0, every=60)

        class Feeds:
            def check(self_, get, fire):
                return 60

        def boom():
            raise OSError("no")
        self.assertEqual(watch.step(Feeds(), None, lambda: None, boom, state), 60)


class Observe(unittest.TestCase):
    def test_the_events_are_appended_before_the_tick_runs(self):
        order = []
        watch.observe(None, poll=lambda machine: order.append("events"), tick=lambda config: order.append("tick"))
        self.assertEqual(order, ["events", "tick"])

    def test_the_tick_runs_though_the_read_failed_and_the_failure_is_returned(self):
        order = []
        done = watch.observe(None, poll=lambda machine: order.append("events") or False, tick=lambda config: order.append("tick"))
        self.assertEqual((order, done), (["events", "tick"], False))
        self.assertTrue(watch.observe(None, poll=lambda machine: True, tick=lambda config: None))


if __name__ == "__main__":
    unittest.main()
