"""Single-flight scheduling, mocked Colab assignment, and cleanup."""

import asyncio
import json
import signal
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
import requests
from colab_cli.client import (
    Accelerator, Assignment, AssignmentVariant, GetAssignmentResponse, ListedAssignment, Shape, Variant,
)
from colab_cli.state import SessionState

from app.core.logging import redact
from app.models.schemas import AuthState, LifecycleState
from app.services import colab_adapter as adapter_module
from app.services import _assign_worker, session_manager
from app.services.colab_adapter import ColabAdapter, ColabError, classify

from conftest import API, install_session

pytestmark = pytest.mark.anyio
START = f"{API}/session/start"
RUN_ASSIGN_SUBPROCESS = ColabAdapter._subprocess


def assignment(endpoint="offline-assignment", gpu="T4"):
    return ListedAssignment(
        accelerator=Accelerator(gpu), endpoint=endpoint, variant=AssignmentVariant.GPU,
        machineShape=Shape.STANDARD,
        runtimeProxyInfo={"token": "synthetic-proxy-token", "url": "https://example.invalid/",
                          "tokenExpiresInSeconds": 600},
    )


def owned_assignment(endpoint="offline-assignment", token="synthetic-proxy-token"):
    return Assignment(
        endpoint=endpoint,
        runtimeProxyInfo={"token": token, "url": "https://example.invalid/", "tokenExpiresInSeconds": 600},
    )


def session_state(endpoint="offline-assignment"):
    return SessionState(name="offline-session", endpoint=endpoint, token="synthetic-proxy-token",
                        url="https://example.invalid/", token_expires_at=datetime.now(timezone.utc))


@pytest.fixture
def no_wait(monkeypatch):
    sleep = asyncio.sleep
    delays = []
    now = 0

    async def yield_briefly(delay):
        nonlocal now
        delays.append(delay)
        now += delay
        await sleep(0)

    monkeypatch.setattr(session_manager.asyncio, "sleep", yield_briefly)
    monkeypatch.setattr(session_manager, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    return delays


@pytest.fixture
def use_fake_worker(monkeypatch, manager):
    """Preserve allocation, DB, and lifecycle transitions, replacing VM operations."""
    vm = SimpleNamespace(
        bootstrap=AsyncMock(return_value={"job_id": "unused"}), close=AsyncMock(),
    )

    async def open_tunnel(*args):
        manager.agent = vm

    async def await_ready(run_id, job_id):
        await manager._mark_ready(run_id)

    monkeypatch.setattr(manager.adapter, "ensure_ssh_key", AsyncMock())
    monkeypatch.setattr(manager.adapter, "upload_files", AsyncMock())
    monkeypatch.setattr(manager.adapter, "short_exec", AsyncMock())
    monkeypatch.setattr(manager, "_open_tunnel", open_tunnel)
    monkeypatch.setattr(manager, "_await_ready", await_ready)
    monkeypatch.setattr(manager.syncer, "start", AsyncMock())
    return vm


async def test_five_simultaneous_starts_are_single_flight(logged_in, manager, monkeypatch, no_wait):
    allocating = asyncio.Event()

    async def wait_for_cancel(*args):
        allocating.set()
        await asyncio.Future()

    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager.adapter, "lookup_assignment", AsyncMock(return_value=None))
    assign = AsyncMock(side_effect=wait_for_cancel)
    monkeypatch.setattr(manager.adapter, "assign", assign)
    responses = await asyncio.gather(*(logged_in.post(START, json={"preset_id": "pure-comfyui"}) for _ in range(5)))
    assert sorted(response.status_code for response in responses) == [202, 409, 409, 409, 409]
    await asyncio.wait_for(allocating.wait(), 2)
    assert manager.state == LifecycleState.ALLOCATING
    assign.assert_awaited_once()


