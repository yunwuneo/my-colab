"""ComfyUI artifact synchronization, offline gallery, and mock OAuth exchange."""

import asyncio
import hashlib
import json
import stat
import struct
import time
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response

from app.models.schemas import LifecycleState
from app.core.logging import redact
from app.services import colab_oauth, output_syncer
from app.services.colab_oauth import ColabOAuth, REMOTE_REDIRECT_URI
from app.services.output_syncer import PNG_SIGNATURE, read_metadata

from conftest import API, install_session

pytestmark = pytest.mark.anyio
GALLERY = f"{API}/outputs"
OAUTH = f"{API}/colab-auth"
PROMPT = {"1": {"inputs": {"text": "Offline forest at dawn"}}}
WORKFLOW = {"nodes": [{"id": 1, "title": "画布"}]}


async def test_output_sync_rechecks_closed_client_after_taking_lock(manager):
    syncer = manager.syncer
    client = SimpleNamespace(get=AsyncMock(), aclose=AsyncMock())
    syncer.client, syncer.session = client, {"id": "offline"}
    async with syncer.history_lock:
        waiting = asyncio.create_task(syncer.sync())
        await asyncio.sleep(0)
        await syncer.close()
    assert await waiting == {"queued": 0, "pending": 0}
    client.get.assert_not_awaited()
    client.aclose.assert_awaited_once()


async def test_output_sync_returns_503_when_client_closes_mid_request(logged_in, manager):
    syncer = manager.syncer
    started = asyncio.Event()
    release = asyncio.Event()

    async def get(path):
        started.set()
        await release.wait()
        return httpx.Response(200, json={"offline": {"outputs": {"1": {}}}})

    syncer.client, syncer.session = SimpleNamespace(get=get, aclose=AsyncMock()), {"id": "offline"}
    request = asyncio.create_task(logged_in.post(f"{GALLERY}/sync"))
    await asyncio.wait_for(started.wait(), 2)
    await syncer.close()
    release.set()
    response = await asyncio.wait_for(request, 2)
    assert response.status_code == 503
    assert response.json() == {"error": "output_sync_unavailable"}
    assert not syncer.downloads


@pytest.mark.parametrize("limit", ["file_header", "chunked_file", "free_disk"])
async def test_output_download_enforces_limits_and_removes_partial_file(manager, monkeypatch, limit):
    syncer = manager.syncer
    chunk_size = 1024 ** 2
    syncer.max_file = chunk_size if limit != "free_disk" else 3 * chunk_size
    free = syncer.min_free + 2 * chunk_size
    monkeypatch.setattr(output_syncer.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    syncer.session = install_session(manager)

    class OutputBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal free
            assert limit != "file_header", "Oversize Content-Length must be rejected before streaming"
            yield b"x" * chunk_size
            assert list(syncer.root.rglob("*.part"))
            free = syncer.min_free + chunk_size - 1
            yield b"y" * chunk_size

    headers = {"Content-Length": str(2 * chunk_size)} if limit == "file_header" else {}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=headers, stream=OutputBody()))
    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=transport) as client:
        syncer.client = client
        key = (syncer.session["id"], "prompt", "node", "", "test.png")
        await syncer._download(key, "image")
        assert not syncer.repo.find_artifact(*key)
        assert not [path for path in syncer.root.rglob("*") if path.is_file()]
    syncer.client = None


def test_oauth_redacts_refreshed_access_token(monkeypatch):
    creds = SimpleNamespace(token="offline-original-token", refresh_token="offline-refresh-token",
                            client_secret="offline-client-secret", to_json=lambda: json.dumps({"token": creds.token}))

    def refresh(_request):
        creds.token = "offline-rotated-token"

    creds.refresh = refresh
    flow = SimpleNamespace(credentials=creds, fetch_token=Mock(return_value={}), oauth2session=SimpleNamespace())
    monkeypatch.setattr(ColabOAuth, "flow", lambda verifier: flow)
    assert ColabOAuth.exchange("offline-verifier", "offline-code")["token"] == "offline-rotated-token"
    assert redact("offline-original-token offline-rotated-token") == "[redacted] [redacted]"


