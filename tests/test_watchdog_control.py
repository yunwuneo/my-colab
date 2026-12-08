"""Control-plane watchdog polling and close races with synthetic VM telemetry."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.models.schemas import LifecycleState, TunnelState
from app.services.watchdog_ctrl import WatchdogController

from conftest import API, install_session

pytestmark = pytest.mark.anyio


async def test_watchdog_polling_survives_unexpected_exceptions_and_propagates_cancel(
    application, manager, monkeypatch, caplog,
):
    controller = WatchdogController(manager, application.state.logs)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    tick = AsyncMock(side_effect=[KeyError("synthetic telemetry failure"), asyncio.CancelledError])
    monkeypatch.setattr(controller, "tick", tick)
    credentials = Mock(side_effect=[RuntimeError("synthetic credential check failure"), True, True])
    monkeypatch.setattr(manager.adapter, "credentials_status", credentials)
    scanned = []

    async def refresh():
        if scanned:
            raise asyncio.CancelledError
        raise AttributeError("synthetic refresh failure")

    async def scan():
        scanned.append(True)

    monkeypatch.setattr(manager, "refresh_ccu", refresh)
    monkeypatch.setattr(manager, "scan_orphans", scan)
    try:
        with pytest.raises(asyncio.CancelledError):
            await controller.run()
        with pytest.raises(asyncio.CancelledError):
            await controller.account()
    finally:
        await controller.close()
    assert tick.await_count == 2
    assert credentials.call_count == 3
    assert scanned == [True]
    assert [record.getMessage() for record in caplog.records if record.exc_info] == [
        "Runtime telemetry check failed", "Account polling failed", "Account check failed: refresh",
    ]


@pytest.mark.parametrize(("age", "updated", "expected"), [
    (1.0, 10, LifecycleState.BUSY), (20.0, 10**10, LifecycleState.READY),
    (None, 10**10, LifecycleState.READY), (-1.0, 10**10, LifecycleState.READY),
])
async def test_watchdog_busy_uses_vm_age_and_status_exposes_metrics(
    age, updated, expected, application, logged_in, manager, monkeypatch,
):
    install_session(manager, port=10001)
    manager.agent = SimpleNamespace(
        status=AsyncMock(return_value={"watchdog_age_seconds": age, "watchdog": {
            "updated_at": updated, "busy_reasons": ["gpu_util=90"],
        }}),
        logs=AsyncMock(return_value=None), keepalive=AsyncMock(), close=AsyncMock(),
    )
    controller = WatchdogController(manager, application.state.logs)
    queue = httpx.Response(200, json={"queue_running": [], "queue_pending": []},
                           request=httpx.Request("GET", "http://127.0.0.1/queue"))
    monkeypatch.setattr(controller.client, "get", AsyncMock(return_value=queue))
    try:
        await controller.tick()
        response = await logged_in.get(f"{API}/status")
        assert response.json()["state"] == expected
        metrics = response.json()["metrics"]
        assert metrics["queue_running"] == metrics["queue_pending"] == 0
        assert metrics["idle_remaining_seconds"] > 0
        assert metrics["run_id"] == manager.run_id
        manager.tunnel.set_state(TunnelState.DISCONNECTED)
        manager.extend_until = time.monotonic() + 900
        await controller.tick()
        manager.agent.keepalive.assert_not_awaited()
    finally:
        await controller.close()


async def test_agent_close_detaches_reference_and_closed_client_routes_recover(logged_in, manager):
    install_session(manager)
    closing = asyncio.Event()
    release = asyncio.Event()

    async def close():
        assert manager.agent is None
        closing.set()
        await release.wait()

    keepalive = AsyncMock(side_effect=RuntimeError("client closed"))
    manager.agent = SimpleNamespace(keepalive=keepalive, close=close,
                                    logs=AsyncMock(side_effect=RuntimeError("client closed")))
    assert (await logged_in.post(f"{API}/session/keepalive")).status_code == 200
    assert (await logged_in.get(f"{API}/logs", params={"stream": "watchdog"})).status_code == 503
    task = asyncio.create_task(manager._close_connections())
    await asyncio.wait_for(closing.wait(), 2)
    try:
        assert (await logged_in.post(f"{API}/session/keepalive")).status_code == 200
        assert (await logged_in.get(f"{API}/logs", params={"stream": "watchdog"})).json()["text"] == ""
        keepalive.assert_awaited_once()
    finally:
        release.set()
        await task
