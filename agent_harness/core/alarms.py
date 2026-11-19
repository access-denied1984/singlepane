"""Failures reach the owner. `report(text)` sends a ⛔ message through the owner channel (the CLI sets `sink` to its
notifier); `fallback(text, why)` is for a channel that failed itself: a desktop notification and the alarm log, so
a broken corkboard or a dead gateway is still seen. Nothing the harness gives up on is only printed to a log.
"""
import subprocess
import sys
from datetime import datetime
from pathlib import Path

LOG = Path.home() / ".hermes" / "logs" / "harness-alarms.log"
sink = None


def report(text):
    message = f"⛔ harness: {text}"
    print(message, file=sys.stderr)
    if sink is not None:
        sink(message)


def fallback(text, why):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as log:
            log.write(f"{datetime.now().isoformat(timespec='seconds')} not delivered ({why}): {text}\n")
    except OSError:
        pass
    try:
        subprocess.run(["notify-send", "--urgency=critical", "--app-name=Agent harness", "Agent harness", text],
                       capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
