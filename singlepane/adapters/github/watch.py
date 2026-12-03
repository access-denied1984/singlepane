"""GitHub watch (`singlepane watch`, a user service): instead of a public webhook, conditional requests to the owner's
notifications and to each project repository's events. GitHub answers 304 to an unchanged ETag without counting
it against the rate limit; a new ETag means something happened (a comment, a review, a push, a merge), and one
`singlepane tick` runs for the pass (`singlepane hook board-done`, under its lock), a forced `singlepane poll` of the cards (core/card_poll.py) and so does an incremental
`singlepane retro collect` (it takes the pull requests updated since its last run itself, so nothing here names the
pull request that changed). The first look only learns the ETags. The
interval is GitHub's X-Poll-Interval, never under a minute; the 15-minute tick timer stays as the reconcile.
"""
import subprocess
import sys
import time
import urllib.error
import urllib.request

MIN_INTERVAL = 60
API = "https://api.github.com"


class Feeds:
    def __init__(self, urls):
        self.etags = {url: None for url in urls}

    def check(self, get, fire):
        """One pass: `get(url, etag) -> (status, etag, poll)`; fires once when any known feed changed. Returns the
        seconds to wait."""
        changed, interval = False, MIN_INTERVAL
        for url, etag in self.etags.items():
            try:
                status, new, poll = get(url, etag)
            except (OSError, ValueError) as error:
                print(f"singlepane watch: {url}: {error}", file=sys.stderr)
                continue
            interval = max(interval, int(poll or 0))
            if status == 200 and new and new != etag:
                changed = changed or etag is not None
                self.etags[url] = new
        if changed:
            fire()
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


def urls(machine):
    # a local delivery has no GitHub repository to watch: it is not asked about
    slugs = sorted({repo_slug(project.repo) for project in machine.projects.values() if project.delivery != "local"})
    return [f"{API}/notifications"] + [f"{API}/repos/{slug}/events?per_page=1" for slug in slugs]


HOOK = [sys.executable, "-m", "singlepane", "hook", "board-done"]
COLLECT = [sys.executable, "-m", "singlepane"]
COLLECT_ARGS = ["retro", "collect"]
COLLECT_TIMEOUT = 900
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


def run(machine, sleep=time.sleep, config=None):
    feeds = Feeds(urls(machine))
    get = github_get(gh_token)
    while True:
        sleep(feeds.check(get, lambda: fire(config)))