@pytest.mark.parametrize(("gpu", "expected"), [
    ("L4", False), ("G4", False), ("H100", False), ("T4", True), ("A100", True), ("CPU", True),
])
async def test_high_ram_support_at_both_assignment_boundaries(gpu, expected, logged_in, manager,
                                                               use_fake_worker, monkeypatch):
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    assign = AsyncMock(return_value=session_state())
    monkeypatch.setattr(manager.adapter, "assign", assign)

    response = await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu": gpu, "high_mem": True})
    assert response.status_code == 202
    await manager.operation
    assert manager.state == LifecycleState.READY
    assert assign.await_args.args[1:3] == (gpu, expected)
    assert manager.session["high_mem"] is expected

    result = assignment()
    mock_client = SimpleNamespace(assign=Mock(return_value=result), session=SimpleNamespace(close=Mock()))
    monkeypatch.setattr(_assign_worker, "open_client", Mock(return_value=mock_client))
    for key in ("COLAB_CLI_ASSIGN_RETRIES", "COLAB_CLI_REQUEST_TIMEOUT"):
        monkeypatch.setenv(key, "offline-test")
    _assign_worker.assign({"gpu": gpu, "high_mem": True, "name": "offline-session",
                           "public_api": False, "notebook_hash": str(uuid4())})
    assert mock_client.assign.call_args.kwargs["shape"] == (Shape.HIGH_RAM if expected else Shape.STANDARD)


@pytest.mark.parametrize(("status", "expected_gpus", "expected_sleep"), [
    (503, ["A100", "A100", "L4"], [5, 2, 6]), (400, ["A100", "L4"], []),
])
async def test_gpu_fallback_retries_only_transient_errors(status, expected_gpus, expected_sleep, logged_in,
                                                          manager, use_fake_worker, monkeypatch, no_wait):
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager.adapter, "lookup_assignment", AsyncMock(return_value=None))
    failures = [ColabError("synthetic_assignment_error", status)] * (len(expected_gpus) - 1)
    assign = AsyncMock(side_effect=[*failures, session_state()])
    monkeypatch.setattr(manager.adapter, "assign", assign)
    response = await logged_in.post(START, json={"preset_id": "pure-comfyui",
                                                "gpu_candidates": ["A100", "L4"], "high_mem": True})
    assert response.status_code == 202
    await manager.operation
    assert manager.state == LifecycleState.READY
    assert [args.args[1] for args in assign.await_args_list] == expected_gpus
    assert [args.args[2] for args in assign.await_args_list] == [gpu == "A100" for gpu in expected_gpus]
    assert no_wait == expected_sleep
    assert manager.session["gpu"] == "L4"


@pytest.mark.parametrize(("status", "auth_state", "scan"), [
    (412, AuthState.OK, True), (401, AuthState.EXPIRED, False),
])
async def test_assignment_aborts_and_surfaces_colab_state(status, auth_state, scan, logged_in,
                                                          manager, monkeypatch):
    existing = assignment()
    listing = AsyncMock(return_value=[existing])
    monkeypatch.setattr(manager.adapter, "list_assignments", listing)
    assign = AsyncMock(side_effect=ColabError("synthetic_assignment_error", status))
    monkeypatch.setattr(manager.adapter, "assign", assign)
    response = await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu_candidates": ["A100", "L4"]})
    assert response.status_code == 202
    await manager.operation
    assign.assert_awaited_once()
    assert manager.state == LifecycleState.ERROR
    assert manager.auth_state == auth_state
    assert listing.await_count == (2 if scan else 1)
    assert [orphan["endpoint"] for orphan in manager.orphans] == ([existing.endpoint] if scan else [])


