"""Loopback proxy streams, activity tracking, and a synthetic SSH process."""

import asyncio
import gzip
import hashlib
import json
import stat
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from colab_cli.state import SessionState
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from starlette.requests import ClientDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError

from app.core.config import OIDC_TX_COOKIE, SESSION_COOKIE
from app.models.schemas import TunnelState
from app.services import proxy_service, tunnel_manager
from app.services.colab_adapter import ColabError

from conftest import API, install_session

pytestmark = pytest.mark.anyio
ASSET = "/assets/client-aB12_cd3.js"


class UpstreamBody(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


@pytest.fixture
def mock_upstream(application, manager, monkeypatch):
    def install(handler):
        proxy = application.state.proxy
        monkeypatch.setattr(proxy.client, "_transport", httpx.MockTransport(handler))
        install_session(manager, port=8188)
        return proxy
    return install


def ws_cookie(client):
    return {"Cookie": f"{SESSION_COOKIE}={client.cookies[SESSION_COOKIE]}; upstream_pref=dark"}


async def test_http_streams_upload_and_response_in_both_directions(application, logged_in, manager, app_server):
    upstream = FastAPI()
    upload_seen = asyncio.Event()
    release_response = asyncio.Event()
    received = bytearray()

    @upstream.post("/echo")
    async def echo(request: Request):
        async for chunk in request.stream():
            received.extend(chunk)
            if received:
                upload_seen.set()
        return Response(bytes(received))

    @upstream.get("/stream")
    async def stream():
        async def parts():
            yield b"first-part"
            await release_response.wait()
            yield b"second-part"
        return StreamingResponse(parts())

    async def send_in_parts():
        yield b"upload-first"
        await asyncio.wait_for(upload_seen.wait(), 2)
        yield b"upload-second"

    async with app_server(upstream) as upstream_port:
        install_session(manager, port=upstream_port)
        async with app_server(application) as port:
            browser_origin = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=browser_origin, trust_env=False, timeout=4,
                                         headers=ws_cookie(logged_in) | {"Origin": browser_origin}) as http:
                posted = await http.post("/echo", content=send_in_parts())
                assert posted.status_code == 200
                assert posted.content == b"upload-firstupload-second"
                async with http.stream("GET", "/stream") as response:
                    assert response.status_code == 200
                    chunks = response.aiter_raw()
                    assert await anext(chunks) == b"first-part"
                    release_response.set()
                    assert b"".join([chunk async for chunk in chunks]) == b"second-part"


async def test_gzip_body_is_forwarded_as_raw_bytes(application, logged_in, manager, app_server):
    upstream = FastAPI()
    compressed = gzip.compress(b"offline fixture body" * 64, mtime=0)

    @upstream.get("/gzip")
    async def compressed_response():
        return Response(compressed, headers={"Content-Encoding": "gzip"})

    async with app_server(upstream) as upstream_port:
        install_session(manager, port=upstream_port)
        async with app_server(application) as port:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                                         headers=ws_cookie(logged_in), timeout=5) as http:
                async with http.stream("GET", "/gzip") as response:
                    assert response.status_code == 200
                    assert response.headers["Content-Encoding"] == "gzip"
                    assert b"".join([chunk async for chunk in response.aiter_raw()]) == compressed


