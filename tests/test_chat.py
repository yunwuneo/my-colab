"""Exercise text chat through the authenticated API with offline llama-server stand-ins."""
import asyncio
import json
import sqlite3
import threading
import time
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from app.models.schemas import ChatGenerateRequest, LifecycleState, TunnelState
from app.services import chat_service
from app.services.watchdog_ctrl import WatchdogController
from conftest import CSRF, PASSWORD

pytestmark = pytest.mark.anyio
CHAT = "/_colab/api/chat"
PRESET = "qwen3-8b-abliterated"


@pytest.fixture
def text_slot(manager):
    slot = manager.slots["text"]
    run_id = str(uuid4())
    slot.run_id = run_id
    slot.session = {"id": run_id, "name": "offline-text", "preset_id": PRESET, "driver": "llama_cpp",
                    "gpu": "T4", "high_mem": False, "state": LifecycleState.READY, "created_at": time.time(),
                    "idle_seconds": 600, "ttl_seconds": 3600}
    slot._record_endpoint("offline-text")
    slot._mark_vm_armed("offline-text")
    slot.transition(run_id, LifecycleState.READY)
    slot.tunnel.service_port = 8123
    slot.tunnel.set_state(TunnelState.CONNECTED)
    return slot


async def mock_upstream(application, handler):
    service = application.state.chat
    await service.client.aclose()
    service.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


def upstream_data(packet):
    return f"data: {json.dumps(packet)}\n\n"


def upstream_delta(reasoning=None, content=None):
    return upstream_data({"choices": [{"delta": {"reasoning_content": reasoning, "content": content}}]})


