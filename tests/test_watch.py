#!/usr/bin/env python3
"""GitHub watch: conditional requests (ETag) to the owner's notifications and each project repository's events; a
304 costs no rate limit and changes nothing, a new ETag after the first look fires one tick for the whole pass;
an error waits for the next pass; the interval follows X-Poll-Interval, never under 60 s."""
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


if __name__ == "__main__":
    unittest.main()
