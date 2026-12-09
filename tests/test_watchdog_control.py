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


@pytest.fixture
async def download_watchdog(application, manager, monkeypatch):
    install_session(manager, port=10001)
    clock = SimpleNamespace(now=1000.0, time=time.time)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr("app.services.watchdog_ctrl.time", clock)
    manager.last_activity = clock.now - 50
    manager.agent = SimpleNamespace(
        status=AsyncMock(), logs=AsyncMock(return_value=None), keepalive=AsyncMock(), close=AsyncMock(),
    )
    controller = WatchdogController(manager, application.state.logs)
    queue = httpx.Response(200, json={"queue_running": [], "queue_pending": []},
                           request=httpx.Request("GET", "http://127.0.0.1/queue"))
    monkeypatch.setattr(controller.client, "get", AsyncMock(return_value=queue))
    try:
        yield controller, clock, manager.agent
    finally:
        await controller.close()


def download_sample(state, size=0):
    return {"model_downloads": [{"id": "model", "state": state, "bytes_downloaded": size}]}


async def test_watchdog_only_keeps_alive_for_growing_downloads(download_watchdog, manager):
    controller, clock, agent = download_watchdog
    for delay, state, size, active, keeps_alive, calls in [
        (0, "queued", 0, 0, False, 0),
        (1, "downloading", 0, 1, False, 0),
        (1, "downloading", 64, 1, True, 1),
        (2, "downloading", 128, 1, True, 1),
        (30, "downloading", 128, 1, False, 1),
        (1, "downloading", 64, 1, False, 1),
        (1, "downloading", 128, 1, False, 1),
        (1, "downloading", 129, 1, True, 2),
        (32, "cancelling", 300, 1, False, 2),
    ]:
        clock.now += delay
        previous = manager.last_activity
        agent.status.return_value = download_sample(state, size)
        await controller.tick()
        assert manager.state == LifecycleState.READY
        assert manager.metrics["active_downloads"] == active
        assert manager.metrics["download_keepalive"] is keeps_alive
        assert manager.last_activity == (clock.now if keeps_alive else previous)
        assert agent.keepalive.await_count == calls


async def test_watchdog_verification_grace_requires_this_poll_to_succeed(download_watchdog, manager):
    controller, clock, agent = download_watchdog
    agent.status.return_value = download_sample("verifying", 1024)
    first = clock.now
    await controller.tick()
    assert manager.last_activity == first
    agent.keepalive.assert_awaited_once()

    clock.now = first + 31
    agent.status.side_effect = httpx.ConnectError("offline failed VM poll")
    await controller.tick()
    assert manager.last_activity == first and manager.metrics["download_keepalive"] is False
    agent.keepalive.assert_awaited_once()

    agent.status.side_effect = None
    clock.now = first + 300
    await controller.tick()
    assert manager.last_activity == first + 300
    assert manager.metrics["active_downloads"] == 1 and manager.metrics["download_keepalive"] is True
    assert agent.keepalive.await_count == 2

    clock.now = first + 331
    await controller.tick()
    assert manager.last_activity == first + 300
    assert manager.metrics["active_downloads"] == 1 and manager.metrics["download_keepalive"] is False
    assert manager.state == LifecycleState.READY and agent.keepalive.await_count == 2


async def test_watchdog_ignores_stale_download_poll_after_concurrent_mutation(download_watchdog, manager):
    controller, clock, agent = download_watchdog
    slot = manager.slots["image"]

    async def superseded_status():
        slot._download_response({"items": download_sample("verifying", 33)["model_downloads"]})
        return {"model_downloads": []}

    agent.status.side_effect = superseded_status
    before = manager.last_activity
    await controller.tick()
    assert manager.model_downloads[0]["state"] == "verifying"
    assert manager.last_activity == before and manager.metrics["download_keepalive"] is False
    agent.keepalive.assert_not_awaited()

    agent.status.side_effect = None
    agent.status.return_value = download_sample("verifying", 33)
    clock.now += 1
    await controller.tick()
    assert manager.last_activity == clock.now and manager.metrics["download_keepalive"] is True
    agent.keepalive.assert_awaited_once()