def events(response):
    assert response.status_code == 200, response.text
    return [(kind.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
            for kind, data in (event.splitlines() for event in response.text.strip().split("\n\n"))]


async def next_event(lines):
    async with asyncio.timeout(3):
        name = (await anext(lines)).removeprefix("event: ")
        data = json.loads((await anext(lines)).removeprefix("data: "))
        assert await anext(lines) == ""
        return name, data


async def test_chat_crud_branching_and_offline_export(logged_in, application, text_slot):
    client = logged_in
    calls = []
    literal = "```html\n<think>visible</think>\n```"

    def complete(request):
        assert request.url == "http://127.0.0.1:8123/v1/chat/completions"
        calls.append(json.loads(request.content))
        data = ": heartbeat\n\n" + upstream_delta("scratch ```pad```", literal) + upstream_data({
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20,
                      "completion_tokens_details": {"reasoning_tokens": 3}},
            "timings": {"prompt_ms": 22, "predicted_ms": 50, "prompt_per_second": 54.5, "predicted_per_second": 27.5},
        }) + "data: [DONE]\n\n"
        return httpx.Response(200, text=data)

    await mock_upstream(application, complete)
    response = await client.post(f"{CHAT}/conversations")
    assert response.status_code == 201
    assert response.json()["title"] == "新对话"
    assert not response.json()["title_locked"]
    base = f"{CHAT}/conversations/{response.json()['id']}"
    response = await client.patch(base, json={"title": "暂定", "title_locked": False, "enable_thinking": True,
                                              "preset_id": PRESET, "system_prompt": "A ```system``` prompt",
                                              "sampling": {"temperature": .6, "top_k": 12}})
    assert response.json()["sampling"] == {"temperature": .6, "top_k": 12}
    status = (await client.get(f"{CHAT}/status")).json()
    assert status["service_ready"] and status["preset_id"] == PRESET and status["gpu"] == "T4"

    content = "  前缀\n\t" + "界" * 60
    response = await client.post(f"{base}/messages", json={"content": content, "system_prompt_override": "",
                                                          "enable_thinking": False,
                                                          "sampling": {"top_k": None, "temperature": 0}})
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-store"
    frames = events(response)
    assert [name for name, _ in frames] == ["meta", "reasoning", "delta", "done"]
    meta, terminal = frames[0][1], frames[-1][1]
    message = terminal["message"]
    assert meta["title"] == "前缀 " + "界" * 37 + "…"
    assert message["content"] == literal and message["reasoning_content"] == "scratch ```pad```"
    assert message["status"] == "completed" and message["finish_reason"] == "stop"
    assert (message["prompt_tokens"], message["completion_tokens"], message["total_tokens"],
            message["reasoning_tokens"], message["tokens_per_second"]) == (12, 8, 20, 3, 27.5)
    assert calls[-1]["messages"] == [{"role": "user", "content": content}]
    assert calls[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert calls[-1]["temperature"] == 0 and calls[-1]["top_k"] == 12 and calls[-1]["cache_prompt"]
    assert calls[-1]["stream"] and calls[-1]["stream_options"] == {"include_usage": True}

    conv_id = meta["conversation_id"]
    application.state.repo.create_message(conv_id, {"role": "assistant", "status": "error", "content": ""})
    response = await client.post(f"{base}/messages", json={"content": "Another turn"})
    assert events(response)[-1][0] == "done"
    assert calls[-1]["messages"] == [
        {"role": "system", "content": "A ```system``` prompt"}, {"role": "user", "content": content},
        {"role": "assistant", "content": literal}, {"role": "user", "content": "Another turn"},
    ]
    assert calls[-1]["temperature"] == .6 and calls[-1]["chat_template_kwargs"]["enable_thinking"] is True

    original = (await client.get(base)).json()
    page = (await client.get(base, params={"limit": 2})).json()
    assert page["has_more"] and [row["seq"] for row in page["messages"]] == [4, 5]
    page = (await client.get(base, params={"limit": 2, "before_seq": 4})).json()
    assert page["has_more"] and [row["seq"] for row in page["messages"]] == [2, 3]
    old_reply, user = meta["message_id"], meta["user_message_id"]
    text_slot.tunnel.set_state(TunnelState.RECONNECTING)
    for url, data in [(f"{base}/messages/{old_reply}/regenerate", {}), (f"{base}/messages/{user}/edit", {"content": "changed"})]:
        response = await client.post(url, json=data)
        assert response.status_code == 503
        assert response.json() == {"error": "text_runtime_not_ready"} and response.headers["retry-after"] == "5"
    assert (await client.get(base)).json() == original

    text_slot.tunnel.set_state(TunnelState.CONNECTED)
    frames = events(await client.post(f"{base}/messages/{old_reply}/regenerate"))
    assert frames[-1][1]["message"]["seq"] == 2 and frames[0][1]["message_id"] != old_reply
    assert frames[0][1]["user_message_id"] == user
    assert len((await client.get(base)).json()["messages"]) == 2
    frames = events(await client.post(f"{base}/messages/{user}/edit", json={"content": "Edited  first\n turn"}))
    assert frames[0][1]["title"] == "Edited first turn"
    saved = (await client.get(base)).json()
    assert [row["id"] for row in saved["messages"]] == [user, frames[0][1]["message_id"]]
    assert saved["conversation"]["total_tokens"] == 20 and saved["active_generation"] is None

    assert (await client.patch(base, json={"title": "自定义", "pinned": True, "archived": True})).json()["title_locked"]
    assert (await client.get(f"{CHAT}/conversations")).json()["total"] == 0
    listing = (await client.get(f"{CHAT}/conversations", params={"q": "FIRST", "archived": "all"})).json()
    assert listing["total"] == 1 and listing["items"][0]["last_message_preview"] == literal

    text_slot.tunnel.set_state(TunnelState.DISCONNECTED)
    for fmt, media in [("json", "application/json"), ("md", "text/markdown; charset=utf-8")]:
        response = await client.get(f"{base}/export", params={"format": fmt, "include_reasoning": 1})
        assert response.headers["content-type"] == media
        assert response.headers["content-disposition"] == f'attachment; filename="conversation.{fmt}"'
        assert response.headers["x-content-type-options"] == "nosniff" and response.headers["cache-control"] == "no-store"
        if fmt == "md":
            assert "## User" in response.text and "## Assistant" in response.text
            assert "````\nA ```system``` prompt\n````" in response.text
            assert "<details><summary>思考过程</summary>" in response.text and "27.5 tok/s" in response.text
        else:
            assert response.json()["schema_version"] == 1 and response.json()["messages"][1]["reasoning_content"]
    response = await client.get(f"{base}/export", params={"format": "json"})
    assert all("reasoning_content" not in row for row in response.json()["messages"])
    response = await client.get(f"{base}/export", params={"format": "md", "include_reasoning": 0})
    assert "思考过程" not in response.text and "scratch" not in response.text
    assert literal in response.text
    assert (await client.delete(f"{base}/messages/{user}?truncate_after=1")).status_code == 200
    assert (await client.get(base)).json()["messages"] == []
    assert (await client.delete(base)).status_code == 200
    assert (await client.get(base)).status_code == 404


async def test_markdown_export_closes_an_interrupted_message_fence(logged_in, application):
    conv = (await logged_in.post(f"{CHAT}/conversations", json={"title": "Interrupted export"})).json()["id"]
    repo = application.state.repo
    body = "````python\n```\npartial code"
    repo.create_message(conv, {"role": "assistant", "status": "stopped", "content": body,
                               "reasoning_content": "```scratch```", "total_tokens": 7})
    repo.create_message(conv, {"role": "user", "content": "Follow-up after stop"})
    base = f"{CHAT}/conversations/{conv}/export"
    response = await logged_in.get(base, params={"format": "md", "include_reasoning": 1})
    assert response.status_code == 200
    assert "````\n```scratch```\n````" in response.text
    assert f"{body}\n````\n\n7 total tokens\n\n## User\n\nFollow-up after stop" in response.text
    raw = await logged_in.get(base, params={"format": "json"})
    assert raw.json()["messages"][0]["content"] == body


async def test_chat_disconnect_and_stop_close_the_loopback_connection(logged_in, application, text_slot, app_server,
                                                               monkeypatch):
    monkeypatch.setattr(chat_service, "PING_SECONDS", 0.05)
    monkeypatch.setattr(chat_service, "CHECKPOINT_SECONDS", 0.05)
    upstream = FastAPI()
    released = asyncio.Queue()

    @upstream.post("/v1/chat/completions")
    async def sustain():
        async def stream():
            try:
                yield upstream_delta("part of reasoning", "part of reply")
                await asyncio.Event().wait()
            finally:
                released.put_nowait(True)

        return StreamingResponse(stream(), media_type="text/event-stream")

    async with app_server(upstream) as upstream_port, app_server(application) as downstream_port:
        text_slot.tunnel.service_port = upstream_port
        origin = f"http://127.0.0.1:{downstream_port}"
        async with httpx.AsyncClient(base_url=origin, trust_env=False, headers={"Origin": origin, **CSRF}) as wire:
            assert (await wire.post("/_colab/api/auth/login", json={"password": PASSWORD})).status_code == 200
            conv = (await wire.post(f"{CHAT}/conversations")).json()["id"]
            other = (await wire.post(f"{CHAT}/conversations", json={"title": "locked"})).json()
            assert other["title_locked"]
            base = f"{CHAT}/conversations/{conv}"
            for reason in ("cancelled", "client_disconnected", "runtime_stopped"):
                async with wire.stream("POST", f"{base}/messages", json={"content": reason}) as response:
                    assert response.status_code == 200
                    lines = response.aiter_lines()
                    name, meta = await next_event(lines)
                    assert name == "meta"
                    assert (await next_event(lines))[0] == "reasoning"
                    assert (await next_event(lines))[0] == "delta"
                    assert (await next_event(lines))[0] == "ping"
                    async with asyncio.timeout(3):
                        while application.state.repo.get_message(meta["message_id"])["content"] != "part of reply":
                            await asyncio.sleep(.01)
                    status = (await logged_in.get(f"{CHAT}/status")).json()["active_generation"]
                    assert status["message_id"] == meta["message_id"]
                    watchdog = WatchdogController(application.state.manager, application.state.logs,
                                                  application.state.chat)
                    try:
                        await watchdog.tick_slot(text_slot)
                        assert text_slot.state == LifecycleState.BUSY
                        assert text_slot.metrics["active_conversation_id"] == conv
                    finally:
                        await watchdog.close()
                    expected = {"detail": "generation_in_progress", "conversation_id": conv,
                                "message_id": meta["message_id"]}
                    conflict = await logged_in.post(f"{CHAT}/conversations/{other['id']}/messages", json={"content": "blocked"})
                    assert conflict.status_code == 409 and conflict.json() == expected
                    conflict = await logged_in.post(f"{base}/messages/{meta['user_message_id']}/edit",
                                                    json={"content": "changed"})
                    assert conflict.status_code == 409 and conflict.json() == expected
                    conflict = await logged_in.post(f"{base}/messages/{meta['message_id']}/regenerate", json={})
                    assert conflict.status_code == 409 and conflict.json() == expected
                    for path in (base, f"{base}/messages/{meta['user_message_id']}?truncate_after=1"):
                        conflict = await logged_in.delete(path)
                        assert conflict.status_code == 409 and conflict.json() == expected
                    batch = await logged_in.post(f"{CHAT}/conversations/batch-delete", json={"ids": [conv, "missing"]})
                    assert batch.json() == {"busy": [conv], "deleted": [], "missing": ["missing"]}
                    if reason == "cancelled":
                        stopped = (await logged_in.post(f"{base}/stop")).json()
                        assert stopped == {"stopped": True, "message_id": meta["message_id"]}
                    elif reason == "runtime_stopped":
                        await text_slot.pre_cleanup_hook()
                    if reason != "client_disconnected":
                        while True:
                            name, terminal = await next_event(lines)
                            if name != "ping":
                                break
                        assert name == "done" and terminal["finish_reason"] == reason

                assert await asyncio.wait_for(released.get(), 2)
                async with asyncio.timeout(3):
                    while application.state.chat.has_active_generation():
                        await asyncio.sleep(.01)
                row = application.state.repo.get_message(meta["message_id"])
                assert (row["status"], row["finish_reason"], row["content"], row["reasoning_content"]) == (
                    "stopped", reason, "part of reply", "part of reasoning",
                )
                assert row["completed_at"] is not None
                assert (await logged_in.post(f"{base}/stop")).json() == {"stopped": False, "message_id": None}


@pytest.mark.parametrize(("upstream_status", "data", "expected"), [
    (400, '{"error":{"type":"exceed_context_size_error","message":"test private upstream error"}}', "context_length_exceeded"),
    (503, '{"error":{"message":"test private upstream error"}}', "model_loading_or_busy"),
    (504, '{"error":{"message":"test private upstream error"}}', "generation_timeout"),
    (200, upstream_delta(content="partial"), "upstream_disconnected"),
    (500, '{"error":{"message":"test private upstream error"}}', "generation_failed"),
])
async def test_chat_errors_are_persisted_without_raw_upstream_error(logged_in, application, text_slot, caplog,
                                                                   upstream_status, data, expected):
    await mock_upstream(application, lambda _request: httpx.Response(upstream_status, text=data))
    conv = (await logged_in.post(f"{CHAT}/conversations")).json()["id"]
    result = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages", json={"content": "test private prompt"}))
    name, terminal = result[-1]
    assert name == "error" and terminal["error_code"] == expected
    assert terminal["message"]["status"] == "error" and terminal["message"]["completed_at"] is not None
    assert terminal["message"]["content"] == ("partial" if upstream_status == 200 else "")
    assert "test private" not in caplog.text and "test private" not in json.dumps(terminal)


async def test_chat_read_timeout_preserves_partial_text(logged_in, application, text_slot):
    class InterruptedResponse(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield upstream_delta(content="read before timeout").encode()
            raise httpx.ReadTimeout("mock idle timeout")

    await mock_upstream(application, lambda _request: httpx.Response(200, stream=InterruptedResponse()))
    conv = (await logged_in.post(f"{CHAT}/conversations")).json()["id"]
    result = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages", json={"content": "prompt"}))
    event, terminal = result[-1]
    assert event == "error" and terminal["error_code"] == "generation_timeout"
    assert terminal["message"]["content"] == "read before timeout"


async def test_chat_limits_and_startup_recovery(logged_in, application, text_slot):
    client = logged_in
    response = await client.post(f"{CHAT}/conversations", headers={"Content-Length": "1048577"}, content=b"{}")
    assert response.status_code == 413

    async def oversized():
        yield b"x" * (1024 * 1024)
        yield b"x"

    response = await client.post(f"{CHAT}/conversations", content=oversized())
    assert response.status_code == 413
    conv = (await client.post(f"{CHAT}/conversations")).json()["id"]
    base = f"{CHAT}/conversations/{conv}"
    for invalid in (" \n\t ", "x" * 200_001):
        assert (await client.post(f"{base}/messages", json={"content": invalid})).status_code == 422
    assert (await client.get(base)).json()["messages"] == []
    data = upstream_delta(reasoning="r" * 400_000, content="a" * 112_001) + "data: [DONE]\n\n"
    await mock_upstream(application, lambda _request: httpx.Response(200, text=data))
    _, terminal = events(await client.post(f"{base}/messages", json={"content": "界" * 200_000}))[-1]
    assert terminal["finish_reason"] == "length_limit" and terminal["status"] == "stopped"
    row = terminal["message"]
    assert len(row["reasoning_content"]) == 400_000 and len(row["content"]) == 112_000

    repo = application.state.repo
    _, interrupted = repo.prepare_generation(conv)
    repo.update_message(interrupted["id"], {"content": "checkpointed", "reasoning_content": "partial reasoning",
                                           "total_tokens": 7})
    # Simulate aggregates left stale by a server exit and verify the restart repairs them.
    with repo.db.connection() as db:
        db.execute("UPDATE chat_conversations SET total_tokens = 999, message_count = 0, last_message_at = NULL "
                   "WHERE id = ?", (conv,))
    await application.state.chat.startup()
    detail = (await client.get(base)).json()
    row = detail["messages"][-1]
    assert (row["status"], row["finish_reason"], row["error_code"], row["content"]) == (
        "stopped", "interrupted", "server_restarted", "checkpointed",
    )
    assert row["reasoning_content"] == "partial reasoning"
    assert row["completed_at"] is not None
    assert detail["conversation"]["total_tokens"] == 7 and detail["conversation"]["message_count"] == 3
    assert detail["conversation"]["last_message_at"] == row["created_at"]
    await application.state.chat.startup()
    assert (await client.get(base)).json() == detail


async def test_chat_abort_deadline_does_not_cancel_persistence(logged_in, application, text_slot, monkeypatch):
    service, repo = application.state.chat, application.state.repo
    conv = (await logged_in.post(f"{CHAT}/conversations")).json()["id"]
    saving, release = threading.Event(), threading.Event()
    original = repo.update_message

    def slow_write(*args, **kwargs):
        saving.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, "update_message", slow_write)
    active = await service.start_generation(conv, ChatGenerateRequest(content="prompt"), action="send")
    try:
        async with asyncio.timeout(0.5):
            await service.abort_active(reason="server_shutdown", timeout=0.02)
        assert saving.is_set() and not active.finalizer.done()
        assert active.upstream_task.cancelled()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.shield(active.finalizer), 2)
    assert not service.has_active_generation()
    assert repo.get_message(active.message_id)["finish_reason"] == "server_shutdown"