async def test_read_timeout_recovers_new_runtime_without_second_assign(logged_in, manager,
                                                                      use_fake_worker, monkeypatch, no_wait):
    existing, new = assignment("preexisting"), assignment()
    monkeypatch.setattr(manager.adapter, "list_assignments",
                        AsyncMock(side_effect=[[existing], *([[existing, new]] * 4)]))
    seen_nbh = []

    async def timed_out_assign(name, gpu, high_mem, notebook_hash):
        seen_nbh.append(notebook_hash)
        raise classify(requests.exceptions.ReadTimeout())

    async def lookup(gpu, high_mem, notebook_hash):
        return owned_assignment(new.endpoint) if seen_nbh and notebook_hash == seen_nbh[0] else None

    assign = AsyncMock(side_effect=timed_out_assign)
    monkeypatch.setattr(manager.adapter, "assign", assign)
    monkeypatch.setattr(manager.adapter, "lookup_assignment", lookup)
    assert (await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu": "T4"})).status_code == 202
    await manager.operation
    assign.assert_awaited_once()
    assert manager.state == LifecycleState.READY
    assert manager.active_endpoint == new.endpoint
    assert manager.adapter.store.get(manager.session["name"]).endpoint == new.endpoint


@pytest.mark.parametrize("cleanup_succeeds", [True, False])
async def test_fallback_reconciles_late_assignments(logged_in, manager, use_fake_worker, monkeypatch, no_wait,
                                                    cleanup_succeeds):
    old, selected, ghost = (assignment("preexisting"), assignment("selected-l4", "L4"),
                            assignment("late-a100", "A100"))
    list_assignments = AsyncMock(side_effect=[[old], [old], [old], [old, selected], [old, selected],
                                              [old, selected, ghost], [old, selected]])
    monkeypatch.setattr(manager.adapter, "list_assignments", list_assignments)
    unassign = AsyncMock(side_effect=None if cleanup_succeeds else ColabError("unassign_failed", 503))
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    calls = []
    a100_nbh = None

    async def assign(name, gpu, high_mem, notebook):
        nonlocal a100_nbh
        assert manager.repo.get("assign_baseline") == [old.endpoint]
        calls.append(gpu)
        if gpu == "A100":
            a100_nbh = notebook
            raise ColabError("colab_read_timeout", 504)
        return session_state(selected.endpoint)

    async def lookup(gpu, high_mem, notebook):
        if gpu == "A100" and notebook == a100_nbh and list_assignments.await_count >= 6:
            return owned_assignment(ghost.endpoint)
        return None

    monkeypatch.setattr(manager.adapter, "assign", assign)
    monkeypatch.setattr(manager.adapter, "lookup_assignment", lookup)
    assert (await logged_in.post(START, json={"preset_id": "pure-comfyui",
                                            "gpu_candidates": ["A100", "L4"]})).status_code == 202
    await manager.operation
    assert calls == ["A100", "A100", "L4"]
    assert no_wait == [5, 2, 6]
    assert list_assignments.await_count == 6
    assert manager.state == LifecycleState.READY
    assert manager.active_endpoint == selected.endpoint
    unassign.assert_awaited_once_with(ghost.endpoint)
    assert manager.repo.get("assign_baseline") == (None if cleanup_succeeds else [old.endpoint])
    assert manager.repo.get("uncleaned_endpoint") == (None if cleanup_succeeds else ghost.endpoint)
    assert manager.snapshot()["billing_warning"] is (not cleanup_succeeds)
    if not cleanup_succeeds:
        assert (await logged_in.get(f"{API}/orphans", params={"refresh": "true"})).status_code == 200
        assert manager.repo.get("assign_baseline") is None
        assert manager.uncleaned_endpoint is None
        assert manager.active_endpoint == selected.endpoint


async def test_startup_detects_residual_assignment_baseline(logged_in, manager, monkeypatch):
    old, ghost = assignment("preexisting"), assignment("late-ghost")
    manager.repo.put("assign_baseline", [old.endpoint])
    restarted = session_manager.SessionManager(manager.settings, manager.repo, manager.presets, manager.adapter,
                                               manager.tunnel, manager.syncer, manager.events)
    now = 100
    monkeypatch.setattr(session_manager, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(side_effect=[[old, ghost], [old, ghost], [], []]))
    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    async with manager.events.subscribe() as queue:
        await restarted.startup()
        kind, alert = queue.get_nowait()
    assert kind == "orphan_alert"
    assert alert["billing_warning"] is True
    assert {item["endpoint"] for item in alert["orphans"]} == {old.endpoint, ghost.endpoint}
    unassign.assert_not_awaited()
    assert restarted.snapshot()["billing_warning"]
    await restarted.scan_orphans()
    assert manager.repo.get("uncleaned_endpoint") == ghost.endpoint
    await restarted.scan_orphans()
    assert not restarted.orphans
    assert restarted.snapshot()["billing_warning"]
    now += 8
    await restarted.scan_orphans()
    assert not restarted.snapshot()["billing_warning"]
    assert manager.repo.get("assign_baseline") is None


@pytest.mark.parametrize(("preset", "tokens"), [
    ("pure-comfyui", {}), ("sdxl-base", {"HF_TOKEN": "offline-hf-token"}),
    ("flux1-dev-gguf", {"HF_TOKEN": "offline-hf-token"}),
])
async def test_bootstrap_only_sends_needed_tokens(preset, tokens, logged_in, manager, use_fake_worker, monkeypatch):
    monkeypatch.setitem(manager.settings.tokens, "HF_TOKEN", "offline-hf-token")
    monkeypatch.setitem(manager.settings.tokens, "CIVITAI_TOKEN", "offline-civitai-token")
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager.adapter, "assign", AsyncMock(return_value=session_state()))
    assert (await logged_in.post(START, json={"preset_id": preset})).status_code == 202
    await manager.operation
    assert manager.state == LifecycleState.READY
    assert use_fake_worker.bootstrap.await_args.args[-1] == tokens


