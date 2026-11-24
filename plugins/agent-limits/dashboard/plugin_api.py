"""agent-limits backend routes, mounted under /api/plugins/agent-limits/ in the Hermes gateway.

GET  /status          limit windows of every subscription pool (cached, see limits_core)
POST /refresh         read the providers now

The harness path: the `harness` command on the gateway's PATH.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import limits_core  # noqa: E402

from fastapi import APIRouter  # noqa: E402

HARNESS = "harness"
cache = limits_core.Cache(HARNESS)
router = APIRouter()


@router.get("/status")
async def status():
    return dict(cache.snapshot(), harness=HARNESS)


@router.post("/refresh")
async def refresh():
    return dict(cache.snapshot(force=True), harness=HARNESS)
