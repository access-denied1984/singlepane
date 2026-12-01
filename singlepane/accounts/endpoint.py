"""A pool on a model with no limit windows (a local one): it is open while its endpoint answers.

The check is `GET <check_url>/models` with the key of `check_key_file` as a bearer token; open means 200 within
`check_timeout` seconds. Anything else closes the pool with the reason "endpoint not answering".
"""
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

NOT_ANSWERING = "endpoint not answering"


@dataclass(frozen=True)
class Reading:
    """What a pool without windows reports in place of (five_hour, week)."""
    up: bool
    reason: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer of the URL asked, not of the API behind it: it stays an HTTPError with its code."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def check(pool):
    request = urllib.request.Request(pool.check_url.rstrip("/") + "/models")
    if pool.check_key_file:
        try:
            key = Path(pool.check_key_file).expanduser().read_text().strip()
        except OSError as error:
            return Reading(False, f"key file not read: {error}")
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with _OPENER.open(request, timeout=pool.check_timeout) as answer:
            status = answer.status
    except urllib.error.HTTPError as error:
        status = error.code
    except (OSError, ValueError) as error:       # refused, unreachable, timed out, a bad URL
        return Reading(False, f"{NOT_ANSWERING} ({error})")
    if status != 200:
        return Reading(False, f"{NOT_ANSWERING} (HTTP {status})")
    return Reading(True, "ok")
