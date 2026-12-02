"""`singlepane weekly-report`: the weekly snapshot of the spend report (tokens per 1% of the 5h/week windows), for later
analysis: three groupings of the last 7 days, written to `~/.hermes/harness-reports/<date>-<host>.txt`."""
import contextlib
import io
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path


def report_main(argv):
    from .. import cli
    return cli.main(argv)


GROUPINGS = (("by pool, model", []), ("by role, effort", ["--by", "role,effort"]),
             ("by role, model, pool", ["--by", "role,model,pool"]))


def run(home, base_args, now=None):
    """Write the report file under `home`; `base_args` (for example `--config <file>`) go before each `report`."""
    now = now or datetime.now(timezone.utc)
    folder = Path(home) / ".hermes" / "harness-reports"
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{now:%F}-{socket.gethostname().split('.')[0]}.txt"
    lines = [f"# {now:%F %T} UTC, last 7 days"]
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        for title, extra in GROUPINGS:
            lines.append(f"## {title}")
            captured, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(errors):
                try:
                    report_main([*base_args, "report", "--days", "7", *extra])
                except SystemExit:
                    pass
            lines.append((captured.getvalue() + errors.getvalue()).rstrip("\n"))
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()
    out.write_text("\n".join(lines) + "\n")
    return out
