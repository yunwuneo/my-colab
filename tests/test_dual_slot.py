"""Exercise Phase 2 slot routing and allocation using only local stand-ins."""

import asyncio
import json
import logging
import sqlite3
import stat
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
import pytest
from colab_cli.client import TooManyAssignmentsError

from app.models.schemas import TunnelState
from app.services import session_manager
from app.services.colab_adapter import ColabError, classify

from conftest import API
from test_session_lifecycle import assignment, owned_assignment, session_state

pytestmark = pytest.mark.anyio
PRESETS = {"image": "pure-comfyui", "text": "qwen3-8b-abliterated"}


async def start_slot(client, slot):
    response = await client.post(f"{API}/slots/{slot}/start",
                                 json={"preset_id": PRESETS[slot], "gpu": "T4"})
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


async def finish(slot):
    await asyncio.wait_for(asyncio.shield(slot.operation), 3)


@pytest.fixture
def workers(manager, monkeypatch):
    adapter = manager.adapter
    for name in ("ensure_ssh_key", "upload_files", "short_exec", "unassign"):
        monkeypatch.setattr(adapter, name, AsyncMock())
    monkeypatch.setattr(manager.syncer, "start", AsyncMock())
    agents = {}
    agent_ports = {}
    for index, (name, slot) in enumerate(manager.slots.items(), 1):
        agent = SimpleNamespace(
            status=AsyncMock(return_value={"phase": "READY"}), bootstrap=AsyncMock(return_value={}),
            close=AsyncMock(), keepalive=AsyncMock(),
        )

        agent_port = 12000 + index
        agent_ports[agent_port] = agent

        async def open_tunnel(state, remote_port, token, *, slot=slot, agent_port=agent_port):
            slot.tunnel.target = state
            slot.tunnel.service_port = remote_port
            slot.tunnel.agent_port = agent_port
            slot.tunnel.set_state(TunnelState.CONNECTED)

        async def await_ready(run_id, job_id, *, slot=slot):
            await slot._mark_ready(run_id)

        monkeypatch.setattr(slot.tunnel, "open", AsyncMock(side_effect=open_tunnel))
        monkeypatch.setattr(slot.tunnel, "reconnect", AsyncMock())
        monkeypatch.setattr(slot, "_await_ready", await_ready)
        agents[name] = agent
    monkeypatch.setattr(session_manager, "VMAgentClient", lambda port, token: agent_ports[port])
    return agents