async def test_hashed_asset_cache_persists_and_respects_auth_and_runtime(application, logged_in, manager, mock_upstream):
    body = b"console.log('offline asset');\n" * 150
    requests = []

    def upstream(request):
        requests.append(request)
        return httpx.Response(200, stream=UpstreamBody(body), headers={
            "Content-Type": "application/javascript", "Content-Security-Policy": "default-src 'self'",
        })

    proxy = mock_upstream(upstream)
    identity = {"Accept-Encoding": "identity"}
    first = await logged_in.get(ASSET, headers=identity)
    assert first.status_code == 200
    assert first.content == body
    assert first.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    assert first.headers["Vary"] == "Accept-Encoding"
    assert first.headers["Content-Type"] == "application/javascript"
    assert first.headers["Content-Length"] == str(len(body))
    etag = first.headers["ETag"]
    assert etag == f'"{hashlib.sha256(body).hexdigest()}"'

    cache = proxy.assets.directory
    key = hashlib.sha256(ASSET.encode()).hexdigest()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o700
    assert sorted(file.name for file in cache.iterdir()) == [f"{key}.bin", f"{key}.gz", f"{key}.json"]
    assert (cache / f"{key}.bin").read_bytes() == body
    compressed = (cache / f"{key}.gz").read_bytes()
    assert gzip.decompress(compressed) == body
    metadata = json.loads((cache / f"{key}.json").read_text())
    assert (metadata["path"], metadata["content_type"], metadata["etag"], metadata["size"], metadata["gz_size"]) == (
        ASSET, "application/javascript", etag, len(body), len(compressed),
    )

    proxy.assets = proxy_service.AssetCache(cache)
    second = await logged_in.get(ASSET, headers=identity)
    assert second.content == body
    assert second.headers["ETag"] == etag
    assert second.headers.get_list("Content-Security-Policy") == ["default-src 'self'", "frame-ancestors 'self'"]
    assert second.headers["X-Content-Type-Options"] == "nosniff"
    assert second.headers["X-Frame-Options"] == "SAMEORIGIN"

    for validator in (etag, f'"other,tag", W/{etag}', "*"):
        unchanged = await logged_in.get(ASSET, headers=identity | {
            "If-None-Match": validator, "If-Modified-Since": "Tue, 08 Dec 2026 00:00:00 GMT",
        })
        assert unchanged.status_code == 304
        assert unchanged.content == b""
        assert unchanged.headers["ETag"] == etag
        assert unchanged.headers["Vary"] == "Accept-Encoding"
    async with logged_in.stream("GET", ASSET, headers={"Accept-Encoding": "gzip"}) as response:
        assert response.headers["Content-Encoding"] == "gzip"
        assert response.headers["ETag"] == f"W/{etag}"
        assert b"".join([chunk async for chunk in response.aiter_raw()]) == compressed

    for encoding, expected in (("gzip", compressed), ("gzip;q=0, *;q=1", body)):
        head = await logged_in.head(ASSET, headers={"Accept-Encoding": encoding})
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["Content-Length"] == str(len(expected))
        assert head.headers.get("Content-Encoding") == ("gzip" if encoding == "gzip" else None)
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].headers["Accept-Encoding"] == "identity"
    assert "Cookie" not in requests[0].headers

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=logged_in.base_url) as anon:
        assert (await anon.get(ASSET)).status_code == 401
        redirect = await anon.get(ASSET, headers={"Accept": "text/html"})
        assert redirect.status_code == 302
        assert redirect.headers["Location"].startswith("/_colab/login?next=")
    manager.tunnel.set_state(TunnelState.DISCONNECTED)
    assert (await logged_in.get(ASSET)).status_code == 503
    assert len(requests) == 1


@pytest.mark.parametrize("path", [
    "/assets/index.js", "/assets/sub/client-aB12_cd3.js", "/assets/client..v2-aB12_cd3.js",
    "/assets/client-short.js", "/assets/%63lient-aB12_cd3.js", ASSET + "?v=1",
])
async def test_only_exact_hash_asset_paths_are_cached(logged_in, mock_upstream, path):
    requests = []

    def upstream(request):
        requests.append(request)
        return httpx.Response(200, stream=UpstreamBody(b"script"), headers={"Content-Type": "text/javascript"})

    proxy = mock_upstream(upstream)
    for _ in range(2):
        response = await logged_in.get(path)
        assert response.content == b"script"
        assert "immutable" not in response.headers.get("Cache-Control", "")
    assert len(requests) == 2
    assert "gzip" in requests[0].headers["Accept-Encoding"]
    assert not proxy.assets.directory.exists()


@pytest.mark.parametrize("request_headers", [{"Range": "bytes=0-9"}, {"Authorization": "Bearer offline"},
                                             {"Cookie": "upstream_pref=dark"}])
