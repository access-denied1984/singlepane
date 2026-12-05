"""Who the Telegram Mini App says it is: the check of `initData` (C4.3) and the bot token it is checked against.

Algorithm: core.telegram.org/bots/webapps, "Validating data received via the Mini App". `check` returns the owner's user id
or raises `Refused`.
"""
import hashlib
import hmac
import json
from pathlib import Path
from urllib.parse import parse_qsl


class Refused(Exception):
    """The initData is not accepted; the message says why (it is never shown with the data)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def check(init_data, bot_token, owners, max_age, now):
    """The user id of `init_data` when it is signed with `bot_token`, is at most `max_age` seconds old at `now` (epoch
    seconds) and names one of `owners`; else `Refused`."""
    fields = dict(parse_qsl(init_data or "", keep_blank_values=True))
    given = fields.pop("hash", None)
    if not given:
        raise Refused("no hash")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    text = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    if not hmac.compare_digest(hmac.new(secret, text.encode(), hashlib.sha256).hexdigest(), given.lower()):
        raise Refused("wrong hash")
    try:
        made = int(fields["auth_date"])
    except (KeyError, ValueError):
        raise Refused("no auth_date") from None
    if now - made > max_age:
        raise Refused("too old")
    try:
        user = json.loads(fields["user"])["id"]
    except (KeyError, ValueError, TypeError):
        raise Refused("no user") from None
    if isinstance(user, bool) or not isinstance(user, int):
        raise Refused("no user")
    if user not in owners:
        raise Refused("not an owner")
    return user


def token_of(loaded, environ_file=None):
    """The bot token of the active `telegram.via` (`bot`: the `telegram.token_file`; `hermes`: the variable named by
    `telegram.target` in `~/.hermes/.env`), or None when there is none. Never printed or logged."""
    if loaded.value("telegram.via", "bot") == "hermes":
        name = loaded.value("telegram.target", "TELEGRAM_BOT_TOKEN")
        file = Path(environ_file) if environ_file else Path.home() / ".hermes" / ".env"
        try:
            lines = file.read_text().splitlines()
        except OSError:
            return None
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip().removeprefix("export ").strip() == name:
                return value.strip().strip("\"'") or None
        return None
    file = loaded.value("telegram.token_file")
    if not file:
        return None
    try:
        return Path(file).expanduser().read_text().strip() or None
    except OSError:
        return None
