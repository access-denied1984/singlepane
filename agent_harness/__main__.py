"""`python -m agent_harness <command>`: the same entry point as the ``harness`` command."""
import fcntl
import sys

from .cli import main as _cli_main


def _acquire_lock_fd(lock_fd):
    """Acquire an exclusive non-blocking lock on the given file descriptor.

    Used by ``kanban sweep --lock-fd`` to guarantee that only one sweep
    runs at a time: the kernel releases the lock when the process exits,
    whether normally or after a crash.
    """
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def main(argv=None):
    """Entry point that handles --lock-fd before dispatching to the CLI."""
    if argv is None:
        argv = sys.argv[1:]

    # Look for --lock-fd <fd> before argparse (before command dispatch).
    lock_fd = None
    filtered_argv = []
    i = 0
    while i < len(argv):
        if argv[i] == "--lock-fd" and i + 1 < len(argv):
            try:
                lock_fd = int(argv[i + 1])
            except ValueError:
                pass
            i += 2
            continue
        filtered_argv.append(argv[i])
        i += 1

    # Acquire the lock on the passed fd (the parent opened and locked it).
    if lock_fd is not None:
        _acquire_lock_fd(lock_fd)

    sys.exit(_cli_main(filtered_argv))


if __name__ == "__main__":
    sys.exit(_cli_main())
