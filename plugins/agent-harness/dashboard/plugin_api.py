"""agent-harness backend routes, mounted under /api/plugins/agent-harness/ in the Hermes gateway.

GET  /epics     the open epics of the harness (cached for a few seconds, see harness_core)
POST /refresh   read them now
POST /publish/{run}   the owner pressed «ок <PR>» on a Kanban card: `harness kanban publish <run>`

The harness path: env AGENT_HARNESS_BIN, default ~/agent-playbook/harness/harness on the gateway's machine.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_core  # noqa: E402

from fastapi import APIRouter  # noqa: E402

HARNESS = os.environ.get("AGENT_HARNESS_BIN") or str(Path.home() / "agent-playbook" / "harness" / "harness")
cache = harness_core.Cache(HARNESS)
router = APIRouter()


@router.get("/epics")
async def epics():
    return dict(cache.snapshot(), harness=HARNESS)


@router.post("/refresh")
async def refresh():
    return dict(cache.snapshot(force=True), harness=HARNESS)


@router.post("/publish/{run}")
async def publish(run: str):
    import re
    from starlette.concurrency import run_in_threadpool
    if not re.fullmatch(r"[a-z][a-z0-9]*-pr\d+", run):
        return {"ok": False, "output": f"not a PR fix run: {run}"}
    ok, output = await run_in_threadpool(harness_core.act, HARNESS, "kanban", "publish", run)
    cache.snapshot(force=True)
    return {"ok": ok, "output": output}
