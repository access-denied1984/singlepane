"""vataga backend routes, mounted under /api/plugins/vataga/ in the Hermes gateway.

GET  /page   {"url": "http://127.0.0.1:<api.port>/#auth=<token>"}: the engine's own page, embedded by the desktop tab

The command: `vataga` on the gateway's PATH.
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vataga_core as core  # noqa: E402

from fastapi import APIRouter  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402

HARNESS = core.COMMAND
router = APIRouter()


@router.get("/page")
async def page():
    """Where the engine serves its page on this machine; the token goes in the fragment, which is never sent anywhere."""
    try:
        api, token, _ = await run_in_threadpool(core.endpoint, HARNESS)
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        return {"url": None, "error": str(error)}
    return {"url": f"{api}/#auth={token}"}