async def test_chat_finalize_retries_operational_error_and_succeeds(logged_in, application, text_slot, monkeypatch):
    repo = application.state.repo
    original_update = repo.update_message
    attempts = 0
    delays = []
    real_sleep = asyncio.sleep

    def flaky_update(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise sqlite3.OperationalError("database is locked")
        return original_update(*args, **kwargs)

    async def record_sleep(delay):
        if delay in chat_service.FINALIZE_RETRY_DELAYS:
            delays.append(delay)
            await real_sleep(0)
        else:
            await real_sleep(delay)

    monkeypatch.setattr(repo, "update_message", flaky_update)
    monkeypatch.setattr(chat_service.asyncio, "sleep", record_sleep)
    payload = upstream_delta(content="saved on retry") + upstream_data({
        "choices": [{"delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }) + "data: [DONE]\n\n"
    await mock_upstream(application, lambda _request: httpx.Response(200, text=payload))

    conv = (await logged_in.post(f"{CHAT}/conversations")).json()["id"]
    frames = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages", json={"content": "hello"}))
    name, terminal = frames[-1]
    assert name == "done"
    assert terminal["status"] == "completed"
    assert terminal["message"]["content"] == "saved on retry"
    assert attempts == 4
    assert delays == [0.05, 0.15, 0.35]
    detail = (await logged_in.get(f"{CHAT}/conversations/{conv}")).json()
    assert detail["conversation"]["total_tokens"] == 7 and detail["conversation"]["message_count"] == 2


async def test_chat_finalize_total_failure_recovers_orphaned_streaming_on_next_operations(
        logged_in, application, text_slot, monkeypatch):
    repo = application.state.repo
    service = application.state.chat
    original_update = repo.update_message
    monkeypatch.setattr(chat_service, "FINALIZE_RETRY_DELAYS", (0.0, 0.0, 0.0))
    ok_payload = upstream_delta(content="recovered reply") + upstream_data({
        "choices": [{"delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    }) + "data: [DONE]\n\n"
    await mock_upstream(application, lambda _request: httpx.Response(200, text=ok_payload))

    async def create_stranded():
        conv = (await logged_in.post(f"{CHAT}/conversations")).json()["id"]
        calls = 0

        def always_locked(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(repo, "update_message", always_locked)
        frames = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages", json={"content": "first"}))
        meta, (kind, terminal) = frames[0][1], frames[-1]
        assert kind == "error" and terminal["error_code"] == "generation_failed" and terminal["message"] is None
        assert calls == 4
        assert not service.has_active_generation()
        assert repo.get_message(meta["message_id"])["status"] == "streaming"
        monkeypatch.setattr(repo, "update_message", original_update)
        return conv, meta["user_message_id"], meta["message_id"]

    # 1. Next send recovers stranded streaming row & recomputes aggregates without 500.
    conv, _user_id, stranded_id = await create_stranded()
    with repo.db.connection() as db:
        db.execute("UPDATE chat_messages SET total_tokens = 11 WHERE id = ?", (stranded_id,))
        db.execute("UPDATE chat_conversations SET message_count = 0, total_tokens = 999 WHERE id = ?", (conv,))
    frames = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages", json={"content": "second"}))
    assert frames[-1][0] == "done"
    stranded = repo.get_message(stranded_id)
    assert (stranded["status"], stranded["finish_reason"], stranded["error_code"]) == (
        "stopped", "interrupted", "persistence_failed",
    )
    assert stranded["completed_at"] is not None
    summary = (await logged_in.get(f"{CHAT}/conversations/{conv}")).json()["conversation"]
    assert summary["message_count"] == 4 and summary["total_tokens"] == 16

    # 2. Edit recovers and replaces branch.
    conv, user_id, _stranded_id = await create_stranded()
    frames = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages/{user_id}/edit",
                                         json={"content": "edited"}))
    assert frames[-1][0] == "done" and frames[-1][1]["message"]["content"] == "recovered reply"

    # 3. Regenerate recovers and replaces stranded assistant message.
    conv, _user_id, stranded_id = await create_stranded()
    frames = events(await logged_in.post(f"{CHAT}/conversations/{conv}/messages/{stranded_id}/regenerate", json={}))
    assert frames[-1][0] == "done" and frames[-1][1]["message"]["content"] == "recovered reply"

    # 4. Delete message recovers remaining stranded row; delete conversation succeeds.
    conv, user_id, stranded_id = await create_stranded()
    assert (await logged_in.delete(f"{CHAT}/conversations/{conv}/messages/{user_id}")).status_code == 200
    stranded = repo.get_message(stranded_id)
    assert (stranded["status"], stranded["finish_reason"], stranded["error_code"]) == (
        "stopped", "interrupted", "persistence_failed",
    )
    conv2, _u2, _s2 = await create_stranded()
    assert (await logged_in.delete(f"{CHAT}/conversations/{conv2}")).status_code == 200
    assert (await logged_in.get(f"{CHAT}/conversations/{conv2}")).status_code == 404


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_chat_silent_stream_disconnect_aborts_immediately_across_asgi_versions(
        logged_in, application, text_slot, app_server, spec_version):
    assert chat_service.PING_SECONDS == 15
    upstream = FastAPI()
    upstream_connected = asyncio.Event()
    upstream_released = asyncio.Event()

    @upstream.post("/v1/chat/completions")
    async def silent_stream():
        async def stream():
            upstream_connected.set()
            try:
                await asyncio.Event().wait()
                yield ""
            finally:
                upstream_released.set()

        return StreamingResponse(stream(), media_type="text/event-stream")

    async with app_server(upstream) as upstream_port:
        text_slot.tunnel.service_port = upstream_port
        conv = (await logged_in.post(f"{CHAT}/conversations")).json()["id"]
        cookie_val = logged_in.cookies["my_colab_session"]
        body = json.dumps({"content": "stay silent"}).encode()
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "http.request", "body": body, "more_body": False})
        meta_sent = asyncio.Event()
        meta_payload = {}

        async def receive():
            return await incoming.get()

        async def send(message):
            if message["type"] == "http.response.body":
                text = message.get("body", b"").decode(errors="ignore")
                if "event: meta\n" in text:
                    for line in text.splitlines():
                        if line.startswith("data: "):
                            meta_payload.update(json.loads(line[6:]))
                    meta_sent.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec_version},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": f"{CHAT}/conversations/{conv}/messages",
            "raw_path": f"{CHAT}/conversations/{conv}/messages".encode(),
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"origin", b"http://testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"x-requested-with", b"my-colab"),
                (b"cookie", f"my_colab_session={cookie_val}".encode()),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }

        call_task = asyncio.create_task(application(scope, receive, send))
        try:
            await asyncio.wait_for(meta_sent.wait(), 3)
            await asyncio.wait_for(upstream_connected.wait(), 3)
            assert application.state.chat.has_active_generation()

            started_at = time.monotonic()
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(upstream_released.wait(), 1.0)
            await asyncio.wait_for(call_task, 1.0)
            elapsed = time.monotonic() - started_at
            assert elapsed < 1.0
        finally:
            if not call_task.done():
                call_task.cancel()
                await asyncio.gather(call_task, return_exceptions=True)

        assert not application.state.chat.has_active_generation()
        row = application.state.repo.get_message(meta_payload["message_id"])
        assert row["status"] == "stopped" and row["finish_reason"] == "client_disconnected"