def png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png_bytes(*, compressed=True):
    header = struct.pack(">IIBBBBB", 7, 5, 8, 0, 0, 0, 0)
    prompt = json.dumps(PROMPT).encode()
    workflow = json.dumps(WORKFLOW, ensure_ascii=False).encode()
    if compressed:
        international = b"workflow\0\x01\x00\0\0" + zlib.compress(workflow)
    else:
        international = b"workflow\0\x00\x00\0\0" + workflow
    return PNG_SIGNATURE + b"".join([
        png_chunk(b"IHDR", header), png_chunk(b"tEXt", b"prompt\0" + prompt),
        png_chunk(b"iTXt", international), png_chunk(b"IDAT", zlib.compress(bytes(40))),
        png_chunk(b"IEND", b""),
    ])


@pytest.mark.parametrize("compressed", [False, True])
def test_png_dimensions_and_comfy_metadata(tmp_path, compressed):
    path = tmp_path / "fixture.png"
    path.write_bytes(png_bytes(compressed=compressed))
    assert read_metadata(path) == {"width": 7, "height": 5, "prompt": PROMPT, "workflow": WORKFLOW}


def test_jpeg_dimensions_from_frame_after_app_segment(tmp_path):
    path = tmp_path / "fixture.jpeg"
    app = b"\xff\xe0\x00\x07JFIF\x00"
    frame = b"\xff\xc0\x00\x0b" + struct.pack(">BHHBBBB", 8, 48, 64, 1, 1, 0x11, 0)
    path.write_bytes(b"\xff\xd8" + app + frame + b"\xff\xd9")
    assert read_metadata(path) == {"width": 64, "height": 48}


@pytest.mark.parametrize("kind", [b"VP8X", b"VP8 ", b"VP8L"])
def test_webp_dimensions_in_each_bitstream_variant(tmp_path, kind):
    expected = {"width": 16, "height": 24}
    payload = {
        b"VP8X": bytes(4) + (15).to_bytes(3, "little") + (23).to_bytes(3, "little"),
        b"VP8 ": bytes(3) + b"\x9d\x01\x2a" + struct.pack("<HH", 16, 24),
        b"VP8L": b"\x2f" + (15 | (23 << 14)).to_bytes(4, "little"),
    }[kind]
    chunk = kind + struct.pack("<I", len(payload)) + payload + bytes(len(payload) % 2)
    path = tmp_path / "fixture.webp"
    path.write_bytes(b"RIFF" + struct.pack("<I", len(chunk) + 4) + b"WEBP" + chunk)
    assert read_metadata(path) == expected


def outputs(*entries):
    return {"images": [{"filename": name, "subfolder": folder, "type": kind} for name, folder, kind in entries]}


