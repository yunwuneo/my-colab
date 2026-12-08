"""Fixtures for loopback-only tests with isolated control-plane state."""

import asyncio
import ipaddress
import socket
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn

from app.core.config import Settings
from app.core.logging import ControlLogs, redact
from app.core.security import hash_password
from app.main import create_app
from app.models.schemas import LifecycleState, TunnelState
from app.services.colab_adapter import ColabAdapter
from app.services.watchdog_ctrl import WatchdogController

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "offline-test password"
API = "/_colab/api"
CSRF = {"X-Requested-With": "my-colab"}
ORIGIN = "http://testserver"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Fail on external traffic and on unexpected entry into the real Colab adapters."""
    def require_loopback(address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in (None, "localhost"):
            try:
                if ipaddress.ip_address(host).is_loopback:
                    return
            except ValueError:
                pass
            raise AssertionError(f"External socket disabled in tests: {host}")

    for method in ("connect", "connect_ex", "sendto", "bind"):
        original = getattr(socket.socket, method)

        def loopback(sock, *args, original=original):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                require_loopback(args[-1])
            return original(sock, *args)

        monkeypatch.setattr(socket.socket, method, loopback)

    lookup = socket.getaddrinfo

    def lookup_loopback(host, *args, **kwargs):
        require_loopback(host)
        return lookup(host, *args, **kwargs)

    def unexpected(*args, **kwargs):
        raise AssertionError("Live Colab operations are disabled in tests")

    monkeypatch.setattr(socket, "getaddrinfo", lookup_loopback)
    monkeypatch.setattr(ColabAdapter, "_call_sync", unexpected)
    monkeypatch.setattr(ColabAdapter, "_subprocess", unexpected)
    monkeypatch.setattr(ColabAdapter, "ensure_ssh_key", unexpected)
    monkeypatch.setattr(redact, "secrets", ())
    monkeypatch.setattr(redact, "static_secrets", set())
    monkeypatch.setattr(redact, "dynamic_secrets", OrderedDict())


@pytest.fixture(scope="session")
def password_hash():
    return hash_password(PASSWORD)


@pytest.fixture
def settings(tmp_path, password_hash, monkeypatch):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/static").symlink_to(ROOT / "app/static", target_is_directory=True)
    (tmp_path / "config").symlink_to(ROOT / "config", target_is_directory=True)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "secrets/colab_adc.json"))
    return Settings.load(tmp_path, env={
        "WEB_AUTH_PASSWORD_HASH": password_hash,
        "PROXY_MAX_UPLOAD_MB": "1",
        "TRUSTED_PROXIES": "127.0.0.1,::1",
    })


@pytest.fixture
def application(settings):
    return create_app(settings)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client(application, monkeypatch):
    # Keep lifespan wiring while driving periodic telemetry and account checks explicitly.
    monkeypatch.setattr("app.main.configure_logging", ControlLogs)
    monkeypatch.setattr(WatchdogController, "start", lambda self: None)
    async with application.router.lifespan_context(application):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN}) as client:
            yield client


@pytest.fixture
async def logged_in(client):
    response = await client.post(f"{API}/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200
    client.headers.update(CSRF)
    return client


@pytest.fixture
def manager(application, client):
    return application.state.manager


def install_session(manager, *, state=LifecycleState.READY, endpoint="offline-endpoint", port=None):
    run_id = str(uuid4())
    manager.run_id = run_id
    manager.session = {
        "id": run_id, "name": "offline-session", "endpoint": endpoint,
        "preset_id": "pure-comfyui", "driver": "comfyui", "gpu": "T4", "high_mem": False,
        "state": state, "created_at": time.time(), "ready_at": time.time(),
        "idle_seconds": 600, "ttl_seconds": 10800,
    }
    manager._record_endpoint(endpoint)
    manager._mark_vm_armed(endpoint)
    manager.transition(run_id, state)
    if port is not None:
        manager.tunnel.service_port = port
        manager.tunnel.set_state(TunnelState.CONNECTED)
    return manager.session


@pytest.fixture
def app_server():
    @asynccontextmanager
    async def serve(app):
        started = asyncio.Event()

        class Server(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                started.set()

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False,
                                           ws="websockets-sansio", timeout_graceful_shutdown=2))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                await asyncio.wait_for(started.wait(), 5)
                assert server.started
                yield port
            finally:
                server.should_exit = True
                try:
                    await asyncio.wait_for(task, 5)
                finally:
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task

    return serve
