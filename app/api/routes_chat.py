"""Authenticated text chat routes and POST streaming responses."""
import asyncio
from typing import Literal

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect

from app.models.schemas import (
    BatchDelete, ChatConversationCreate, ChatConversationUpdate, ChatEditRequest,
    ChatGenerateRequest, ChatRegenerateRequest,
)
from app.services.chat_service import GenerationInProgress

MAX_BODY = 1024 * 1024


async def bounded_request(request):
    size = request.headers.get("content-length")
    if size is not None:
        if not size.isascii() or not size.isdecimal():
            raise HTTPException(400, "invalid_content_length")
        # Comparing digits also handles declared lengths too large to parse as integers.
        digits = size.lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY)) or int(digits) > MAX_BODY:
            raise HTTPException(413, "request_body_too_large")

    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                raise HTTPException(413, "request_body_too_large")
            body.extend(chunk)
    except ClientDisconnect:
        raise HTTPException(400, "client_disconnected") from None

    # FastAPI can parse the bounded body normally, and the SSE response still receives disconnect events.
    buffered = bytes(body)

    async def receive():
        nonlocal buffered
        if buffered is not None:
            message = {"type": "http.request", "body": buffered, "more_body": False}
            buffered = None
            return message
        return await request.receive()

    return Request(request.scope, receive=receive)


class ChatRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request):
            if request.method in {"POST", "PATCH", "DELETE"}:
                request = await bounded_request(request)
            try:
                return await handle(request)
            except GenerationInProgress as exc:
                return JSONResponse(exc.detail, status_code=exc.status_code)

        return route


class ChatStreamResponse(StreamingResponse):
    def __init__(self, request, chat, active):
        self.chat = chat
        self.active = active
        super().__init__(chat.stream(request, active, check_disconnect=False), media_type="text/event-stream",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def listen_for_disconnect(self, receive):
        try:
            await super().listen_for_disconnect(receive)
        except (OSError, ClientDisconnect):
            pass

    async def _stream_with_disconnect(self, receive, send):
        # Watch receive() concurrently on both ASGI 2.3 and 2.4 so silent upstream streams cancel immediately.
        stream_task = asyncio.create_task(self.stream_response(send))
        disconnect_task = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, pending = await asyncio.wait(
                {stream_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_task in done and stream_task not in done:
                self.chat.cancel_for_disconnect(self.active)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if stream_task in done:
                try:
                    stream_task.result()
                except OSError:
                    raise ClientDisconnect() from None
        except asyncio.CancelledError:
            stream_task.cancel()
            disconnect_task.cancel()
            await asyncio.gather(stream_task, disconnect_task, return_exceptions=True)
            raise

    async def __call__(self, scope, receive, send):
        try:
            await self._stream_with_disconnect(receive, send)
            if self.background is not None:
                await self.background()
        except ClientDisconnect:
            pass
        finally:
            # A failed ASGI send or early disconnect can leave the iterator suspended immediately after a yield.
            with CancelScope(shield=True):
                await self.body_iterator.aclose()
                await self.chat.disconnect(self.active)


router = APIRouter(prefix="/_colab/api/chat", route_class=ChatRoute)


@router.get("/status")
async def status(request: Request):
    return request.app.state.chat.status()


@router.get("/conversations")
async def conversations(request: Request, q: str | None = Query(None, max_length=200),
                        archived: Literal["0", "1", "all"] = "0",
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return request.app.state.chat.list_conversations(
        query=q, archived=None if archived == "all" else archived == "1", limit=limit, offset=offset,
    )


@router.post("/conversations", status_code=201)
async def create(request: Request, payload: ChatConversationCreate | None = None):
    return request.app.state.chat.create_conversation(payload or ChatConversationCreate())


@router.post("/conversations/batch-delete")
async def batch_delete(request: Request, payload: BatchDelete):
    return await request.app.state.chat.batch_delete(payload.ids)


@router.get("/conversations/{conv_id}")
async def detail(request: Request, conv_id: str, limit: int = Query(500, ge=1),
                 before_seq: int | None = Query(None, ge=1)):
    return request.app.state.chat.get_conversation(conv_id, limit=limit, before_seq=before_seq)


@router.patch("/conversations/{conv_id}")
async def update(request: Request, conv_id: str, payload: ChatConversationUpdate):
    return request.app.state.chat.update_conversation(conv_id, payload)


@router.delete("/conversations/{conv_id}")
async def delete(request: Request, conv_id: str):
    return await request.app.state.chat.delete_conversation(conv_id)


@router.post("/conversations/{conv_id}/messages")
async def send(request: Request, conv_id: str, payload: ChatGenerateRequest):
    chat = request.app.state.chat
    active = await chat.start_generation(conv_id, payload, action="send")
    return ChatStreamResponse(request, chat, active)


@router.post("/conversations/{conv_id}/messages/{msg_id}/regenerate")
async def regenerate(request: Request, conv_id: str, msg_id: str, payload: ChatRegenerateRequest | None = None):
    chat = request.app.state.chat
    active = await chat.start_generation(conv_id, payload or ChatRegenerateRequest(), action="regenerate", msg_id=msg_id)
    return ChatStreamResponse(request, chat, active)


@router.post("/conversations/{conv_id}/messages/{msg_id}/edit")
async def edit(request: Request, conv_id: str, msg_id: str, payload: ChatEditRequest):
    chat = request.app.state.chat
    active = await chat.start_generation(conv_id, payload, action="edit", msg_id=msg_id)
    return ChatStreamResponse(request, chat, active)


@router.delete("/conversations/{conv_id}/messages/{msg_id}")
async def delete_message(request: Request, conv_id: str, msg_id: str, truncate_after: Literal["0", "1"] = "0"):
    return await request.app.state.chat.delete_message(conv_id, msg_id, truncate_after=truncate_after == "1")


@router.post("/conversations/{conv_id}/stop")
async def stop(request: Request, conv_id: str):
    return await request.app.state.chat.stop(conv_id)


@router.get("/conversations/{conv_id}/export")
async def export(request: Request, conv_id: str, format: Literal["md", "json"] = "md",
                 include_reasoning: Literal["0", "1"] = "0"):
    filename, data = request.app.state.chat.export_conversation(conv_id, format, include_reasoning == "1")
    return Response(data, media_type="text/markdown" if format == "md" else "application/json",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
