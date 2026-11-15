"""agent-limits backend routes, mounted under /api/plugins/agent-limits/ in the Hermes gateway.

GET  /status          limit windows of every subscription pool and the open epics (cached, see limits_core)
POST /refresh         read the providers now

The harness path: env AGENT_LIMITS_HARNESS, default ~/agent-playbook/harness/harness on the gateway's machine.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import limits_core  # noqa: E402

from fastapi import APIRouter  # noqa: E402

HARNESS = os.environ.get("AGENT_LIMITS_HARNESS") or str(Path.home() / "agent-playbook" / "harness" / "harness")
cache = limits_core.Cache(HARNESS)
router = APIRouter()


@router.get("/status")
async def status():
    return dict(cache.snapshot(), harness=HARNESS)


@router.post("/refresh")
async def refresh():
    return dict(cache.snapshot(force=True), harness=HARNESS)
