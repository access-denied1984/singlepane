"""GitHub watch (`singlepane watch`, a user service): instead of a public webhook, conditional requests to the owner's
notifications and to each project repository's events. GitHub answers 304 to an unchanged ETag without counting
it against the rate limit; a new ETag means something happened (a comment, a review, a push, a merge): the pull
requests it concerns become `pr.*` events first (`pr_events.py`), then one
`singlepane tick` runs for the pass (`singlepane hook board-done`, under its lock), a forced `singlepane poll` of the cards (core/card_poll.py) and so does an incremental
`singlepane retro collect` (it takes the pull requests updated since its last run itself, so nothing here names the
pull request that changed). The first look only learns the ETags. The
interval is GitHub's X-Poll-Interval, never under a minute; the timer of `singlepane reconcile` (`reconcile_every`) stays as the reconcile,
and a gap of more than twice its interval since the last reconcile (a machine that slept) runs one at once. The
loop also runs the card poll on its own clock, every smallest `poll_every` of the projects (`singlepane poll`, which
skips a project whose own `poll_every` has not passed), so the poll does not wait for the tick.
"""
import functools
import subprocess
import sys
import time
import urllib.error
import urllib.request

from ...settings.config import default_path
from . import pr_events

MIN_INTERVAL = 60
API = "https://api.github.com"


class Feeds:
    """The ETags of the feeds. A change is only seen to once the events of it were read: `fire()` answering False
    says the read failed, and `repoll()` (without the tick) is made on every following pass until it answers True,
    though GitHub then answers 304. `armed` is set once the initial read was made: a feed that gives its first ETag
    after that (it was unreachable before) is news, not a first look."""

    def __init__(self, urls, repoll=None):
        self.etags = {url: None for url in urls}
        self.repoll, self.pending, self.armed = repoll, False, False

    def add(self, urls):
        for url in urls:
            self.etags.setdefault(url, None)

    def check(self, get, fire):
        """One pass: `get(url, etag) -> (status, etag, poll)`; fires once when any known feed changed. Returns the
        seconds to wait."""
        changed, interval = False, MIN_INTERVAL
        for url, etag in list(self.etags.items()):
            try:
                status, new, poll = get(url, etag)
            except (OSError, ValueError) as error:
                print(f"singlepane watch: {url}: {error}", file=sys.stderr)
                continue
            interval = max(interval, int(poll or 0))
            if status == 200 and new and new != etag:
                changed = changed or self.armed or etag is not None
                self.etags[url] = new
        if changed:
            self.pending = fire() is False
        elif self.pending and self.repoll:
            self.pending = self.repoll() is False
        return interval


def github_get(token):
    def get(url, etag):
        headers = {"Authorization": f"Bearer {token()}", "Accept": "application/vnd.github+json"}
        if etag:
            headers["If-None-Match"] = etag
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.headers.get("ETag"), response.headers.get("X-Poll-Interval")
        except urllib.error.HTTPError as error:
            if error.code == 304:
                return 304, etag, error.headers.get("X-Poll-Interval")
            raise OSError(f"HTTP {error.code}") from error
    return get


def gh_token():
    return subprocess.run(["gh", "auth", "token"], check=True, capture_output=True, text=True).stdout.strip()


def repo_slug(repo):
    return subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=repo,
                          check=True, capture_output=True, text=True).stdout.strip()


def urls(machine, missing=None):
    """The feeds of the projects' repositories. A project whose repository cannot be named (GitHub is away) is left
    out and its name appended to `missing`: the watch asks again, and `pr_events.poll_all` reconciles its runs."""
    slugs = set()
    for project in machine.projects.values():
        if project.delivery == "local":      # a local delivery has no GitHub repository to watch: it is not asked about
            continue
        try:
            slugs.add(repo_slug(project.repo))
        except (subprocess.SubprocessError, OSError) as error:
            print(f"singlepane watch: {project.name}: no repository: {error}", file=sys.stderr, flush=True)
            if missing is not None:
                missing.append(project.name)
    slugs = sorted(slugs)
    return [f"{API}/notifications"] + [f"{API}/repos/{slug}/events?per_page=1" for slug in slugs]


HOOK = [sys.executable, "-m", "singlepane", "hook", "board-done"]
COLLECT = [sys.executable, "-m", "singlepane"]
COLLECT_ARGS = ["retro", "collect"]
COLLECT_TIMEOUT = 900
RECONCILE_TIMEOUT = 900
POLL_TIMEOUT = 300


def report(name, done):
    """A step that exited nonzero is told on stderr with the end of what it said; the watch goes on."""
    if done.returncode:
        tail = (done.stderr or b"")[-500:]
        tail = tail.decode(errors="replace") if isinstance(tail, bytes) else tail
        print(f"singlepane watch: {name} exited {done.returncode}: {tail.strip()}", file=sys.stderr, flush=True)