async def test_asset_cache_does_not_override_ranges_or_upstream_credentials(logged_in, mock_upstream, request_headers):
    requests = []

    def upstream(request):
        requests.append(request)
        return httpx.Response(200, stream=UpstreamBody(b"asset"), headers={"Content-Type": "text/javascript"})

    mock_upstream(upstream)
    assert "immutable" in (await logged_in.get(ASSET)).headers["Cache-Control"]
    if "Cookie" in request_headers:
        request_headers = ws_cookie(logged_in)
    response = await logged_in.get(ASSET, headers=request_headers)
    assert response.status_code == 200
    assert "immutable" not in response.headers.get("Cache-Control", "")
    assert len(requests) == 2
    for name, value in request_headers.items():
        assert requests[-1].headers[name] == ("upstream_pref=dark" if name == "Cookie" else value)


@pytest.mark.parametrize(("status", "headers"), [
    (200, {"Set-Cookie": f"{SESSION_COOKIE}=offline-upstream-cookie"}),
    (200, {"Content-Range": "bytes 0-5/20"}),
    (200, {"Vary": "Cookie"}),
    (200, {"Cache-Control": "no-store"}),
    (200, {"Content-Length": "8388609"}),
    (206, {}),
])
async def test_asset_cache_rejects_ineligible_responses(logged_in, mock_upstream, status, headers):
    requests = []

    def upstream(request):
        requests.append(request)
        return httpx.Response(status, stream=UpstreamBody(b"script"), headers={"Content-Type": "text/javascript", **headers})

    proxy = mock_upstream(upstream)
    for _ in range(2):
        response = await logged_in.get(ASSET, headers={"Accept-Encoding": "identity"})
        assert response.status_code == status
        assert response.content == b"script"
        assert "Set-Cookie" not in response.headers
        assert "immutable" not in response.headers.get("Cache-Control", "")
    assert len(requests) == 2
    assert not proxy.assets.directory.exists()


async def test_asset_growing_past_cache_limit_streams_the_entire_body(logged_in, mock_upstream, monkeypatch):
    chunks = (b"a" * 1024, b"b" * 1024, b"c" * 1024, b"d" * 3)
    monkeypatch.setattr(proxy_service, "ASSET_MAX_BYTES", 2048)

    def upstream(request):
        return httpx.Response(200, stream=UpstreamBody(*chunks), headers={"Content-Type": "text/javascript"})

    proxy = mock_upstream(upstream)
    response = await logged_in.get(ASSET, headers={"Accept-Encoding": "gzip"})
    assert response.content == b"".join(chunks)
    assert response.headers["Content-Encoding"] == "gzip"
    assert "Cache-Control" not in response.headers
    assert not proxy.assets.directory.exists()


async def test_asset_cache_evicts_oldest_entry_including_gzip_and_metadata(logged_in, mock_upstream):
    paths = [f"/assets/client-{index:06d}.js" for index in range(3)]
    keys = [hashlib.sha256(path.encode()).hexdigest() for path in paths]
    requests = Counter()

    def upstream(request):
        requests[request.url.path] += 1
        return httpx.Response(200, stream=UpstreamBody(b"a" * 3000), headers={"Content-Type": "text/javascript"})

    proxy = mock_upstream(upstream)
    cache = proxy.assets.directory
    assert proxy.assets.max_bytes == 256 * 1024 * 1024
    proxy.assets.max_bytes = 7200
    for path in paths[:2]:
        assert (await logged_in.get(path)).status_code == 200
    proxy.assets = proxy_service.AssetCache(cache)
    proxy.assets.max_bytes = 7200
    assert (await logged_in.get(paths[-1])).status_code == 200

    files = list(cache.iterdir())
    assert {file.name for file in files} == {f"{key}.{suffix}" for key in keys[1:] for suffix in ("bin", "gz", "json")}
    assert sum(file.stat().st_size for file in files) <= proxy.assets.max_bytes
    assert (await logged_in.get(paths[1])).status_code == 200
    assert (await logged_in.get(paths[0])).status_code == 200
    assert requests == {paths[0]: 2, paths[1]: 1, paths[2]: 1}


