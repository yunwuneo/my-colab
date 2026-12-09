"""Offline control-plane coverage for model queues and VM protocol compatibility."""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest

from app.core.config import SESSION_COOKIE
from app.models.schemas import LifecycleState
from app.services.vm_agent_client import VMAgentClient, VMAgentError
from worker.bootstrap_comfyui import DOMAINS, SUBDIRS

from conftest import API, ORIGIN, install_session

pytestmark = pytest.mark.anyio
DOWNLOADS = f"{API}/session/downloads"
URL = "https://huggingface.co/offline/model/resolve/main/model.bin"
MODEL = {"url": URL, "path": "checkpoints/model.bin"}
DISK = {"total_bytes": 1000, "free_bytes": 750}
VM_TOKEN = "offline-vm-agent-auth"
HF_TOKEN = "hf_offline_fixture_only"


@pytest.fixture
def attach_agent(manager):
    async def attach(handler):
        install_session(manager, port=10001)
        agent = VMAgentClient(10002, VM_TOKEN)
        await agent.close()
        agent.client = httpx.AsyncClient(
            base_url="http://127.0.0.1:10002", transport=httpx.MockTransport(handler),
            headers={"X-Agent-Token": VM_TOKEN}, trust_env=False,
        )
        manager.agent = agent
        return agent

    return attach


@pytest.mark.parametrize(("method", "suffix"), [("GET", ""), ("POST", ""), ("POST", "/cancel")])
async def test_download_api_requires_login(client, method, suffix):
    path = DOWNLOADS + (f"/{uuid4()}/cancel" if suffix else "")
    response = await client.request(method, path, json=MODEL if not suffix and method == "POST" else None)
    assert response.status_code == 401


@pytest.mark.parametrize("cancel", [False, True])
async def test_download_mutations_require_csrf(logged_in, cancel):
    del logged_in.headers["X-Requested-With"]
    response = await logged_in.post(f"{DOWNLOADS}/{uuid4()}/cancel" if cancel else DOWNLOADS,
                                    json=None if cancel else MODEL)
    assert (response.status_code, response.json()) == (403, {"error": "csrf_header_required"})


async def test_download_cancel_rejects_invalid_uuid(logged_in):
    response = await logged_in.post(f"{DOWNLOADS}/not-a-uuid/cancel")
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["path", "download_id"]


@pytest.mark.parametrize("unsupported_driver", [False, True])
async def test_download_api_requires_ready_and_supported_runtime(logged_in, manager, unsupported_driver):
    install_session(manager, port=10001, state=LifecycleState.READY if unsupported_driver else LifecycleState.BOOTSTRAPPING)
    if unsupported_driver:
        manager.session["driver"] = "llama_cpp"
    expected = "downloads_unsupported_for_driver" if unsupported_driver else "runtime_not_ready"
    for method, path, data in [
        ("GET", DOWNLOADS, None), ("POST", DOWNLOADS, MODEL), ("POST", f"{DOWNLOADS}/{uuid4()}/cancel", None),
    ]:
        response = await logged_in.request(method, path, json=data)
        assert (response.status_code, response.json()) == (409, {"error": expected})


@pytest.mark.parametrize(("override", "error"), [
    ({"url": "https://huggingface.co.example.invalid/weights.bin"}, "invalid_download_url"),
    ({"url": URL + "?%74oken=synthetic"}, "url_secret_query_forbidden"),
    ({"url": URL + "?source=prefix%3A" + HF_TOKEN}, "url_secret_query_forbidden"),
    ({"path": "checkpoints/../file.bin"}, "invalid_model_path"),
    ({"path": "checkpoints/" + "模" * 84}, "invalid_model_path"),
    ({"tokens": {"HF_TOKEN": HF_TOKEN}}, "validation_error"),
])
async def test_download_api_rejects_unsafe_payload_before_vm(logged_in, attach_agent, override, error):
    def unexpected(request):
        pytest.fail(f"invalid download reached VM route {request.url.path}")

    await attach_agent(unexpected)
    response = await logged_in.post(DOWNLOADS, json=MODEL | override)
    assert response.status_code == 422
    assert response.json()["error"] == error
    assert HF_TOKEN not in response.text and "synthetic" not in response.text