async def test_slots_share_only_allocation_window_and_control_independently(logged_in, manager, workers, monkeypatch):
    image, text = manager.slots.values()
    image_allocating, release_image, text_queued = (asyncio.Event() for _ in range(3))
    acquire = manager.acquire_allocation

    async def acquire_slot(name):
        if name == "text":
            text_queued.set()
        await acquire(name)

    async def assign(name, *_):
        if manager.alloc_owner == "text":
            assert image.state == "READY"
            endpoint = "text-endpoint"
        else:
            image_allocating.set()
            await release_image.wait()
            endpoint = "image-endpoint"
        return session_state(endpoint).model_copy(update={"name": name})

    async def listing():
        return [assignment(image.active_endpoint)] if image.active_endpoint else []

    monkeypatch.setattr(manager, "acquire_allocation", acquire_slot)
    assign_mock = AsyncMock(side_effect=assign)
    monkeypatch.setattr(manager.adapter, "assign", assign_mock)
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(side_effect=listing))
    try:
        await start_slot(logged_in, "image")
        await asyncio.wait_for(image_allocating.wait(), 3)
        await start_slot(logged_in, "text")
        await asyncio.wait_for(text_queued.wait(), 3)
        assert manager.alloc_owner == "image"
        assert text.state == "ALLOCATING"
        assign_mock.assert_awaited_once()
    finally:
        release_image.set()
    await finish(image)
    await finish(text)

    status = (await logged_in.get(f"{API}/status")).json()
    assert status["state"] == status["slots"]["image"]["state"] == status["slots"]["text"]["state"] == "READY"
    assert (image.active_endpoint, text.active_endpoint) == ("image-endpoint", "text-endpoint")
    assert image.tunnel.open.await_args.args[1] == 8188
    assert text.tunnel.open.await_args.args[1] == 8190
    launch_code = {state.endpoint: code for (state, code), _ in manager.adapter.short_exec.await_args_list}
    assert "'--comfyui-queue-url', 'http://127.0.0.1:8188/queue'" in launch_code["image-endpoint"]
    assert "'--llama-slots-url', 'http://127.0.0.1:8190/slots'" in launch_code["text-endpoint"]
    for name, slot, other in (("text", text, image), ("image", image, text)):
        previous = other.last_activity, other.extend_until, other.last_keepalive
        response = await logged_in.post(f"{API}/slots/{name}/keepalive", json={"extend_seconds": 120})
        assert response.json() == {"ok": True, "extend_seconds": 120}
        assert slot.extend_until >= slot.last_activity + 120
        assert previous == (other.last_activity, other.extend_until, other.last_keepalive)
        workers[name].keepalive.assert_awaited_once()
        response = await logged_in.post(f"{API}/slots/{name}/reconnect", json={"force": name == "text"})
        assert response.status_code == 202
        slot.tunnel.reconnect.assert_awaited_once_with(name == "text")

    assert (await logged_in.post(f"{API}/slots/text/stop")).status_code == 202
    await finish(text)
    assert text.state == "IDLE"
    assert image.state == "READY" and image.tunnel.state == TunnelState.CONNECTED
    assert manager.repo.get("slot:image:active_endpoint") == "image-endpoint"
    assert manager.repo.get("slot:text:active_endpoint") is None
    workers["image"].close.assert_not_awaited()
    assert (await logged_in.post(f"{API}/slots/image/stop")).status_code == 202
    await finish(image)
    assert image.state == "IDLE"
    assert manager.adapter.unassign.await_args_list == [call("text-endpoint"), call("image-endpoint")]


@pytest.mark.parametrize(("job_state", "step", "error"), [
    ("error", "start_llama", "llama-server exited during startup: failed to load model"),
    ("cancelled", "install_llama", None),
])
async def test_await_ready_logs_terminal_bootstrap_details(manager, monkeypatch, caplog, job_state, step, error):
    slot = manager.slots["text"]
    job = {"job_id": "offline", "state": job_state, "step": step, "error": error}
    monkeypatch.setattr(slot, "run_id", job["job_id"])
    monkeypatch.setattr(slot, "agent", SimpleNamespace(
        status=AsyncMock(return_value={"phase": "ERROR", "job": job}), close=AsyncMock(),
    ))

    with pytest.raises(ColabError, match="^bootstrap_failed$"):
        await slot._await_ready(slot.run_id, job["job_id"])

    record = (session_manager.__name__, logging.WARNING, f"Bootstrap failed for slot text (step={step}, error={error})")
    assert record in caplog.record_tuples