async def test_object_info_gzip_streams_before_upstream_finishes(application, logged_in, manager, app_server):
    upstream = FastAPI()
    release = asyncio.Event()
    body = json.dumps({"checkpoints": ["offline-model.safetensors"] * 120_000}).encode()

    @upstream.get("/object_info")
    async def object_info():
        async def parts():
            yield body[:65536]
            await release.wait()
            for offset in range(65536, len(body), 65536):
                yield body[offset:offset + 65536]

        return StreamingResponse(parts(), media_type="application/json", headers={"ETag": '"object-info"', "Vary": "Origin"})

    async with app_server(upstream) as upstream_port:
        install_session(manager, port=upstream_port)
        async with app_server(application) as port:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=4,
                                         headers=ws_cookie(logged_in) | {"Accept-Encoding": "gzip"}) as http:
                async with http.stream("GET", "/object_info") as response:
                    try:
                        assert response.headers["Content-Encoding"] == "gzip"
                        assert response.headers.get_list("Vary") == ["Origin", "Accept-Encoding"]
                        assert response.headers["ETag"] == 'W/"object-info"'
                        assert "Content-Length" not in response.headers
                        chunks = response.aiter_raw()
                        first = await anext(chunks)
                        assert first.startswith(b"\x1f\x8b")
                    finally:
                        release.set()
                    compressed = first + b"".join([chunk async for chunk in chunks])
                    assert gzip.decompress(compressed) == body


@pytest.mark.parametrize(("encoding", "size", "status", "headers"), [
    ("gzip;q=0, *;q=1", 2048, 200, {}),
    ("gzip", 1023, 200, {}),
    ("gzip", 2048, 200, {"Content-Encoding": "gzip"}),
    ("gzip", 2048, 200, {"Content-Type": "text/event-stream; charset=utf-8"}),
    ("gzip", 2048, 200, {"Content-Range": "bytes 0-2047/4000"}),
    ("gzip", 2048, 206, {}),
])
async def test_http_gzip_leaves_ineligible_bodies_unchanged(logged_in, mock_upstream, encoding, size, status, headers):
    body = b"x" * size
    if "Content-Encoding" in headers:
        body = gzip.compress(hashlib.shake_256(body).digest(size))
        assert len(body) >= 1024
    mock_upstream(lambda _: httpx.Response(status, stream=UpstreamBody(body), headers={
        "Content-Type": "application/json", "Content-Length": str(len(body)), "ETag": '"original"', **headers,
    }))

    async with logged_in.stream("GET", "/object_info", headers={"Accept-Encoding": encoding}) as response:
        assert response.status_code == status
        assert response.headers.get("Content-Encoding") == headers.get("Content-Encoding")
        assert response.headers["Content-Length"] == str(len(body))
        assert response.headers["ETag"] == '"original"'
        assert b"".join([chunk async for chunk in response.aiter_raw()]) == body


async def test_proxy_keepalive_pool_configuration(application, client):
    pool = application.state.proxy.client._transport._pool
    assert pool._max_connections == pool._max_keepalive_connections == 64
    assert pool._keepalive_expiry == 60.0


@pytest.mark.parametrize("chunked", [False, True])
async def test_upload_limit_applies_to_content_length_and_streamed_bytes(logged_in, manager, app_server, chunked):
    upstream = FastAPI()
    finished = []

    @upstream.post("/upload")
    async def upload(request: Request):
        try:
            await request.body()
        except ClientDisconnect:
            pass
        else:
            finished.append(True)
        return Response()

    async def stream():
        yield b"x" * (1024 * 1024)
        yield b"y"

    async with app_server(upstream) as port:
        install_session(manager, port=port)
        body = stream() if chunked else b"x" * (1024 * 1024 + 1)
        response = await asyncio.wait_for(logged_in.post("/upload", content=body), 5)
        assert response.status_code == 413
        assert response.json() == {"error": "upload_too_large"}
    assert not finished


async def test_idle_gate_api_status_and_websocket_retry_code(application, logged_in, app_server):
    response = await logged_in.get("/", headers={"Accept": "text/html"})
    assert response.status_code == 200
    assert response.text == (application.state.settings.root / "app/static/gate.html").read_text()
    for accept in ("application/json", "text/html"):
        response = await logged_in.get("/prompt", headers={"Accept": accept})
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert response.json() == {"error": "runtime_not_ready", "state": "IDLE", "tunnel_state": "DISCONNECTED"}
    async with app_server(application) as port:
        async with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://127.0.0.1:{port}",
                           additional_headers=ws_cookie(logged_in), proxy=None, open_timeout=2) as ws:
            with pytest.raises(ConnectionClosedError) as closed:
                await asyncio.wait_for(ws.recv(), 2)
            assert closed.value.rcvd.code == 1013


