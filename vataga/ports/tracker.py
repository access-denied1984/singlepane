"""What the engine takes from a tracker: its error class and the two ways a task is closed."""


class TrackerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


CLOSE_REASONS = ("completed", "not_planned")


def close_reason(reason):
    """`reason` when it is one of the two ways a task is closed (`completed`, `not_planned`), else a refusal."""
    if reason not in CLOSE_REASONS:
        raise TrackerError(f"a task is closed as one of {', '.join(CLOSE_REASONS)}, not {reason!r}")
    return reason
