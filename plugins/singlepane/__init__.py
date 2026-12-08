"""singlepane has no agent-side tools or hooks: its work is the dashboard/ backend and the desktop/ window.

One thing runs in the Hermes gateway: with `telegram.via = "hermes"` the daemon puts buttons on the Hermes bot's messages
and the gateway, which owns the bot's updates, receives the taps; `taps_factory` forwards them to the local API.
"""
import asyncio
import importlib.util
import json
import urllib.request
from pathlib import Path

PATTERN = "^sp2?:"                  # `sp:<short>:<k>` (v 1) and `sp2:<short>:<g>:<k>` (v 2)
OFFLINE = "singlepane is offline"
UNKNOWN = "already answered"        # what the own bot says to a button it cannot resolve


def core():
    """The dashboard's helper module, loaded from its file: the gateway imports this plugin as a bare module, not a package."""
    spec = importlib.util.spec_from_file_location("singlepane_core", Path(__file__).parent / "dashboard" / "singlepane_core.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse(data):
    """`(short, g, k, v)` of a button's data, or None: `sp2:<short>:<g>:<k>` is v 2, `sp:<short>:<k>` v 1 (no `g`)."""
    parts = str(data).split(":")
    if len(parts) == 4 and parts[0] == "sp2" and parts[1] and parts[2].isdigit() and parts[3].isdigit():
        return parts[1], int(parts[2]), int(parts[3]), 2
    if len(parts) == 3 and parts[0] == "sp" and parts[1] and parts[2].isdigit():
        return parts[1], None, int(parts[2]), 1
    return None


def forward(short, k, user, v=1, g=None, chat=None, message=None):
    """POST the tap to the local API with the local token; the text the API answers with. OSError when it is not reachable."""
    # the CLI says where the API is (a fresh process: a setting a merge added does not break this long-lived one)
    try:
        api, token, answer_wait = core().endpoint("singlepane")
    except RuntimeError as error:
        raise OSError(str(error))
    body = {"short": short, "k": k, "user": user, "v": v, **({"g": g} if g is not None else {}),
            **({"chat": chat} if chat is not None else {}), **({"message": message} if message is not None else {})}
    request = urllib.request.Request(
        f"{api}/api/answer-tap", json.dumps(body).encode(),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=2 * answer_wait) as response:       # the API holds an answer up to `inbox.answer_wait` seconds
        return json.loads(response.read())["text"]


def taps_factory(native, adapter):
    """`factory(native, adapter)` of `register_telegram_handler`: the gateway's PTB `Application` gets a handler for the
    `sp:` and `sp2:` buttons ahead of the core's catch-all (group -1 runs before group 0) and it stops the later groups."""
    from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler

    async def handle(update, context):
        query = update.callback_query
        found = parse(query.data)
        if found:
            short, g, k, v = found
            shown = getattr(query, "message", None)
            chat, message = getattr(getattr(shown, "chat", None), "id", None), getattr(shown, "message_id", None)
            try:
                text = await asyncio.to_thread(forward, short, k, query.from_user.id, v, g, chat, message)
            except (OSError, ValueError, KeyError):
                text = OFFLINE
        else:
            text = UNKNOWN
        await query.answer(text)
        raise ApplicationHandlerStop

    native.add_handler(CallbackQueryHandler(handle, pattern=PATTERN), group=-1)


def register(ctx):
    ctx.register_telegram_handler(taps_factory)