async def test_syncer_websocket_output_history_repair_and_sqlite_dedup(manager, app_server):
    upstream = FastAPI()
    files = png_bytes()
    downloads = []
    history = {}
    executed = outputs(("live.png", "images", "output"), ("preview.png", "", "temp"),
                       ("../outside.png", "images", "output"))

    @upstream.get("/history")
    async def list_history():
        return history

    @upstream.get("/view")
    async def view(request: Request):
        downloads.append(dict(request.query_params))
        return Response(files, media_type="image/png")

    @upstream.websocket("/ws")
    async def notifications(ws: WebSocket):
        assert ws.query_params["clientId"] == "my-colab-syncer"
        await ws.accept()
        await ws.send_json({"type": "executed", "data": {"prompt_id": "live-prompt", "node": "1",
                                                        "output": executed}})
        assert (await ws.receive())["type"] == "websocket.disconnect"

    async with app_server(upstream) as port:
        session = install_session(manager, port=port)
        syncer = manager.syncer
        async with manager.events.subscribe() as queue:
            await syncer.start(session, port)
            try:
                kind, event = await asyncio.wait_for(queue.get(), 5)
                assert kind == "artifact_created"
                artifact = event["artifact"]
                assert artifact["filename"] == "live.png"
                assert artifact["width"] == 7 and artifact["height"] == 5
                assert artifact["prompt_summary"] == "Offline forest at dawn"
                row = manager.repo.get_artifact(artifact["id"])
                assert syncer.local_path(row["path"]).read_bytes() == files
                assert json.loads(syncer.local_path(row["metadata_path"]).read_text())["workflow"] == WORKFLOW
                duplicate = row | {"id": str(uuid4()), "path": "duplicate.png"}
                assert manager.repo.add_artifact(duplicate) is False

                history.update({
                    "live-prompt": {"outputs": {"1": executed}},
                    "missed-prompt": {"outputs": {"7": outputs(("missed.png", "", "output"))}},
                })
                assert await syncer.flush(timeout=2) == {"queued": 1, "pending": 0}
                assert await syncer.sync() == {"queued": 0, "pending": 0}
                items, total = manager.repo.list_artifacts(limit=10, offset=0)
                assert total == 2
                assert {item["filename"] for item in items} == {"live.png", "missed.png"}
                assert downloads == [
                    {"filename": "live.png", "subfolder": "images", "type": "output"},
                    {"filename": "missed.png", "subfolder": "", "type": "output"},
                ]
                assert not list(syncer.root.rglob("*.part"))
            finally:
                await syncer.close()


async def test_flush_timeout_still_unassigns_and_cancels_pending_output(logged_in, manager, monkeypatch):
    session = install_session(manager)
    syncer = manager.syncer
    syncer.session = session.copy()
    download_entered = asyncio.Event()

    async def upstream(request):
        if request.url.path == "/history":
            return httpx.Response(200, json={})
        download_entered.set()
        await asyncio.Future()

    syncer.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url="http://127.0.0.1")
    assert syncer._enqueue("test-prompt", "1", outputs(("delayed.png", "", "output"))) == 1
    await asyncio.wait_for(download_entered.wait(), 2)
    order = []
    flush = syncer.flush

    async def flush_with_test_deadline(timeout):
        assert timeout == 30
        result = await flush(timeout=0.01)
        assert result == {"queued": 0, "pending": 1}
        order.append("flush")

    async def unassign(endpoint):
        assert endpoint == session["endpoint"]
        order.append("unassign")

    monkeypatch.setattr(syncer, "flush", flush_with_test_deadline)
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    assert (await logged_in.post(f"{API}/session/stop", json={"flush_outputs": True})).status_code == 202
    await asyncio.wait_for(manager.operation, 3)
    assert order == ["flush", "unassign"]
    assert manager.state == LifecycleState.IDLE
    assert not syncer.downloads
    assert not list(syncer.root.rglob("*.part"))


@pytest.fixture
def seed_gallery(manager):
    session = {
        "id": str(uuid4()), "name": "offline-gallery", "endpoint": None, "preset_id": "pure-comfyui",
        "driver": "comfyui", "gpu": "T4", "high_mem": False, "state": "IDLE",
        "created_at": time.time(), "stopped_at": time.time(), "idle_seconds": 60, "ttl_seconds": 120,
    }
    manager.repo.save_session(session)
    root = manager.syncer.root
    root.mkdir()

    def add(name, data=b"local fixture bytes", *, path=None, kind="image", summary=None, create=True):
        artifact_id = str(uuid4())
        relative = path if path is not None else f"{artifact_id}_{name}"
        metadata = f"{artifact_id}.meta.json"
        if create:
            (root / relative).write_bytes(data)
            (root / metadata).write_text(json.dumps({"width": 7, "height": 5}))
        row = {
            "id": artifact_id, "session_id": session["id"], "prompt_id": artifact_id, "node_id": "1",
            "remote_subfolder": "", "remote_filename": name, "filename": name, "kind": kind, "path": relative,
            "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "prompt_summary": summary,
            "metadata_path": metadata if create else None, "created_at": time.time(),
        }
        assert manager.repo.add_artifact(row)
        return row

    return add


