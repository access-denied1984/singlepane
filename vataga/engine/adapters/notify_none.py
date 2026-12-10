"""The `none` notifier (`telegram.via = "none"`): sends nothing, logs what it would send."""
from .. import notify


class NoneNotify:
    def __init__(self, log=print):
        self.log = log

    def send(self, item, open_url):
        self.log(f"notify (none): would send {item['qid']} ({item['step']}) of {item['ref']}: {item['title']!r}; options {item['options']}; open {open_url or '-'}")
        return []

    def taps(self, timeout):
        return []

    def close(self, qid, sent, text):
        return None


notify.NOTIFIERS["none"] = lambda loaded, log=print, **_: NoneNotify(log)