@pytest.mark.parametrize(("status", "code", "expected_status", "expected_code"), [
    (400, "invalid_tokens", 400, "invalid_tokens"),
    (404, "download_not_found", 404, "download_not_found"),
    (409, "download_queue_full", 409, "download_queue_full"),
    (413, "body_too_large", 413, "body_too_large"),
    (401, "invalid_tokens", 503, "vm_agent_unavailable"),
    (403, "invalid_tokens", 503, "vm_agent_unavailable"),
    (500, "invalid_tokens", 503, "vm_agent_unavailable"),
    (409, "unrecognized_" + HF_TOKEN, 503, "vm_agent_unavailable"),
    (400, "download_not_found", 503, "vm_agent_unavailable"),
    (409, None, 503, "vm_agent_unavailable"),
])
async def test_vm_download_errors_are_http_errors_with_allowlisted_api_mapping(
    logged_in, manager, attach_agent, status, code, expected_status, expected_code,
):
    def vm(request):
        assert request.headers["X-Agent-Token"] == VM_TOKEN
        assert "Origin" not in request.headers
        if code is None:
            return httpx.Response(status, text="invalid JSON")
        return httpx.Response(status, json={"error": code})

    agent = await attach_agent(vm)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await agent.list_downloads()
    error = caught.value
    assert isinstance(error, VMAgentError)
    assert (error.status_code, error.error_code) == (status, code)
    assert error.response.request is error.request
    assert HF_TOKEN not in str(error)

    response = await logged_in.post(f"{DOWNLOADS}/{uuid4()}/cancel")
    assert (response.status_code, response.json()) == (expected_status, {"error": expected_code})
    assert manager.downloads_supported is None


async def test_legacy_status_without_download_key_clears_capability(manager):
    install_session(manager)
    manager.update_worker({"model_downloads": [{"id": str(uuid4()), "state": "queued"}], "vm_disk": DISK})
    assert manager.downloads_supported is True
    manager.update_worker({"watchdog": {"busy_reasons": []}})
    assert manager.downloads_supported is False
    assert manager.model_downloads == [] and manager.vm_disk is None


@pytest.mark.parametrize("post_first", [False, True])
async def test_legacy_download_endpoint_returns_unsupported_status(logged_in, manager, attach_agent, post_first):
    calls = []

    def legacy(request):
        calls.append(request.method)
        assert request.url.path == "/downloads"
        return httpx.Response(404, json={"error": "not_found"})

    await attach_agent(legacy)
    if post_first:
        response = await logged_in.post(DOWNLOADS, json=MODEL)
        assert (response.status_code, response.json()) == (501, {"error": "vm_downloads_unsupported"})
    response = await logged_in.get(DOWNLOADS)
    assert response.status_code == 200
    assert response.json()["supported"] is False
    assert response.json()["items"] == []
    assert manager.downloads_supported is False
    response = await logged_in.post(DOWNLOADS, json=MODEL)
    assert (response.status_code, response.json()) == (501, {"error": "vm_downloads_unsupported"})
    assert calls == (["POST", "GET"] if post_first else ["GET"])


async def read_sse(lines):
    event, data, end = await anext(lines), await anext(lines), await anext(lines)
    assert event.startswith("event: ") and data.startswith("data: ") and end == ""
    return event.removeprefix("event: "), json.loads(data.removeprefix("data: "))


def download_snapshot(data):
    return {key: data[key] for key in ("run_id", "model_downloads", "downloads_supported", "vm_disk", "system")}