async def test_websocket_round_trip_and_effective_activity(application, logged_in, manager, app_server, monkeypatch):
    upstream = FastAPI()
    activity = AsyncMock(wraps=manager.keepalive)
    monkeypatch.setattr(manager, "keepalive", activity)
    binary = b"ABCD" * (512 * 1024) + b"tail"

    @upstream.get("/queue")
    async def queue():
        return {"queue_pending": [], "queue_running": []}

    @upstream.post("/prompt")
    async def prompt():
        return {"prompt_id": "offline"}

    @upstream.websocket("/ws")
    async def echo(ws: WebSocket):
        assert ws.headers["Cookie"] == "upstream_pref=dark"
        await ws.accept(headers=[
            (b"set-cookie", f"{name}=offline-upstream-cookie".encode()) for name in (SESSION_COOKIE, OIDC_TX_COOKIE)
        ])
        await ws.send_text("ready")
        try:
            while True:
                data = await ws.receive()
                if data["type"] == "websocket.disconnect":
                    return
                if data.get("text") is not None:
                    await ws.send_text(data["text"])
                if data.get("bytes") is not None:
                    await ws.send_bytes(data["bytes"])
        except WebSocketDisconnect:
            pass

    async with app_server(upstream) as upstream_port:
        install_session(manager, port=upstream_port)
        manager.last_activity = 0
        assert (await logged_in.get("/queue")).status_code == 200
        assert manager.last_activity == 0
        async with app_server(application) as port:
            headers = ws_cookie(logged_in)
            headers["Cookie"] += f"; {OIDC_TX_COOKIE}=offline-oidc-binding"
            async with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://127.0.0.1:{port}", proxy=None,
                               additional_headers=headers, max_size=32 * 1024 * 1024) as ws:
                assert "Set-Cookie" not in ws.response.headers
                assert await asyncio.wait_for(ws.recv(), 4) == "ready"
                ping = await ws.ping()
                await asyncio.wait_for(ping, 4)
                for frame in ("ping", '{"type":"pong"}'):
                    await ws.send(frame)
                    assert await asyncio.wait_for(ws.recv(), 4) == frame
                assert manager.last_activity == 0
                activity.assert_not_awaited()
                await ws.send("actual user input")
                assert await asyncio.wait_for(ws.recv(), 4) == "actual user input"
                assert manager.last_activity > 0
                assert activity.await_count >= 1
                await ws.send(binary)
                assert await asyncio.wait_for(ws.recv(), 4) == binary
        manager.last_activity = 0
        assert (await logged_in.post("/prompt", json={})).status_code == 200
        assert manager.last_activity > 0
        manager.last_activity = 0
        assert (await logged_in.post(f"{API}/session/keepalive", json={"extend_seconds": 120})).status_code == 200
        assert manager.last_activity > 0
        assert manager.extend_until == manager.last_activity + 120


async def test_ssh_refuses_missing_session_before_fork(manager, monkeypatch):
    create = AsyncMock(side_effect=AssertionError("ssh must not start without a matching state entry"))
    monkeypatch.setattr(tunnel_manager.asyncio, "create_subprocess_exec", create)
    session = SimpleNamespace(name="offline-session", endpoint="offline-endpoint")
    with pytest.raises(ColabError, match="ssh_session_missing"):
        await manager.tunnel.open(session, 8188, "mock-agent-token")
    create.assert_not_awaited()
    assert manager.tunnel.state == TunnelState.DISCONNECTED


