import asyncio
import time

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.core.events import sse
from app.core.logging import redact
from app.models.schemas import KeepaliveRequest, LogStream, ReconnectRequest, StartRequest, StopRequest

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


@router.post("/session/start", status_code=202)
async def start(request: Request, payload: StartRequest):
    return await request.app.state.manager.start(payload)


@router.post("/session/cancel", status_code=202)
async def cancel(request: Request):
    return await request.app.state.manager.cancel()


@router.post("/session/stop", status_code=202)
async def stop(request: Request, payload: StopRequest | None = None):
    payload = payload or StopRequest()
    return await request.app.state.manager.stop(force=payload.force, flush=payload.flush_outputs)


@router.post("/session/keepalive")
async def keepalive(request: Request, payload: KeepaliveRequest | None = None):
    return await request.app.state.manager.keepalive(payload.extend_seconds if payload else 0)


@router.post("/session/reconnect", status_code=202)
async def reconnect(request: Request, payload: ReconnectRequest | None = None):
    return await request.app.state.manager.reconnect(payload.force if payload else False)


@router.get("/logs")
async def logs(request: Request, stream: LogStream = "control", offset: int = Query(0, ge=0),
               limit: int = Query(32768, ge=1, le=32768)):
    state = request.app.state
    if stream == "control":
        return state.logs.read(offset, limit)
    agent = state.manager.agent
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
