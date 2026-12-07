"""The Hermes bot (`telegram.via = "hermes"`): the daemon sends and closes with the Hermes bot's token, never polls.

The message and its keyboard are the own bot's (`telegram_bot.BotNotify`). The Hermes gateway owns the bot's updates, so
`getUpdates` is never called: the `singlepane` Hermes plugin forwards each tap to `POST /api/answer-tap`. The token is read
from `~/.hermes/.env` by the name in `telegram.target` each time it is used, and is never kept, printed or logged.
"""
from .. import notify, telegram_auth
from ..ports import NotifyError
from . import telegram_bot
from .telegram_bot import BotNotify, post


class HermesBotNotify(BotNotify):
    def __init__(self, token_reader, owners, http, sent, log=print, answer=None, items=None, translate=None, link=None):
        self.owners, self.http, self.sent, self.log, self.token_reader = list(owners), http, sent, log, token_reader
        self.answer, self.items, self.translate, self.link = answer or (lambda *_: "already answered"), items or (lambda qid: None), translate or str, link

    @property
    def token(self):
        return self.token_reader()

    def taps(self, timeout):
        return []

    def stop(self):
        return None


def build(loaded, log=print, sent=None, http=post, answer=None, items=None, **_):
    """`(loaded, log)` of `notify.connect`; the token is looked up when a message goes out."""
    name = loaded.value("telegram.target")

    def reader():
        token = telegram_auth.hermes_token(name)
        if token is None:
            raise NotifyError(f"{name} is not set in ~/.hermes/.env")
        return token

    return HermesBotNotify(reader, loaded.value("telegram.owners"), http, sent or notify.Sent(), log, answer, items,
                           telegram_bot.translator(loaded), telegram_bot.link(loaded))


notify.NOTIFIERS["hermes"] = build
