"""Gateway hook: the gateway started, so the retro events left in the outbox are delivered (`singlepane hook network-up`).

Hermes imports this file at gateway start (`<profile>/hooks/harness-outbox/`, linked by `singlepane install`). The
delivery runs in its own process, detached: a slow store never holds the gateway up, and a failure is the outbox's
to keep for the next trigger.
"""
import shutil
import subprocess
import sys

EVENT = "gateway:startup"


def command():
    found = shutil.which("singlepane")
    return [found] if found else [sys.executable, "-m", "singlepane"]


def handle(event_type, context):
    if event_type != EVENT:
        return
    subprocess.Popen([*command(), "hook", "network-up"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