async def test_cancel_terminates_assignment_worker_and_reconciles_ghosts(logged_in, manager,
                                                                        monkeypatch, no_wait):
    old, ghost = assignment("external-before-start"), assignment("ghost-after-cancel")
    monkeypatch.setattr(manager.adapter, "list_assignments",
                        AsyncMock(side_effect=[[old], [old, ghost], [old], [old]]))
    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    started = asyncio.Event()
    captured_nbh = None

    async def communicate(payload):
        nonlocal captured_nbh
        data = json.loads(payload)
        assert data["gpu"] == "T4"
        captured_nbh = data["notebook_hash"]
        started.set()
        await asyncio.Future()

    async def lookup(gpu, high_mem, notebook_hash):
        if str(notebook_hash) == captured_nbh and not unassign.await_count:
            return owned_assignment(ghost.endpoint)
        return None

    monkeypatch.setattr(manager.adapter, "lookup_assignment", lookup)

    process = SimpleNamespace(pid=81234, returncode=None, communicate=communicate, wait=AsyncMock(return_value=-15))

    def kill_group(pid, sig):
        assert pid == process.pid
        process.returncode = -sig

    kill = Mock(side_effect=kill_group)
    monkeypatch.setattr(adapter_module.os, "killpg", kill)
    create = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(manager.adapter, "_subprocess", RUN_ASSIGN_SUBPROCESS.__get__(manager.adapter))
    assert (await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu": "T4"})).status_code == 202
    await asyncio.wait_for(started.wait(), 2)
    assert (await logged_in.post(f"{API}/session/cancel")).status_code == 202
    await manager.operation
    assert create.await_args.args[1:] == ("-m", "app.services._assign_worker", "assign")
    kill.assert_called_once_with(process.pid, signal.SIGTERM)
    unassign.assert_awaited_once_with(ghost.endpoint)
    assert no_wait == [2, 6]
    assert manager.state == LifecycleState.IDLE
    assert not manager.snapshot()["billing_warning"]


async def test_unassign_retry_exhaustion_preserves_billing_warning(logged_in, manager, monkeypatch, no_wait):
    session = install_session(manager)
    attempt = AsyncMock(side_effect=ColabError("synthetic_unassign_failure", 503))
    monkeypatch.setattr(manager.adapter, "_call", attempt)
    assert (await logged_in.post(f"{API}/session/stop")).status_code == 202
    await manager.operation
    status = (await logged_in.get(f"{API}/status")).json()
    assert status["state"] == "ERROR"
    assert status["billing_warning"] is True
    assert status["uncleaned_endpoint"] == session["endpoint"]
    assert manager.repo.get("uncleaned_endpoint") == session["endpoint"]
    assert attempt.await_count == 4
    assert no_wait == [1, 2, 3]


async def test_active_runtime_loss_requires_two_consecutive_clean_checks(logged_in, manager, monkeypatch):
    session = install_session(manager)
    endpoint = assignment(session["endpoint"])
    manager.adapter.store.add(SessionState.model_validate(session_state(endpoint.endpoint).model_dump() |
                                                          {"name": session["name"]}))
    checks = AsyncMock(side_effect=[[], ColabError("temporary", 503), [], [endpoint], [], []])
    monkeypatch.setattr(manager.adapter, "list_assignments", checks)
    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "unassign", unassign)
    for expected_code in (200, 503, 200, 200, 200):
        response = await logged_in.get(f"{API}/orphans", params={"refresh": "true"})
        assert response.status_code == expected_code
        assert manager.state == LifecycleState.READY
    assert (await logged_in.get(f"{API}/orphans", params={"refresh": "true"})).status_code == 200
    if manager.operation:
        await manager.operation
    assert manager.state == LifecycleState.IDLE
    assert manager.adapter.store.get(session["name"]) is None
    assert manager.repo.get("active_endpoint") is None
    assert manager.repo.get_session(session["id"])["stopped_at"] is not None
    assert not manager.snapshot()["billing_warning"]
    unassign.assert_not_awaited()


