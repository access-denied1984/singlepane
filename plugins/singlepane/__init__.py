"""singlepane has no agent-side tools or hooks: its work is the dashboard/ backend and the desktop/ window.

One thing runs in the Hermes gateway: with `telegram.via = "hermes"` the daemon puts buttons on the Hermes bot's messages
and the gateway, which owns the bot's updates, receives the taps; `taps_factory` forwards them to the local API.
"""
import asyncio
import json
import urllib.request

PREFIX = "sp:"
OFFLINE = "singlepane is offline"
UNKNOWN = "already answered"        # what the own bot says to a button it cannot resolve


def forward(short, k, user):
    """POST the tap to the local API with the local token; the text the API answers with. OSError when it is not reachable."""
    from singlepane.engine import api, settings
    loaded = settings.load()
    request = urllib.request.Request(
        f"http://{api.HOST}:{loaded.value('api.port')}/api/answer-tap", json.dumps({"short": short, "k": k, "user": user}).encode(),
        {"Authorization": f"Bearer {api.token(loaded)}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=2 * loaded.value("inbox.answer_wait")) as response:
        return json.loads(response.read())["text"]


def taps_factory(native, adapter):
    """`factory(native, adapter)` of `register_telegram_handler`: the gateway's PTB `Application` gets a handler for the
    `sp:` buttons ahead of the core's catch-all (group -1 runs before group 0) and it stops the later groups."""
    from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler

    async def handle(update, context):
        query = update.callback_query
        _, _, rest = query.data.partition(PREFIX)
        short, _, k = rest.partition(":")
        if short and k.isdigit():
            try:
                text = await asyncio.to_thread(forward, short, int(k), query.from_user.id)
            except (OSError, ValueError, KeyError):
                text = OFFLINE
        else:
            text = UNKNOWN
        await query.answer(text)
        raise ApplicationHandlerStop

    native.add_handler(CallbackQueryHandler(handle, pattern=f"^{PREFIX}"), group=-1)


def register(ctx):
    ctx.register_telegram_handler(taps_factory)