def fire(config=None):
    print(f"singlepane watch: GitHub changed, tick at {time.strftime('%H:%M:%S')}", flush=True)
    report("board-done", subprocess.run(HOOK, stdin=subprocess.DEVNULL, capture_output=True, timeout=60))
    try:        # the cards the change may have touched: their events wait in the inbox for the next dispatch
        report("poll", subprocess.run([*COLLECT, *(["--config", str(config)] if config else []), "poll", "--force"],
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=POLL_TIMEOUT))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"singlepane watch: poll: {error}", file=sys.stderr)
    collect = [*COLLECT, *(["--config", str(config)] if config else []), *COLLECT_ARGS]
    try:
        # the events it records wait in the outbox when the store is away; a failed collect is repeated on the next change
        report("retro collect", subprocess.run(collect, stdin=subprocess.DEVNULL, capture_output=True,
                                               timeout=COLLECT_TIMEOUT))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"singlepane watch: retro collect: {error}", file=sys.stderr)


def run_reconcile(config=None):
    """One `singlepane reconcile`, for a machine that slept through its interval; a failure is told and the watch goes on."""
    argv = [sys.executable, "-m", "singlepane", *(["--config", str(config)] if config else []), "reconcile"]
    print(f"singlepane watch: gap since the last reconcile, reconcile at {time.strftime('%H:%M:%S')}", flush=True)
    try:
        report("reconcile", subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=RECONCILE_TIMEOUT))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"singlepane watch: reconcile: {error}", file=sys.stderr)


class Pace:
    """When the feeds and the card poll are next due: they keep separate clocks (the feeds follow GitHub's
    X-Poll-Interval, the poll the smallest `poll_every` of the projects)."""

    def __init__(self, clock=time.time, every=300):
        self.clock, self.every = clock, every
        self.feeds_at = self.poll_at = 0.0


def step(feeds, get, fire, poll, pace):
    """One wake-up: checks the feeds when they are due, runs the card poll when it is due (a poll that fails is told
    and the watch goes on); returns the seconds to sleep until the nearer of the two."""
    now = pace.clock()
    if now >= pace.feeds_at:
        pace.feeds_at = now + feeds.check(get, fire)
    if now >= pace.poll_at:
        pace.poll_at = now + pace.every
        try:
            poll()
        except (OSError, subprocess.SubprocessError) as error:
            print(f"singlepane watch: poll: {error}", file=sys.stderr)
    return max(min(pace.feeds_at, pace.poll_at) - now, 0)


def scheduled_poll(config=None):
    """The poll of the projects whose `poll_every` has passed: `singlepane poll` without `--force`."""
    report("poll", subprocess.run([*COLLECT, *(["--config", str(config)] if config else []), "poll"],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=POLL_TIMEOUT))


def observe(machine, config=None, poll=None, tick=None):
    """What a changed feed does: the pull requests it concerns become `pr.*` events (appended before the cursor
    moves), then the tick runs, also when a repository could not be read (it asks for a reconcile). Returns False
    when some repository was not read completely."""
    done = (poll or pr_events.poll_all)(machine)
    (tick or fire)(config)
    return done


def run(machine, sleep=time.sleep, config=None, clock=time.time, last=None, reconcile_now=None):
    """Polls the feeds; at the start and right after each sleep, before any poll, a gap of more than twice `reconcile_every` since the last reconcile (the
    machine slept, the timer did not fire) runs one reconcile at once."""
    from ...core import reconcile
    outages, missing = {}, []
    machine_file = config or default_path()
    last = last or reconcile.last
    reconcile_now = reconcile_now or functools.partial(run_reconcile, config)
    def gap():
        if reconcile.overdue(last(machine_file), clock(), machine.reconcile_every):
            reconcile_now()

    gap()                                          # before any network read, the repository lookup included
    feeds = Feeds(urls(machine, missing))
    get = github_get(gh_token)
    pace = Pace(clock=clock, every=min((project.poll_every for project in machine.projects.values()), default=300))
    pace.feeds_at = pace.clock() + feeds.check(get, lambda: None)      # the ETags first: a change during the initial read is seen on the next pass
    feeds.armed = True
    feeds.repoll = lambda: pr_events.poll_all(machine, outages=outages)
    feeds.pending = not feeds.repoll()             # no cursor yet: every open PR of the owner is an event
    changed = lambda: observe(machine, config, poll=lambda m: pr_events.poll_all(m, outages=outages))
    while True:
        if missing:
            missing.clear()
            feeds.add(urls(machine, missing))
        sleep(step(feeds, get, changed, lambda: scheduled_poll(config), pace))
        gap()                                      # right after the wake-up, before the poll