async def test_text_can_become_ready_while_image_worker_is_bootstrapping(logged_in, manager, workers, monkeypatch):
    image, text = manager.slots.values()
    bootstrapping, release_image = asyncio.Event(), asyncio.Event()

    async def bootstrap(*_):
        bootstrapping.set()
        await release_image.wait()
        return {}

    workers["image"].bootstrap.side_effect = bootstrap
    monkeypatch.setattr(manager.adapter, "assign", AsyncMock(side_effect=[
        session_state("booting-image"), session_state("new-text"),
    ]))
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    try:
        await start_slot(logged_in, "image")
        await asyncio.wait_for(bootstrapping.wait(), 3)
        assert image.state == "BOOTSTRAPPING" and manager.alloc_owner is None
        await start_slot(logged_in, "text")
        await finish(text)
        assert image.state == "BOOTSTRAPPING" and text.state == "READY"
    finally:
        release_image.set()
    await finish(image)
    assert image.state == "READY"
    manager.adapter.unassign.assert_not_awaited()


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_queued_slot_waits_for_cancel_reconciliation_and_rechecks_billing(
        logged_in, manager, workers, monkeypatch, cleanup_fails):
    image, text = manager.slots.values()
    image_allocating, text_queued = asyncio.Event(), asyncio.Event()
    steps = asyncio.Queue()
    resume = asyncio.Queue()
    history = []
    now = 0
    reconciling = False
    ghost = assignment("late-image")
    image_nbh = None
    acquire = manager.acquire_allocation

    async def fake_sleep(delay):
        nonlocal now
        history.append(("wait", delay))
        steps.put_nowait(delay)
        await resume.get()
        now += delay

    async def acquire_slot(name):
        if name == "text":
            text_queued.set()
        await acquire(name)

    async def assign(name, gpu, high_mem, notebook_hash):
        nonlocal image_nbh
        history.append(("assign", manager.alloc_owner))
        if manager.alloc_owner == "image":
            image_nbh = str(notebook_hash)
            image_allocating.set()
            await asyncio.Event().wait()
        return session_state("new-text").model_copy(update={"name": name})

    async def list_assignments():
        history.append(("list", manager.alloc_owner, now))
        return [ghost] if reconciling and manager.alloc_owner == "image" and now == 8 else []

    async def lookup_assignment(gpu, high_mem, notebook_hash):
        if reconciling and str(notebook_hash) == image_nbh and now == 8:
            return owned_assignment(ghost.endpoint)
        return None

    async def unassign(endpoint):
        history.append(("unassign", endpoint))
        if cleanup_fails:
            raise ColabError("offline_unassign_failed", 503)

    monkeypatch.setattr(session_manager, "asyncio", SimpleNamespace(
        sleep=fake_sleep, create_task=asyncio.create_task, gather=asyncio.gather,
        CancelledError=asyncio.CancelledError, ensure_future=asyncio.ensure_future, wait=asyncio.wait,
    ))
    monkeypatch.setattr(session_manager, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    monkeypatch.setattr(manager, "acquire_allocation", acquire_slot)
    monkeypatch.setattr(manager.adapter, "assign", assign)
    monkeypatch.setattr(manager.adapter, "list_assignments", list_assignments)
    monkeypatch.setattr(manager.adapter, "lookup_assignment", lookup_assignment)
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    try:
        await start_slot(logged_in, "image")
        await asyncio.wait_for(image_allocating.wait(), 3)
        await start_slot(logged_in, "text")
        await asyncio.wait_for(text_queued.wait(), 3)
        reconciling = True
        assert (await logged_in.post(f"{API}/slots/image/cancel")).status_code == 202
        for delay in (2, 6):
            assert await asyncio.wait_for(steps.get(), 3) == delay
            assert manager.alloc_owner == "image" and text.state == "ALLOCATING"
            resume.put_nowait(None)
    finally:
        for _ in range(2):
            resume.put_nowait(None)
    await finish(image)
    await finish(text)
    assert history[:7] == [
        ("list", "image", 0), ("assign", "image"), ("list", "image", 0), ("wait", 2),
        ("list", "image", 2), ("wait", 6), ("list", "image", 8),
    ]
    assert history[7] == ("unassign", "late-image")
    assert manager.alloc_owner is None
    assert manager.billing_warning() is cleanup_fails
    if cleanup_fails:
        assert history[8:] == []
        assert text.state == "ERROR" and text.error == "billing_warning"
        assert manager.repo.get("assign_baseline_slot") == "image"
    else:
        assert history[8:] == [("list", "text", 8), ("assign", "text")]
        assert text.active_endpoint == "new-text" and text.state == "READY"
        assert manager.repo.get("assign_baseline_slot") is None


@pytest.mark.parametrize("ready_name", ["image", "text"])
async def test_assignment_limit_affects_only_requested_slot(logged_in, manager, workers, monkeypatch, ready_name):
    failed_name = "text" if ready_name == "image" else "image"
    ready, failed = manager.slots[ready_name], manager.slots[failed_name]
    live = assignment("running-endpoint")
    account = []
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(side_effect=lambda: list(account)))
    monkeypatch.setattr(manager.adapter, "assign", AsyncMock(return_value=session_state(live.endpoint)))
    await start_slot(logged_in, ready_name)
    await finish(ready)
    external = assignment("external-endpoint")
    account.extend([live, external])
    monkeypatch.setattr(manager.adapter, "assign", AsyncMock(side_effect=classify(TooManyAssignmentsError())))
    await start_slot(logged_in, failed_name)
    await finish(failed)
    assert failed.state == "ERROR" and failed.error == "too_many_assignments"
    assert ready.state == "READY" and ready.active_endpoint == live.endpoint
    assert ready.tunnel.state == TunnelState.CONNECTED
    assert [entry["endpoint"] for entry in manager.orphans] == [external.endpoint]
    assert [entry["endpoint"] for entry in await manager.scan_orphans()] == [external.endpoint]
    manager.adapter.unassign.assert_not_awaited()


