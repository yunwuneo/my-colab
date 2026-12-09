import asyncio
import time
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.events import sse
from app.core.logging import redact
from app.drivers.registry import DRIVERS, SLOT_DEFAULT_DRIVER
from app.models.schemas import (
    KeepaliveRequest, LogStream, ModelDownloadCreate, ReconnectRequest, SlotName, StartRequest, StopRequest,
)

router = APIRouter(prefix="/_colab/api")


@router.get("/status")
async def status(request: Request):
    return request.app.state.manager.snapshot()


@router.get("/events")
async def events(request: Request):
    state = request.app.state

    async def stream():
        async with state.events.subscribe() as queue:
            yield sse("snapshot", state.manager.snapshot())
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), 15)
                except TimeoutError:
                    yield sse("ping", {"server_ts": time.time()})
                    continue
                if item is None:
                    return
                yield sse(*item)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def selected_slot(path_slot, body_slot=None):
    if path_slot is not None and body_slot not in (None, path_slot):
        raise HTTPException(422, "slot_mismatch")
    return path_slot or body_slot or "image"


@router.post("/session/start", status_code=202)
@router.post("/slots/{slot}/start", status_code=202)
async def start(request: Request, payload: StartRequest, slot: SlotName | None = None):
    return await request.app.state.manager.start(payload, slot=slot)


@router.post("/session/cancel", status_code=202)
@router.post("/slots/{slot}/cancel", status_code=202)
async def cancel(request: Request, slot: SlotName = "image"):
    return await request.app.state.manager.cancel(slot=slot)


@router.post("/session/stop", status_code=202)
@router.post("/slots/{slot}/stop", status_code=202)
async def stop(request: Request, payload: StopRequest | None = None, slot: SlotName | None = None):
    payload = payload or StopRequest()
    return await request.app.state.manager.stop(force=payload.force, flush=payload.flush_outputs,
                                                slot=selected_slot(slot, payload.slot))


@router.post("/session/keepalive")
@router.post("/slots/{slot}/keepalive")
async def keepalive(request: Request, payload: KeepaliveRequest | None = None, slot: SlotName | None = None):
    payload = payload or KeepaliveRequest()
    return await request.app.state.manager.keepalive(payload.extend_seconds, slot=selected_slot(slot, payload.slot))


@router.post("/session/reconnect", status_code=202)
@router.post("/slots/{slot}/reconnect", status_code=202)
async def reconnect(request: Request, payload: ReconnectRequest | None = None, slot: SlotName | None = None):
    payload = payload or ReconnectRequest()
    return await request.app.state.manager.reconnect(payload.force, slot=selected_slot(slot, payload.slot))


@router.get("/session/downloads")
async def list_downloads(request: Request):
    return await request.app.state.manager.list_model_downloads()


@router.post("/session/downloads", status_code=202)
async def create_download(request: Request, payload: ModelDownloadCreate):
    return await request.app.state.manager.enqueue_model_download(payload)


@router.post("/session/downloads/{download_id}/cancel")
async def cancel_download(request: Request, download_id: UUID):
    status_code, data = await request.app.state.manager.cancel_model_download(str(download_id))
    return JSONResponse(data, status_code=status_code)


@router.get("/logs")
async def logs(request: Request, stream: LogStream = "control", offset: int = Query(0, ge=0),
               limit: int = Query(32768, ge=1, le=32768), slot: SlotName | None = None):
    state = request.app.state
    if stream == "control":
        return state.logs.read(offset, limit)
    slot = slot or ("text" if stream == "llama" else "image")
    if stream not in {"bootstrap", "watchdog", DRIVERS[SLOT_DEFAULT_DRIVER[slot]].log_stream}:
        raise HTTPException(422, "invalid_log_stream_for_slot")
    agent = state.manager.slots[slot].agent
    if agent is None:
        return {"stream": stream, "offset": 0, "next_offset": 0, "text": "", "reset": offset != 0, "eof": True}
    try:
        data = await agent.logs(stream, offset, limit)
    except (httpx.HTTPError, RuntimeError):
        raise HTTPException(503, "vm_agent_unavailable") from None
    return {**data, "text": redact(data["text"])}


@router.post("/ccu/refresh")
async def ccu(request: Request):
    return await request.app.state.manager.refresh_ccu()
