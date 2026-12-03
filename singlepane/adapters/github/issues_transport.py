"""GitHub's HTTP transport for the issue tracker client: authenticated reads, Link pagination and the error classes.

`fetch(method, url, headers, body) -> (status, headers, bytes)` is the one call that touches the network (tests give
their own); the default goes through `urllib`. A list read is complete or it fails: a page that repeats, a `next`
link to another host or more pages than `MAX_PAGES` raise instead of returning what was read so far.
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from ...ports.tracker import TrackerError

API = "https://api.github.com"
MAX_PAGES = 500
TIMEOUT_SECONDS = 30
REASONS = ("missing", "scope", "invalid", "rate_limited", "transient", "unsupported", "conflict")


class GitHubError(TrackerError):
    """A provider failure with its class (`reason`, one of `REASONS`) and whether it may have written (`write`)."""

    def __init__(self, message, status=None, reason="transient", write="none"):
        super().__init__(message, status)
        assert reason in REASONS, reason
        self.reason, self.write = reason, write


def urlopen_fetch(method, url, headers, body):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()


def message_of(raw):
    try:
        text = json.loads(raw).get("message")
    except (ValueError, AttributeError):
        return ""
    return text if isinstance(text, str) else ""


def classify(status, headers, detail):
    """The reason class of an HTTP failure; 404 is `missing` here and is turned into `scope` by the caller that
    has not confirmed repository access."""
    if status == 429 or (status == 403 and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers
                                            or "rate limit" in detail.lower())):
        return "rate_limited"
    if status in (401, 403):
        return "scope"
    if status in (404, 410):
        return "missing"
    if status == 409:
        return "conflict"
    if status in (400, 422):
        return "invalid"
    return "transient"


def unsure(method, reads=False):
    """The effect of a write that got no usable answer: unknown (a read, a GET or a GraphQL query, changes nothing)."""
    return "none" if reads or method == "GET" else "unknown"


class Transport:
    def __init__(self, token, fetch=None, api=API, size=100):
        self.token, self.fetch, self.api, self.size = token, fetch or urlopen_fetch, api.rstrip("/"), size

    def redact(self, text):
        token = self.token()
        return text.replace(token, "<token>") if token else text

    def failure(self, text, status=None, reason="transient", write="none"):
        return GitHubError(self.redact(text), status, reason, write)

    def send(self, method, path, body=None, query=None, reads=False):
        url = path if path.startswith("https://") else self.api + path
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
        if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(self.api).netloc:
            raise self.failure(f"{method} {path}: a link to another host is refused", reason="invalid")
        headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "singlepane"}
        data = None if body is None else json.dumps(body).encode()
        try:
            status, reply, raw = self.fetch(method, url, headers, data)
        except (OSError, ValueError) as error:
            raise self.failure(f"{method} {path}: the server is not reachable ({type(error).__name__})",
                               write=unsure(method, reads)) from None
        if not 200 <= status < 300:
            detail = message_of(raw)
            raise self.failure(f"{method} {path}: HTTP {status}{': ' + detail if detail else ''}", status,
                               classify(status, reply, detail), unsure(method, reads) if status >= 500 else "none")
        try:
            return (json.loads(raw) if raw else None), reply
        except ValueError:
            raise self.failure(f"{method} {path}: the answer is not JSON", write=unsure(method, reads)) from None

    def get(self, path, query=None):
        return self.send("GET", path, query=query)[0]

    def pages(self, path, query=None, check=None):
        """Every row of a list, following `Link: rel="next"`; rows seen twice (repository and number) are kept once.
        `check(row)` judges every row received, before the rows are deduplicated, so a partial row never hides
        behind a complete one of the same number."""
        items, seen, url, query = [], set(), path, {**(query or {}), "per_page": self.size}
        for _ in range(MAX_PAGES):
            chunk, headers = self.send("GET", url, query=query)
            if not isinstance(chunk, list):
                raise self.failure(f"GET {path}: a list was expected")
            if not all(isinstance(row, dict) for row in chunk):
                raise self.failure(f"GET {path}: a row of the list is not an object")
            if check:
                for row in chunk:
                    check(row)
            fresh = [row for row in chunk if (key := (row.get("repository_url"),
                                                     row.get("number", row.get("id", row.get("name"))))) not in seen
                     and not seen.add(key)]
            items += fresh
            found = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("link", ""))
            if not found:
                return items
            if chunk and not fresh:
                raise self.failure(f"GET {path}: the server returned the same page again; it does not page")
            url, query = found.group(1), None
        raise self.failure(f"GET {path}: more than {MAX_PAGES} pages")

    def graphql(self, query, variables, write=False):
        """The `data` of a GraphQL answer; for a mutation (`write`) every failure has an unknown effect."""
        data, _ = self.send("POST", "/graphql", {"query": query, "variables": variables}, reads=not write)
        if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
            raise self.failure("POST /graphql: the answer has errors or no data", write="unknown" if write else "none")
        return data["data"]