async def test_llama_logs_route_only_to_text_agent(logged_in, manager, monkeypatch):
    for name, slot in manager.slots.items():
        logs = AsyncMock(return_value={"text": f"{name} log", "next_offset": 13})
        monkeypatch.setattr(slot, "agent", SimpleNamespace(logs=logs, close=AsyncMock()))

    for params in ({"stream": "llama"}, {"stream": "llama", "slot": "text"}):
        response = await logged_in.get(f"{API}/logs", params=params | {"offset": 3, "limit": 10})
        assert response.status_code == 200 and response.json()["text"] == "text log"
    for stream, slot in (("llama", "image"), ("comfyui", "text")):
        response = await logged_in.get(f"{API}/logs", params={"stream": stream, "slot": slot})
        assert response.status_code == 422
        assert response.json()["error"] == "invalid_log_stream_for_slot"
    assert manager.slots["text"].agent.logs.await_args_list == [call("llama", 3, 10)] * 2
    manager.slots["image"].agent.logs.assert_not_awaited()


async def test_legacy_image_state_migration_is_idempotent(manager):
    legacy = manager.settings.state_dir / "active_agent.json"
    legacy.write_text(json.dumps({"endpoint": "legacy-active", "agent_token": "a" * 64}))
    values = {"active_endpoint": "legacy-active", "vm_armed_endpoint": "legacy-active",
              "uncleaned_endpoint": "legacy-unclean", "slot:text:active_endpoint": "already-text"}
    manager.repo.update_state(values)

    for _ in range(2):
        restarted = session_manager.RuntimeCoordinator(manager.settings, manager.repo, manager.presets, manager.adapter)
        image, text = restarted.slots.values()
        assert image.active_endpoint == image.vm_armed_endpoint == "legacy-active"
        assert image.uncleaned_endpoint == "legacy-unclean"
        assert text.active_endpoint == "already-text" and text.uncleaned_endpoint is None
        for key in ("active_endpoint", "vm_armed_endpoint", "uncleaned_endpoint"):
            assert manager.repo.get(f"slot:image:{key}") == values[key]
        assert manager.repo.get("active_endpoint") is None
        assert manager.repo.get("vm_armed_endpoint") is None
        # A compatibility mirror is maintained for the image cleanup warning.
        assert manager.repo.get("uncleaned_endpoint") == "legacy-unclean"
        assert not legacy.exists() and not text.agent_file.exists()
        assert image._saved_token("legacy-active") == "a" * 64
        assert stat.S_IMODE(image.agent_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("explicit", [False, True])
async def test_text_adopt_rekeys_only_text_agent(logged_in, manager, workers, monkeypatch, explicit):
    text = manager.slots["text"]
    local = assignment("managed-text")
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[local]))
    monkeypatch.setattr(text, "_check_health", AsyncMock())
    manager.adapter.short_exec.side_effect = [
        json.dumps({"created_by": "my-colab", "driver": "llama_cpp", "slot": "text", "preset_id": PRESETS["text"]}),
        "",
    ]
    path = f"{API}/orphans/{local.endpoint}"
    probe = await logged_in.post(f"{path}/probe")
    assert probe.json()["classification"] == "recoverable_managed"
    assert probe.json()["metadata"]["slot"] == "text"
    wrong = await logged_in.post(f"{path}/adopt", params={"slot": "image"})
    assert wrong.status_code == 409 and wrong.json()["error"] == "slot_driver_mismatch"
    manager.adapter.short_exec.assert_awaited_once()
    response = await logged_in.post(f"{path}/adopt", params={"slot": "text"} if explicit else {})
    assert response.status_code == 202
    await finish(text)
    assert text.state == "READY" and text.vm_armed_endpoint == local.endpoint
    assert manager.state == "IDLE" and not manager.agent_file.exists()
    assert text.session["driver"] == "llama_cpp" and text.session["preset_id"] == PRESETS["text"]
    rekey = manager.adapter.short_exec.await_args
    assert rekey.args[0].endpoint == local.endpoint
    assert rekey.args[1].startswith("expected_driver = 'llama_cpp'\n")
    assert text._saved_token(local.endpoint) == rekey.kwargs["stdin"]
    assert text.tunnel.open.await_args.args[1:] == (8190, rekey.kwargs["stdin"])
    assert not manager.orphans