async def test_idle_gallery_filters_serves_and_deletes_files(logged_in, manager, seed_gallery):
    assert manager.state == LifecycleState.IDLE
    image = seed_gallery("forest.png", png_bytes(), summary="Morning haze")
    video = seed_gallery("city.mp4", kind="video", summary="Sunset")
    missing = str(uuid4())

    listing = (await logged_in.get(GALLERY, params={"limit": 1})).json()
    assert listing["total"] == 2 and len(listing["items"]) == 1
    for params in ({"q": "FOREST"}, {"q": "haze"}, {"kind": "image", "session_id": image["session_id"]}):
        selected = (await logged_in.get(GALLERY, params=params)).json()
        assert selected["total"] == 1
        assert selected["items"][0]["id"] == image["id"]
        assert "path" not in selected["items"][0]
    file_url = f"{GALLERY}/{image['id']}/file"
    result = await logged_in.get(file_url)
    assert result.status_code == 200
    assert result.headers["Content-Type"] == "image/png"
    assert result.headers["Content-Disposition"].startswith("inline")
    assert result.headers["ETag"] == f'"{image["sha256"]}"'
    assert result.content == png_bytes()
    cached = await logged_in.get(file_url, headers={"If-None-Match": result.headers["ETag"]})
    assert cached.status_code == 304 and cached.content == b""
    forced = await logged_in.get(file_url, params={"download": "1"})
    assert forced.headers["Content-Disposition"].startswith("attachment")
    assert (await logged_in.get(f"{GALLERY}/{image['id']}")).json()["metadata"] == {"width": 7, "height": 5}

    assert (await logged_in.delete(f"{GALLERY}/{image['id']}")).status_code == 200
    assert not (manager.syncer.root / image["path"]).exists()
    assert not (manager.syncer.root / image["metadata_path"]).exists()
    deleted = await logged_in.post(f"{GALLERY}/batch-delete", json={"ids": [video["id"], missing, video["id"]]})
    assert deleted.json() == {"deleted": [video["id"]], "missing": [missing]}
    assert not (manager.syncer.root / video["path"]).exists()
    assert not (manager.syncer.root / video["metadata_path"]).exists()
    assert (await logged_in.get(GALLERY)).json()["total"] == 0


@pytest.mark.parametrize("extension", ["svg", "html"])
async def test_gallery_forces_active_content_to_attachment(logged_in, seed_gallery, extension):
    row = seed_gallery(f"fixture.{extension}", b"<svg>fixture</svg>")
    result = await logged_in.get(f"{GALLERY}/{row['id']}/file")
    assert result.status_code == 200
    assert result.headers["Content-Disposition"].startswith("attachment")
    assert result.headers["Content-Type"] == "application/octet-stream"
    assert result.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("relative", ["../outside.png", "redirect.png"])
async def test_gallery_rejects_unsafe_disk_paths(logged_in, manager, seed_gallery, tmp_path, relative):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside the gallery")
    (manager.syncer.root / "redirect.png").symlink_to(outside)
    bad = seed_gallery("outside.png", path=relative, create=False)
    url = f"{GALLERY}/{bad['id']}"
    assert (await logged_in.get(f"{url}/file")).status_code == 404
    assert (await logged_in.delete(url)).status_code == 404
    assert outside.read_bytes() == b"outside the gallery"
    assert manager.repo.get_artifact(bad["id"])
    assert (await logged_in.get(f"{GALLERY}/..%2Foutside.png/file")).status_code == 404


@pytest.fixture
def oauth_provider(monkeypatch):
    """Use real PKCE state creation and substitute the token endpoint and credential refresh."""
    real_flow = ColabOAuth.flow
    credentials = SimpleNamespace(
        refresh_token="mock-refresh", token="mock-oauth-access", client_secret="mock-client-secret",
        refresh=Mock(), to_json=Mock(return_value='{"refresh_token":"mock-refresh","token":"mock-oauth-access"}'),
    )
    flow = SimpleNamespace(oauth2session=SimpleNamespace(scope=[]), credentials=credentials,
                           fetch_token=Mock(return_value={"scope": ["mock-scope"]}))
    verifier = Mock(return_value=flow)
    monkeypatch.setattr(ColabOAuth, "flow", staticmethod(
        lambda code_verifier=None: real_flow() if code_verifier is None else verifier(code_verifier)
    ))
    return flow, credentials, verifier


