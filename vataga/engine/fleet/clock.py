"""Elapsed time that counts sleep and ignores wall-clock changes (C9)."""
import time


def elapsed() -> float:
    boot = getattr(time, "CLOCK_BOOTTIME", None)
    return time.clock_gettime(boot) if boot is not None else time.monotonic()