async def test_orphan_probe_adopt_and_destroy(logged_in, manager, use_fake_worker, monkeypatch):
    managed, external = assignment("managed"), assignment("external")
    manager.uncleaned_endpoint = external.endpoint
    manager.repo.put("uncleaned_endpoint", external.endpoint)
    monkeypatch.setitem(manager.settings.tokens, "HF_TOKEN", "offline-hf-token")
    manager.agent_file.write_text(json.dumps({"endpoint": managed.endpoint, "agent_token": "a" * 64}))
    monkeypatch.setattr(manager.adapter, "list_assignments", AsyncMock(return_value=[managed, external]))
    manager.adapter.short_exec.side_effect = [
        '{"created_by":"my-colab","driver":"comfyui","token":"synthetic secret"}', "null",
    ]
    use_fake_worker.status = AsyncMock(return_value={"phase": "BOOTSTRAPPING"})
    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "unassign", unassign)

    base = f"{API}/orphans"
    response = await logged_in.get(base, params={"refresh": "true"})
    assert {item["endpoint"]: item["classification"] for item in response.json()["orphans"]} == {
        "managed": "recoverable_managed", "external": "external_unknown",
    }
    probed = (await logged_in.post(f"{base}/managed/probe")).json()
    assert probed["classification"] == "recoverable_managed"
    assert probed["metadata"] == {"created_by": "my-colab", "driver": "comfyui"}
    assert (await logged_in.post(f"{base}/external/probe")).json()["classification"] == "external_unknown"
    assert all(invocation.kwargs == {"record": False}
               for invocation in manager.adapter.short_exec.await_args_list)
    assert (await logged_in.post(f"{base}/external/adopt")).status_code == 409
    assert (await logged_in.post(f"{base}/managed/adopt")).status_code == 202
    await manager.operation
    assert manager.active_endpoint == "managed"
    assert manager.state == LifecycleState.READY
    assert manager.repo.get("uncleaned_endpoint") == external.endpoint
    assert use_fake_worker.bootstrap.await_args.args[-1] == {}
    assert (await logged_in.post(f"{base}/managed/destroy")).status_code == 409
    assert (await logged_in.post(f"{base}/external/destroy")).status_code == 200
    assert unassign.await_args_list == [call("external")]
    assert not manager.orphans


async def test_lookup_assignment_checks_notebook_hash_and_redacts_token(manager, monkeypatch):
    nbh = uuid4()
    secret_token = "synthetic-lookup-secret-token"
    mock_client = SimpleNamespace(_get_assignment=Mock(side_effect=[
        GetAssignmentResponse(acc="L4", nbh="encoded", token="xsrf", variant=Variant.GPU),
        owned_assignment("owned-ep", token=secret_token),
    ]))

    async def fake_call(operation, *args):
        return operation(mock_client, *args)

    monkeypatch.setattr(manager.adapter, "_call", fake_call)
    assert await manager.adapter.lookup_assignment("L4", True, nbh) is None
    found = await manager.adapter.lookup_assignment("L4", True, nbh)
    assert found is not None and found.endpoint == "owned-ep"
    assert mock_client._get_assignment.call_args_list == [
        call(nbh, variant=Variant.GPU, accelerator=Accelerator.L4, shape=Shape.STANDARD),
        call(nbh, variant=Variant.GPU, accelerator=Accelerator.L4, shape=Shape.STANDARD),
    ]
    assert secret_token not in redact(f"token={secret_token}")