async def start_oauth(client, settings):
    response = await client.post(f"{OAUTH}/start")
    assert response.status_code == 200
    body = response.json()
    path = settings.secrets_dir / ".oauth_pending.json"
    pending = json.loads(path.read_text())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert body["flow_id"] == pending["flow_id"]
    assert body["expires_in"] == 600
    authorization = parse_qs(urlsplit(body["auth_url"]).query)
    assert authorization["code_challenge_method"] == ["S256"]
    assert authorization["state"] == [pending["state"]]
    return body["flow_id"], pending, path


@pytest.mark.parametrize("pasted_url", [False, True])
async def test_oauth_finish_extracts_code_writes_atomically_and_rejects_replay(
    logged_in, settings, oauth_provider, pasted_url,
):
    flow, credentials, verifier = oauth_provider
    flow_id, pending, path = await start_oauth(logged_in, settings)
    original = {"refresh_token": "previous-mock-refresh"}
    settings.adc_path.write_text(json.dumps(original))
    settings.adc_path.chmod(0o644)
    code = "offline-code+literal"
    pasted = REMOTE_REDIRECT_URI + "?" + urlencode({"code": code, "state": pending["state"]}) if pasted_url else code
    with settings.adc_path.open() as old_file:
        response = await logged_in.post(f"{OAUTH}/finish", json={"flow_id": flow_id, "code": pasted})
        assert response.json() == {"ok": True, "auth_state": "OK"}
        assert json.load(old_file) == original
    flow.fetch_token.assert_called_once_with(code=code, timeout=20)
    verifier.assert_called_once_with(pending["code_verifier"])
    credentials.refresh.assert_called_once()
    assert json.loads(settings.adc_path.read_text()) == {
        "type": "authorized_user", "refresh_token": "mock-refresh", "token": "mock-oauth-access",
    }
    assert stat.S_IMODE(settings.adc_path.stat().st_mode) == 0o600
    assert not path.exists()
    assert list(settings.secrets_dir.iterdir()) == [settings.adc_path]
    replay = await logged_in.post(f"{OAUTH}/finish", json={"flow_id": flow_id, "code": pasted})
    assert replay.status_code == 400
    assert replay.json() == {"error": "oauth_flow_missing"}


async def test_expired_oauth_flow_is_consumed_without_exchange(logged_in, settings, oauth_provider, monkeypatch):
    clock = SimpleNamespace(time=Mock(return_value=1000))
    monkeypatch.setattr(colab_oauth, "time", clock)
    flow_id, _, path = await start_oauth(logged_in, settings)
    clock.time.return_value = 1600
    response = await logged_in.post(f"{OAUTH}/finish", json={"flow_id": flow_id, "code": "offline"})
    assert response.status_code == 400
    assert response.json() == {"error": "oauth_flow_expired"}
    assert not path.exists()
    assert not settings.adc_path.exists()
    oauth_provider[0].fetch_token.assert_not_called()


async def test_oauth_missing_refresh_token_preserves_existing_adc(logged_in, settings, oauth_provider):
    flow, credentials, _ = oauth_provider
    credentials.refresh_token = None
    flow_id, _, path = await start_oauth(logged_in, settings)
    original = b'{"type":"authorized_user","refresh_token":"previous-mock-refresh"}'
    settings.adc_path.write_bytes(original)
    settings.adc_path.chmod(0o600)
    before = settings.adc_path.stat()
    response = await logged_in.post(f"{OAUTH}/finish", json={"flow_id": flow_id, "code": "test-code"})
    assert response.status_code == 400
    assert response.json() == {"error": "oauth_exchange_failed"}
    assert settings.adc_path.read_bytes() == original
    assert settings.adc_path.stat().st_ino == before.st_ino
    assert not path.exists()
    flow.fetch_token.assert_called_once()
    credentials.refresh.assert_not_called()