async def test_ready_text_slot_cannot_receive_proxy_traffic(logged_in, manager, workers, application, monkeypatch):
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager.adapter, "assign", AsyncMock(return_value=session_state("text-only")))
    await start_slot(logged_in, "text")
    await finish(manager.slots["text"])

    def reject(request):
        pytest.fail(f"Proxy unexpectedly contacted a loopback upstream: {request.url}")

    proxy = application.state.proxy
    await proxy.client.aclose()
    proxy.client = httpx.AsyncClient(transport=httpx.MockTransport(reject), trust_env=False)
    response = await logged_in.get("/", headers={"Accept": "text/html"})
    assert response.status_code == 200 and 'id="gate-status"' in response.text
    response = await logged_in.get("/")
    assert response.status_code == 503
    assert response.json()["state"] == "IDLE"


async def test_sqlite_write_failures_still_unassign_and_release_allocation_owner(
        logged_in, manager, workers, monkeypatch):
    image, text = manager.slots.values()
    repo = manager.repo
    orig_save = repo.save_session
    orig_update = repo.update_state
    orig_audit = repo.audit
    fail_image_writes = False
    image_assigning = asyncio.Event()
    release_image = asyncio.Event()
    text_queued = asyncio.Event()
    orig_acquire = manager.acquire_allocation

    async def acquire_slot(name):
        if name == "text":
            text_queued.set()
        await orig_acquire(name)

    def flaky_save(session, *, state_values=None):
        if fail_image_writes and session.get("slot") == "image":
            raise sqlite3.OperationalError("database is locked")
        return orig_save(session, state_values=state_values)

    def flaky_update(values, *, remove=()):
        if fail_image_writes and values.get("assign_baseline_slot") != "text" and (
            any(k.startswith("slot:image:") or (k in ("assign_baseline", "assign_baseline_slot")
                                                and manager.alloc_owner != "text")
                for k in (*values.keys(), *remove))
        ):
            raise sqlite3.OperationalError("database is locked")
        return orig_update(values, remove=remove)

    def flaky_audit(action, subject=None, details=None):
        if fail_image_writes and subject == "leaked-image":
            raise sqlite3.OperationalError("database is locked")
        return orig_audit(action, subject=subject, details=details)

    async def assign(name, *_):
        nonlocal fail_image_writes
        if manager.alloc_owner == "image":
            image_assigning.set()
            await release_image.wait()
            # Trigger continuous SQLite errors starting right at _record_endpoint + _fail_start + _cleanup.
            fail_image_writes = True
            return session_state("leaked-image").model_copy(update={"name": name})
        return session_state("healthy-text").model_copy(update={"name": name})

    monkeypatch.setattr(manager, "acquire_allocation", acquire_slot)
    monkeypatch.setattr(repo, "save_session", flaky_save)
    monkeypatch.setattr(repo, "update_state", flaky_update)
    monkeypatch.setattr(repo, "audit", flaky_audit)
    monkeypatch.setattr(manager.adapter, "assign", assign)
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager.adapter, "lookup_assignment", AsyncMock(return_value=None))

    try:
        await start_slot(logged_in, "image")
        await asyncio.wait_for(image_assigning.wait(), 3)
        await start_slot(logged_in, "text")
        await asyncio.wait_for(text_queued.wait(), 3)
        assert manager.alloc_owner == "image"
    finally:
        release_image.set()

    await finish(image)
    await finish(text)

    assert manager.alloc_owner is None
    assert image.state == "ERROR"
    assert image.active_endpoint is None
    assert manager.adapter.unassign.await_args_list == [call("leaked-image")]
    # The queued text slot must not be stuck waiting on alloc_owner.
    assert text.state == "READY"
    assert text.active_endpoint == "healthy-text"

    # Now verify _record_endpoint preserves in-memory endpoint AND _stop still unassigns under total SQLite failure.
    monkeypatch.setattr(repo, "save_session", lambda *a, **kw: (_ for _ in ()).throw(
        sqlite3.OperationalError("database is locked")))
    monkeypatch.setattr(repo, "update_state", lambda *a, **kw: (_ for _ in ()).throw(
        sqlite3.OperationalError("database is locked")))
    monkeypatch.setattr(repo, "audit", lambda *a, **kw: (_ for _ in ()).throw(
        sqlite3.OperationalError("database is locked")))

    text._record_endpoint("reassigned-text")
    assert text.active_endpoint == "reassigned-text"
    assert text.session["endpoint"] == "reassigned-text"
    manager.alloc_owner = "text"
    assert (await logged_in.post(f"{API}/slots/text/stop", json={"flush_outputs": False})).status_code == 202
    await finish(text)

    assert manager.alloc_owner is None
    assert text.active_endpoint is None
    assert text.state == "IDLE"
    assert manager.adapter.unassign.await_args_list == [call("leaked-image"), call("reassigned-text")]


