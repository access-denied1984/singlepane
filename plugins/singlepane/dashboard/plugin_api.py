"""singlepane backend routes, mounted under /api/plugins/singlepane/ in the Hermes gateway.

GET  /epics     the open epics of the harness (cached for a few seconds, see singlepane_core)
POST /refresh   read them now
POST /publish/{run}   the owner pressed «ок <PR>» on a Kanban card: starts `kanban publish <run>` in the
                      background and returns at once
GET  /publish/{run}   its state: idle, running, done or failed, with the last output lines
GET  /queue     the cards that start next, in order
GET  /mode      the work mode in force (`mode show --json`)
POST /mode      switch it: {kind, max_active, start, end, every_min, today}
GET  /controls  the owner's controls: queue, jobs, approvals, projects (`controls show --json`)
POST /controls  change some of them: {queue} | {jobs} | {approvals} | {policy} | {skip}
POST /switch/{stop|start}   the header buttons
GET  /tracker/{project}/{epics|cards}   the queue picker's lists (cached 5 min; ?fresh=true reads now)
GET  /history/{task|review}/{project}/{number}   one page of the read-only history of a card or a colleague PR
                      (?after=<cursor>&limit=<n>&question=<id>); sends nothing, runs no model, writes nothing
GET  /discussion/{task|review}/{project}/{number}   the draft of a discussion with an orchestrator about it (the profile
                      and a short starter, or why there is none); sends nothing, runs no model, writes nothing
GET  /page             {"url": "http://127.0.0.1:<api.port>/#auth=<token>"}: the engine's own page, embedded by the desktop tab
GET  /limits           limit windows of every subscription pool (cached, see singlepane_core)
POST /limits/refresh   read the providers now

The command: `singlepane` on the gateway's PATH, `harness` where only that one is.
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))   # the checkout the plugin is linked from: the engine package
import singlepane_core as core  # noqa: E402
from singlepane.engine import api as engine_api, settings  # noqa: E402

from fastapi import APIRouter, Body  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402

HARNESS = core.COMMAND
cache = core.EpicsCache(HARNESS)
limits = core.LimitsCache(HARNESS)
publishing = core.Publish(HARNESS)
router = APIRouter()


@router.get("/epics")
async def epics():
    # a refresh runs the harness for seconds: never on the gateway's event loop (a loop that stops answering for
    # 90 s is killed by the gateway's own watchdog, and every running worker with it)
    return dict(await run_in_threadpool(cache.snapshot), harness=HARNESS)


@router.post("/refresh")
async def refresh():
    return dict(await run_in_threadpool(cache.snapshot, True), harness=HARNESS)


def _valid(run):
    import re
    return re.fullmatch(r"[a-z][a-z0-9]*-pr\d+", run) is not None


@router.post("/publish/{run}")
async def publish(run: str):
    if not _valid(run):
        return {"ok": False, "state": "failed", "output": f"not a PR fix run: {run}"}
    return dict(publishing.start(run), ok=True)


@router.get("/publish/{run}")
async def publish_status(run: str):
    return dict(publishing.status(run), ok=_valid(run))


@router.get("/queue")
async def queue():
    """The cards the harness would start next (`tick --dry-run --json`, about 10 s: tracker and GitHub)."""
    ok, data = await run_in_threadpool(core.query, HARNESS, "tick", "--dry-run", timeout=90)
    return {"ok": ok, **(data if ok else {"queue": [], "error": data})}


def _tick_now():
    """A change may let cards start or stop now: run the hook at once, in the background, like the board hooks do (`hook board-done`)."""
    subprocess.Popen([HARNESS, "hook", "board-done"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


@router.get("/controls")
async def get_controls():
    ok, data = await run_in_threadpool(core.query, HARNESS, "controls", "show")
    return {"ok": ok, **(data if ok else {"error": data})}


@router.post("/controls")
async def set_controls(change: dict = Body(...)):
    try:
        args = core.controls_args(change)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    ok, output = await run_in_threadpool(core.command, HARNESS, args, 90)
    if not ok:
        return {"ok": False, "error": output}
    _tick_now()
    return await get_controls()


@router.post("/switch/{button}")
async def switch(button: str):
    try:
        args = core.switch_args(button)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    ok, output = await run_in_threadpool(core.command, HARNESS, args, 180)
    if not ok:
        return {"ok": False, "error": output}
    _tick_now()
    return {"ok": True, "output": output}


_picker = {}   # (project, what) -> (time, rows): the tracker lists change slowly, the picker opens often


@router.get("/tracker/{project}/{what}")
async def tracker_list(project: str, what: str, fresh: bool = False):
    import time
    try:
        args = core.tracker_args(project, what)
    except ValueError as error:
        return {"ok": False, "items": [], "error": str(error)}
    hit = _picker.get((project, what))
    if hit and not fresh and time.time() - hit[0] < 300:
        return {"ok": True, "items": hit[1]}
    ok, data = await run_in_threadpool(core.query, HARNESS, *args, timeout=90)
    if not ok:
        return {"ok": False, "items": [], "error": data}
    _picker[(project, what)] = (time.time(), data)
    return {"ok": True, "items": data}


@router.get("/history/{kind}/{project}/{ref}")
async def history(kind: str, project: str, ref: str, after: str = None, limit: int = None, question: str = None):
    try:
        args = core.history_args(kind, project, ref, after, limit, question)
    except ValueError as error:
        return {"ok": False, "error": "bad_request", "detail": str(error)}
    ok, data = await run_in_threadpool(core.query, HARNESS, *args, timeout=60)
    return data if ok else {"ok": False, "error": data}


@router.get("/discussion/{kind}/{project}/{ref}")
async def discussion(kind: str, project: str, ref: str):
    try:
        args = core.discussion_args(kind, project, ref)
    except ValueError as error:
        return {"ok": False, "error": "bad_request", "detail": str(error)}
    ok, data = await run_in_threadpool(core.query, HARNESS, *args, timeout=60)
    return data if ok else {"ok": False, "error": data}


@router.get("/mode")
async def mode():
    ok, data = await run_in_threadpool(core.query, HARNESS, "mode", "show")
    return {"ok": ok, **(data if ok else {"error": data})}


@router.post("/mode")
async def set_mode(form: dict = Body(...)):
    try:
        args = core.mode_args(form)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    ok, output = await run_in_threadpool(core.command, HARNESS, args)
    if not ok:
        return {"ok": False, "error": output}
    _tick_now()
    return await mode()


@router.get("/limits")
async def limits_status():
    return dict(limits.snapshot(), harness=HARNESS)


@router.post("/limits/refresh")
async def limits_refresh():
    return dict(limits.snapshot(force=True), harness=HARNESS)


@router.get("/page")
async def page():
    """Where the engine serves its page on this machine; the token goes in the fragment, which is never sent anywhere."""
    try:
        loaded = await run_in_threadpool(settings.load)
        token = await run_in_threadpool(engine_api.token, loaded)
    except (settings.SettingsError, OSError) as error:
        return {"url": None, "error": str(error)}
    return {"url": f"http://127.0.0.1:{loaded.value('api.port')}/#auth={token}"}