async def test_download_snapshot_sse_redaction_audit_and_runtime_reset(
    application, app_server, logged_in, manager, settings, attach_agent, monkeypatch,
):
    monkeypatch.setitem(settings.tokens, "HF_TOKEN", HF_TOKEN)
    item = None
    query = "?download=private-fixture-query"

    def vm(request):
        nonlocal item
        if request.url.path in {"/keepalive", "/downloads/cancel-all"}:
            return httpx.Response(200, json={"ok": True})
        if request.method == "GET":
            return httpx.Response(200, json={"items": [item] if item else [], "vm_disk": DISK})
        if request.url.path == "/downloads":
            received = json.loads(request.content)
            assert received["tokens"] == {"HF_TOKEN": HF_TOKEN}
            assert received["url"] == URL + query
            assert UUID(received["id"]).version == 4
            item = {**received, "display_url": received["url"] + "#private-fixture-fragment", "state": "queued"}
            return httpx.Response(202, json={"item": item, "items": [item], "vm_disk": DISK})
        assert request.url.path == f"/downloads/{item['id']}/cancel"
        item = {**item, "state": "cancelled"}
        return httpx.Response(200, json={"item": item, "items": [item]})

    await attach_agent(vm)
    run_id = manager.run_id
    manager.update_worker({"model_downloads": [], "vm_disk": DISK})
    status = await logged_in.get(f"{API}/status")
    status_data = download_snapshot(status.json())
    assert status_data["downloads_supported"] is True
    assert status_data["model_downloads"] == [] and status_data["vm_disk"] == DISK
    system = status_data["system"]
    assert system["model_subdirs"] == sorted(SUBDIRS)
    assert system["download_domains"] == sorted(DOMAINS)
    assert system["tokens_configured"] == {"HF_TOKEN": True, "CIVITAI_TOKEN": False}
    assert all(type(value) is bool for value in system["tokens_configured"].values())
    assert HF_TOKEN not in status.text

    cookie = f"{SESSION_COOKIE}={logged_in.cookies[SESSION_COOKIE]}"
    async with app_server(application) as port, httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", headers={"Origin": ORIGIN, "Cookie": cookie}, trust_env=False,
    ) as stream_client, asyncio.timeout(5), stream_client.stream("GET", f"{API}/events") as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        name, data = await read_sse(lines)
        assert name == "snapshot" and download_snapshot(data) == status_data
        response = await logged_in.post(DOWNLOADS, json=MODEL | {"url": URL + query})
        assert response.status_code == 202
        data = response.json()
        queued = data["item"]
        assert queued["display_url"] == URL and queued["state"] == "queued"
        assert data["items"] == [queued]
        name, event = await read_sse(lines)
        assert name == "model_downloads"
        assert {key: event[key] for key in ("run_id", "items", "supported", "vm_disk")} == {
            "run_id": run_id, "items": [queued], "supported": True, "vm_disk": DISK,
        }

        refreshed = await logged_in.get(DOWNLOADS)
        assert refreshed.status_code == 200
        assert refreshed.json()["items"] == [queued]
        cancelled = await logged_in.post(f"{DOWNLOADS}/{queued['id']}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["item"]["state"] == "cancelled"
        name, cancellation = await read_sse(lines)
        assert name == "model_downloads" and cancellation["items"] == cancelled.json()["items"]

    with manager.repo.db.connection() as db:
        audit = [dict(row) for row in db.execute(
            "SELECT action,subject,details FROM audit_events WHERE action LIKE 'model_download_%' ORDER BY id"
        )]
    assert [row["action"] for row in audit] == ["model_download_queued", "model_download_cancel"]
    assert json.loads(audit[0]["details"]) == {
        "id": queued["id"], "path": MODEL["path"], "host": "huggingface.co", "overwrite": False,
    }
    assert json.loads(audit[1]["details"]) == {"id": queued["id"], "state": "cancelled"}
    for public in (response.text, refreshed.text, cancelled.text, json.dumps(event), json.dumps(cancellation),
                   json.dumps(audit)):
        assert HF_TOKEN not in public and VM_TOKEN not in public
        assert "private-fixture-" not in public

    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    stopped = await logged_in.post(f"{API}/session/stop", json={"flush_outputs": False})
    assert stopped.status_code == 202
    await manager.operation
    unassign.assert_awaited_once_with("offline-endpoint")
    allocation = AsyncMock()
    monkeypatch.setattr(manager, "_start", allocation)
    started = await logged_in.post(f"{API}/session/start", json={"preset_id": "pure-comfyui"})
    assert started.status_code == 202
    await manager.operation
    allocation.assert_awaited_once()
    next_run = (await logged_in.get(f"{API}/status")).json()
    assert next_run["run_id"] != run_id
    assert next_run["model_downloads"] == []
    assert next_run["downloads_supported"] is None and next_run["vm_disk"] is None