async def test_sqlite_failure_while_holding_allocation_owner_unblocks_other_slot(
        logged_in, manager, workers, monkeypatch):
    image, text = manager.slots.values()
    repo = manager.repo
    orig_save = repo.save_session
    orig_update = repo.update_state
    orig_audit = repo.audit
    image_in_alloc = asyncio.Event()
    release_image = asyncio.Event()
    text_queued = asyncio.Event()
    orig_acquire = manager.acquire_allocation

    async def acquire_slot(name):
        if name == "text":
            text_queued.set()
        await orig_acquire(name)

    async def list_assignments():
        if manager.alloc_owner == "image":
            image_in_alloc.set()
            await release_image.wait()
        return []

    def fail_image_save(session, *, state_values=None):
        if session.get("slot") == "image" and manager.alloc_owner == "image":
            raise sqlite3.OperationalError("database is locked")
        return orig_save(session, state_values=state_values)

    def fail_image_update(values, *, remove=()):
        if manager.alloc_owner == "image":
            raise sqlite3.OperationalError("database is locked")
        return orig_update(values, remove=remove)

    def fail_image_audit(action, subject=None, details=None):
        if manager.alloc_owner == "image":
            raise sqlite3.OperationalError("database is locked")
        return orig_audit(action, subject=subject, details=details)

    monkeypatch.setattr(manager, "acquire_allocation", acquire_slot)
    monkeypatch.setattr(manager.adapter, "list_assignments", list_assignments)
    monkeypatch.setattr(manager.adapter, "assign", AsyncMock(return_value=session_state("text-ok")))
    monkeypatch.setattr(repo, "save_session", fail_image_save)
    monkeypatch.setattr(repo, "update_state", fail_image_update)
    monkeypatch.setattr(repo, "audit", fail_image_audit)

    try:
        await start_slot(logged_in, "image")
        await asyncio.wait_for(image_in_alloc.wait(), 3)
        await start_slot(logged_in, "text")
        await asyncio.wait_for(text_queued.wait(), 3)
        assert manager.alloc_owner == "image"
    finally:
        release_image.set()

    await finish(image)
    await finish(text)

    assert manager.alloc_owner is None
    assert image.state == "ERROR"
    assert text.state == "READY"
    assert text.active_endpoint == "text-ok"