@pytest.mark.parametrize(("stderr", "force"), [
    (b"HTTP 429\n", True), (b"already-active-session\n", True), (b"Port 5429, PID 429\n", False),
])
async def test_ssh_429_retries_with_force_and_preserves_dual_forwards(manager, monkeypatch, stderr, force):
    session = SessionState(name="offline-session", endpoint="offline-endpoint", token="mock-tunnel-token",
                           url="https://example.invalid/")
    manager.adapter.store.add(session)
    assert manager.settings.state_file.is_file()
    stdout = asyncio.StreamReader()
    stdout.feed_data(stderr)
    stdout.feed_eof()
    second_stderr = asyncio.StreamReader()
    second_stderr.feed_eof()
    first = SimpleNamespace(returncode=1, stderr=stdout)
    second = SimpleNamespace(returncode=None, stderr=second_stderr)
    create = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(tunnel_manager.asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(tunnel_manager, "terminate", AsyncMock())
    monkeypatch.setattr(manager.tunnel, "_probe", AsyncMock(return_value=True))
    await asyncio.wait_for(manager.tunnel.open(session, 8188, "mock-agent-token"), 5)
    assert manager.tunnel.state == TunnelState.CONNECTED
    assert create.await_count == 2
    argv1, argv2 = [item.args for item in create.await_args_list]
    assert argv1[0] == argv2[0] == "ssh"
    assert "-C" in argv1 and "-C" in argv2
    command1 = next(arg for arg in argv1 if arg.startswith("ProxyCommand="))
    command2 = next(arg for arg in argv2 if arg.startswith("ProxyCommand="))
    assert command2 == command1 + (" --force" if force else "")
    assert argv2.count("-L") == 2
    assert f"127.0.0.1:{manager.tunnel.service_port}:127.0.0.1:8188" in argv2
    assert f"127.0.0.1:{manager.tunnel.agent_port}:127.0.0.1:8189" in argv2


@pytest.mark.parametrize(("force", "deadline"), [(False, 20), (True, 30)])
async def test_ssh_initial_failure_waits_for_monotonic_deadline(manager, monkeypatch, force, deadline):
    session = SessionState(name="offline-session", endpoint="offline-endpoint", token="mock-tunnel-token",
                           url="https://example.invalid/")
    manager.adapter.store.add(session)
    stderr = asyncio.StreamReader()
    stderr.feed_eof()
    process = SimpleNamespace(returncode=None, stderr=stderr)
    create = AsyncMock(side_effect=[process, OSError()])
    monkeypatch.setattr(tunnel_manager.asyncio, "create_subprocess_exec", create)
    now = 0
    closed_at = []

    async def sleep(delay):
        nonlocal now
        now += delay

    async def terminate(*args, **kwargs):
        closed_at.append(now)

    probe = AsyncMock(return_value=False)
    monkeypatch.setattr(tunnel_manager, "monotonic", lambda: now)
    monkeypatch.setattr(tunnel_manager.asyncio, "sleep", sleep)
    monkeypatch.setattr(tunnel_manager, "terminate", terminate)
    monkeypatch.setattr(manager.tunnel, "_probe", probe)
    await manager.tunnel._run(session, 8188, "mock-agent-token", force, False)
    assert closed_at == [deadline]
    assert probe.await_count > 12
    assert len({invocation.args[0] for invocation in probe.await_args_list}) == 1
    assert probe.await_args.args[0].is_closed


async def test_ssh_stderr_recovers_after_oversized_line(manager):
    stderr = asyncio.StreamReader(limit=64)
    stderr.feed_data(b"x" * 70 + b"\nHTTP 429\n")
    stderr.feed_eof()
    rejected = asyncio.Event()
    await manager.tunnel._read_stderr(SimpleNamespace(stderr=stderr), rejected)
    assert rejected.is_set()


async def test_websocket_upstream_failure_returns_retry_code(application, logged_in, manager, app_server):
    port = tunnel_manager.free_ports(1)[0]
    install_session(manager, port=port)
    async with app_server(application) as proxy:
        origin = f"http://127.0.0.1:{proxy}"
        async with connect(f"ws://127.0.0.1:{proxy}/ws", origin=origin, proxy=None,
                           additional_headers=ws_cookie(logged_in)) as client:
            with pytest.raises(ConnectionClosedError) as closed:
                await client.recv()
            assert closed.value.rcvd.code == 1013
