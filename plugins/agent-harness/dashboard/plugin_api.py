"""agent-harness backend routes, mounted under /api/plugins/agent-harness/ in the Hermes gateway.

GET  /epics     the open epics of the harness (cached for a few seconds, see harness_core)
POST /refresh   read them now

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