async def test_read_timeout_does_not_adopt_or_unassign_external_web_runtime(
        logged_in, manager, monkeypatch, no_wait):
    preexisting = assignment("preexisting")
    external_web = assignment("external-web-t4", "T4")
    monkeypatch.setattr(manager.adapter, "list_assignments",
                        AsyncMock(side_effect=[[preexisting], *([[preexisting, external_web]] * 5)]))
    monkeypatch.setattr(manager.adapter, "lookup_assignment", AsyncMock(return_value=None))
    assign = AsyncMock(side_effect=classify(requests.exceptions.ReadTimeout()))
    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "assign", assign)
    monkeypatch.setattr(manager.adapter, "unassign", unassign)

    assert (await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu": "T4"})).status_code == 202
    await manager.operation

    assign.assert_awaited_once()
    unassign.assert_not_awaited()
    assert manager.active_endpoint is None
    assert manager.state == LifecycleState.ERROR
    assert manager.error == "ambiguous_assignment"
    assert manager.snapshot()["billing_warning"] is True
    assert manager.repo.get("assign_baseline") == [preexisting.endpoint]
    orphans = {item["endpoint"]: item["classification"] for item in manager.orphans}
    assert orphans[external_web.endpoint] == "external_unknown"


async def test_read_timeout_adopts_only_owned_runtime_when_external_also_appears(
        logged_in, manager, use_fake_worker, monkeypatch, no_wait):
    preexisting = assignment("preexisting")
    external_web = assignment("external-web-t4", "T4")
    owned = assignment("owned-new-t4", "T4")
    captured = []

    async def timed_out_assign(name, gpu, high_mem, notebook_hash):
        captured.append(notebook_hash)
        raise classify(requests.exceptions.ReadTimeout())

    async def lookup(gpu, high_mem, notebook_hash):
        return owned_assignment(owned.endpoint) if captured and notebook_hash == captured[0] else None

    unassign = AsyncMock()
    monkeypatch.setattr(manager.adapter, "list_assignments",
                        AsyncMock(side_effect=[[preexisting], *([[preexisting, external_web, owned]] * 4)]))
    monkeypatch.setattr(manager.adapter, "assign", timed_out_assign)
    monkeypatch.setattr(manager.adapter, "lookup_assignment", lookup)
    monkeypatch.setattr(manager.adapter, "unassign", unassign)

    assert (await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu": "T4"})).status_code == 202
    await manager.operation

    assert manager.state == LifecycleState.READY
    assert manager.active_endpoint == owned.endpoint
    unassign.assert_not_awaited()
    assert manager.snapshot()["billing_warning"] is True
    assert manager.repo.get("assign_baseline") == [preexisting.endpoint]
    assert any(item["endpoint"] == external_web.endpoint and item["classification"] == "external_unknown"
               for item in manager.orphans)


@pytest.mark.parametrize("with_owned_ghost", [False, True])
async def test_cancel_preserves_external_web_runtime_and_only_unassigns_owned_ghost(
        logged_in, manager, monkeypatch, no_wait, with_owned_ghost):
    preexisting = assignment("preexisting")
    external_web = assignment("external-web-runtime", "T4")
    owned_ghost = assignment("owned-ghost-runtime", "T4")
    started = asyncio.Event()
    captured_nbh = None
    unassign = AsyncMock()

    async def slow_assign(name, gpu, high_mem, notebook_hash):
        nonlocal captured_nbh
        captured_nbh = notebook_hash
        started.set()
        await asyncio.Future()

    def current_listing():
        items = [preexisting, external_web]
        if with_owned_ghost and not unassign.await_count:
            items.append(owned_ghost)
        return items

    calls = 0

    async def list_assignments():
        nonlocal calls
        calls += 1
        return [preexisting] if calls == 1 else current_listing()

    async def lookup(gpu, high_mem, notebook_hash):
        if with_owned_ghost and notebook_hash == captured_nbh and not unassign.await_count:
            return owned_assignment(owned_ghost.endpoint)
        return None

    monkeypatch.setattr(manager.adapter, "assign", slow_assign)
    monkeypatch.setattr(manager.adapter, "list_assignments", list_assignments)
    monkeypatch.setattr(manager.adapter, "lookup_assignment", lookup)
    monkeypatch.setattr(manager.adapter, "unassign", unassign)

    assert (await logged_in.post(START, json={"preset_id": "pure-comfyui", "gpu": "T4"})).status_code == 202
    await asyncio.wait_for(started.wait(), 2)
    assert (await logged_in.post(f"{API}/session/cancel")).status_code == 202
    await manager.operation

    if with_owned_ghost:
        assert unassign.await_args_list == [call(owned_ghost.endpoint)]
    else:
        unassign.assert_not_awaited()
    assert manager.snapshot()["billing_warning"] is True
    assert manager.repo.get("assign_baseline") == [preexisting.endpoint]
    assert {item["endpoint"]: item["classification"] for item in manager.orphans} == {
        external_web.endpoint: "external_unknown",
    }
