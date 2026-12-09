"""Per-slot lifecycle and account-wide assignment reconciliation."""
from __future__ import annotations

import asyncio
from asyncio import current_task as _current_task
import contextlib
import json
import logging
import re
import secrets
import shutil
import sqlite3
import time
from uuid import UUID, uuid4

import httpx
from colab_cli.state import SessionState
from fastapi import HTTPException

from app.core.config import HIGH_MEM_SUPPORTED, private_write
from app.core.events import EventBus
from app.core.logging import redact
from app.drivers.registry import DRIVERS, DRIVER_SLOT, SLOTS, SLOT_DEFAULT_DRIVER, SLOT_DEFAULT_PRESET, SLOT_PREFIX
from app.models.schemas import AuthState, LifecycleState as State, TunnelState
from worker.bootstrap_comfyui import (
    DOMAINS, DOWNLOAD_ERRORS, SUBDIRS, download_host, reject_secret_query,
    sanitize_display_url, token_name, validate_model_path_bytes,
)
from .colab_adapter import ColabError
from .tunnel_manager import TunnelManager
from .vm_agent_client import VMAgentClient, VMAgentError

logger = logging.getLogger(__name__)
PROVISIONING = {State.ALLOCATING, State.BOOTSTRAPPING, State.DOWNLOADING, State.STARTING}
RUNNING = {State.READY, State.BUSY}
RETRYABLE_ASSIGN = {502, 503, 504}
WORKER_NAMES = ("watchdog.py", "vm_agent.py", "bootstrap_comfyui.py", "bootstrap_llama.py")
ACTIVE_DOWNLOADS = {"queued", "downloading", "verifying", "cancelling"}
DOWNLOAD_STATES = ACTIVE_DOWNLOADS | {"done", "error", "cancelled"}
DOWNLOAD_FIELDS = {
    "id", "path", "display_url", "overwrite", "sha256", "size_bytes", "state",
    "bytes_downloaded", "total_bytes", "speed_bps", "percent", "created_at", "started_at",
    "finished_at", "error_code", "error",
}
DOWNLOAD_HTTP_ERRORS = {
    400: {"invalid_request", "invalid_download_url", "url_secret_query_forbidden", "invalid_model_path", "invalid_tokens"},
    404: {"download_not_found"},
    409: {"runtime_not_ready", "download_queue_full", "download_path_conflict", "download_id_conflict",
          "file_exists", "download_already_finished"},
    413: {"body_too_large"},
}
LEGACY_DOWNLOADS = object()
PROBE_CODE = """
import json
from pathlib import Path
meta = Path('/tmp/my_colab_meta.json')
print(json.dumps(json.loads(meta.read_text()) if meta.is_file() else None))
"""


def gpu_name(assignment):
    value = assignment.accelerator.value
    return value if value != "NONE" else "CPU"


def clean_downloads(values):
    items = []
    for raw in values[:40]:
        if not isinstance(raw, dict):
            continue
        item = {key: value for key, value in raw.items()
                if key in DOWNLOAD_FIELDS and (value is None or type(value) in (str, int, float, bool))}
        state = item.get("state")
        if state not in DOWNLOAD_STATES or not isinstance(item.get("id"), str):
            continue
        for key in ("bytes_downloaded", "total_bytes", "speed_bps", "percent", "size_bytes",
                    "created_at", "started_at", "finished_at"):
            value = item.get(key)
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= 2**53):
                item.pop(key)
        if "error" in item:
            item["error"] = redact(item["error"][:2048]) if isinstance(item["error"], str) else None
        if "error_code" in item and item["error_code"] not in DOWNLOAD_ERRORS:
            item["error_code"] = None
        if "display_url" in item:
            url = re.split(r"[?#]", item["display_url"], maxsplit=1)[0] if isinstance(item["display_url"], str) else ""
            try:
                download_host(url)
                item["display_url"] = sanitize_display_url(url)
            except ValueError:
                item["display_url"] = None
        items.append(item)
    return items


def clean_vm_disk(value):
    if isinstance(value, dict):
        total, free = value.get("total_bytes"), value.get("free_bytes")
        if type(total) is int and type(free) is int and 0 <= free <= total:
            return {"total_bytes": total, "free_bytes": free}
    return None


class SlotManager:
    def __init__(self, coordinator, slot, tunnel, syncer):
        self.coordinator = coordinator
        self.slot = slot
        self.settings = coordinator.settings
        self.repo = coordinator.repo
        self.presets = coordinator.presets
        self.adapter = coordinator.adapter
        self.events = coordinator.events
        self.tunnel = tunnel
        self.syncer = syncer
        self.lifecycle_lock = asyncio.Lock()
        self.download_lock = asyncio.Lock()
        self.download_revision = 0
        self._reset_downloads()
        self.state = State.IDLE
        self.session = None
        self.run_id = None
        self.operation = None
        self.agent = None
        self.pre_assign_endpoints = None
        self.assign_baseline = None
        self.pending_assignments = []
        self.startup_baseline_check_after = 0
        self.assignment_pending = False
        self.active_endpoint = self.repo.get(self._key("active_endpoint"))
        self.vm_armed_endpoint = self.repo.get(self._key("vm_armed_endpoint"))
        self._uncleaned_endpoint = self.repo.get(self._key("uncleaned_endpoint"))
        self.agent_file = self.settings.state_dir / f"active_agent_{slot}.json"
        self.adopting_endpoint = None
        self.missing_assignment = None
        self.watchdog = None
        self.metrics = None
        self.job = None
        self.last_activity = time.monotonic()
        self.extend_until = 0
        self.last_keepalive = float("-inf")
        self.error = None
        self.pre_cleanup_hook = None

    def _key(self, key):
        return f"slot:{self.slot}:{key}"

    @property
    def driver(self):
        return DRIVERS[self.session["driver"] if self.session else SLOT_DEFAULT_DRIVER[self.slot]]

    @property
    def uncleaned_endpoint(self):
        ghost = self.coordinator.uncleaned_ghost_endpoint if self.assign_baseline is not None else None
        return self._uncleaned_endpoint or ghost

    @uncleaned_endpoint.setter
    def uncleaned_endpoint(self, endpoint):
        self._uncleaned_endpoint = endpoint
        self.coordinator.persist_uncleaned(self)

    def _ongoing(self):
        return self.operation is not None and not self.operation.done()

    def _billing_warning(self):
        return self.coordinator.billing_warning()

    def _clear_uncleaned(self, endpoint):
        if endpoint is not None:
            if self._uncleaned_endpoint == endpoint:
                self.uncleaned_endpoint = None
            if self.assign_baseline is not None and self.coordinator.uncleaned_ghost_endpoint == endpoint:
                self.coordinator.set_ghost(self, None)

    def _drop_pending_assignment(self, notebook_hash):
        target = str(notebook_hash)
        self.pending_assignments = [
            item for item in self.pending_assignments if item["notebook_hash"] != target
        ]

    def _clear_assign_baseline(self):
        had_baseline = self.assign_baseline is not None
        self.assign_baseline = None
        self.startup_baseline_check_after = 0
        self.pending_assignments.clear()
        if had_baseline:
            try:
                self.repo.update_state({}, remove=("assign_baseline", "assign_baseline_slot"))
            except sqlite3.Error:
                logger.warning("Failed to clear assign baseline for slot %s", self.slot, exc_info=True)

    def _bootstrap_tokens(self, preset, manifest):
        names = set(preset.requires_tokens)
        names.update(token_name(download_host(model["url"])) for model in manifest.get("models", []))
        return {name: value for name, value in self.settings.tokens.items() if name in names}

    def snapshot(self):
        return {
            "slot": self.slot, "driver": self.driver.id, "default_preset_id": SLOT_DEFAULT_PRESET[self.slot],
            "state": self.state, "tunnel_state": self.tunnel.state, "session": self.session,
            "watchdog": self.watchdog, "job": self.job, "run_id": self.run_id, "metrics": self.metrics,
            "uncleaned_endpoint": self.uncleaned_endpoint, "error": self.error,
            "model_downloads": self.model_downloads, "downloads_supported": self.downloads_supported,
            "vm_disk": self.vm_disk,
        }

    def transition(self, run_id, state, error=None):
        if self.run_id != run_id:
            return False
        self.state, self.error = state, error
        if self.session:
            self.session.update(state=state, error=error)
            self.repo.save_session(self.session)
        self.events.publish("state_changed", {"slot": self.slot, "state": state, "tunnel_state": self.tunnel.state,
                                             "run_id": run_id, "error": error, "billing_warning": self._billing_warning(),
                                             "uncleaned_endpoint": self.uncleaned_endpoint})
        return True

    def _transition_best_effort(self, run_id, state, error=None):
        try:
            return self.transition(run_id, state, error)
        except sqlite3.Error:
            logger.warning("Failed to persist session transition for slot %s -> %s", self.slot, state, exc_info=True)
            if self.run_id != run_id:
                return False
            self.state, self.error = state, error
            if self.session:
                self.session.update(state=state, error=error)
            self.events.publish("state_changed", {"slot": self.slot, "state": state, "tunnel_state": self.tunnel.state,
                                                 "run_id": run_id, "error": error, "billing_warning": self._billing_warning(),
                                                 "uncleaned_endpoint": self.uncleaned_endpoint})
            return True

    async def start(self, request):
        preset = self.presets.get(request.preset_id)
        driver = DRIVERS[preset.driver]
        if driver.slot != self.slot or request.slot not in (None, self.slot):
            raise HTTPException(422, "slot_driver_mismatch")
        if any(not self.settings.tokens.get(name) for name in preset.requires_tokens):
            raise HTTPException(422, "preset_tokens_missing")
        overrides = request.overrides.model_dump(exclude_none=True) if request.overrides else {}
        overrides.update(request.model_dump(exclude={"preset_id", "name", "overrides", "slot"}, exclude_none=True))
        if "ctx_size" in overrides and driver.id != "llama_cpp":
            raise HTTPException(422, "ctx_size_requires_llama_cpp")
        gpus = [overrides["gpu"]] if overrides.get("gpu") else overrides.get("gpu_candidates", preset.gpu_candidates)
        run_id = str(uuid4())
        now = time.time()
        session = {
            "id": run_id, "name": request.name or f"{SLOT_PREFIX[self.slot]}{run_id[:8]}", "endpoint": None,
            "slot": self.slot,
            "preset_id": preset.id, "driver": preset.driver, "gpu": None, "high_mem": False,
            "state": self.state, "created_at": now, "ready_at": None, "stopped_at": None, "error": None,
            "idle_seconds": overrides.get("idle_seconds", preset.idle_seconds or driver.default_idle_seconds or self.settings.idle_seconds),
            "ttl_seconds": overrides.get("ttl_seconds", preset.ttl_seconds or driver.default_ttl_seconds or self.settings.ttl_seconds),
        }
        if "ctx_size" in overrides:
            session["ctx_size"] = overrides["ctx_size"]
        async with self.lifecycle_lock:
            if self._ongoing() or self.active_endpoint or self._billing_warning() or self.state not in {State.IDLE, State.ERROR}:
                raise HTTPException(409, "session_active")
            previous = (self.session, self.run_id, self.state, self.error)
            self.session, self.run_id = session, run_id
            self.job = self.watchdog = self.metrics = self.error = None
            self._reset_downloads()
            self.pre_assign_endpoints = None
            self.pending_assignments = []
            self.assignment_pending = False
            try:
                self.transition(run_id, State.ALLOCATING)
            except Exception:
                self.session, self.run_id, self.state, self.error = previous
                raise
            self.operation = asyncio.create_task(self._start(run_id, preset, tuple(dict.fromkeys(gpus)),
                                                             overrides.get("high_mem", preset.high_mem)))
        return {"accepted": True, "run_id": run_id, "session_id": session["id"]}

    async def _start(self, run_id, preset, gpus, high_mem):
        cancelled = False
        try:
            await self.coordinator.acquire_allocation(self.slot)
            assignments = await self.adapter.list_assignments()
            self.pre_assign_endpoints = {item.endpoint for item in assignments}
            self.coordinator.auth_state = AuthState.OK
            name = self.session["name"]
            if self.adapter.store_get(name) is not None:
                raise ColabError("session_name_exists", 409)
            self.assign_baseline = sorted(self.pre_assign_endpoints | self.coordinator.tracked_endpoints(except_slot=self.slot))
            self.repo.update_state({"assign_baseline": self.assign_baseline, "assign_baseline_slot": self.slot})
            state, uncertain = await self._allocate(name, gpus, high_mem)
            if state.endpoint in self.coordinator.tracked_endpoints(except_slot=self.slot):
                raise ColabError("runtime_already_tracked", 409)
            self._record_endpoint(state.endpoint)
            if uncertain:
                await self._reconcile(self.pre_assign_endpoints, keep=state.endpoint)
            else:
                self._clear_assign_baseline()
            self.assignment_pending = False
            await self.coordinator.release_allocation(self.slot)
            self.transition(run_id, State.BOOTSTRAPPING)
            driver = DRIVERS[preset.driver]
            token = secrets.token_hex(32)
            redact.register(token)
            private_write(self.agent_file, json.dumps({"endpoint": state.endpoint, "agent_token": token}))
            await self.adapter.ensure_ssh_key()
            files = {fname: self.settings.root / "worker" / fname for fname in WORKER_NAMES}
            await self.adapter.upload_files(state, files, token)
            code = self._launch_code(driver, self.session, self.settings.vm_idle_buffer_seconds)
            await self.adapter.short_exec(state, code)
            self._mark_vm_armed(state.endpoint)
            await self._open_tunnel(state, driver, token)
            manifest = self._manifest(preset)
            self.job = await self.agent.bootstrap(self.session["id"], driver.runner, manifest,
                                                  self._bootstrap_tokens(preset, manifest))
            await self._await_ready(run_id, self.session["id"])
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            await self._fail_start(run_id, exc)
        finally:
            handed_off = (
                cancelled and self.state == State.STOPPING
                and self.operation is not None
                and self.operation is not _current_task()
                and not self.operation.done()
            )
            if not handed_off:
                await self.coordinator.release_allocation(self.slot)

    def _manifest(self, preset):
        ctx_size = self.session.get("ctx_size")
        overrides = {"ctx_size": ctx_size} if ctx_size is not None else {}
        return self.driver.manifest(preset, self.session["gpu"], **overrides)

    @staticmethod
    def _launch_code(driver, session, vm_buffer):
        worker_path = "/content/.my_colab"
        idle = session["idle_seconds"] + vm_buffer
        watchdog_args = [
            "--idle-seconds", str(idle), "--max-lifetime-seconds", str(session["ttl_seconds"]),
            "--paused-phase-max-seconds", "1800",
        ]
        if driver.queue_path:
            watchdog_args.extend(["--comfyui-queue-url", f"http://127.0.0.1:{driver.remote_service_port}{driver.queue_path}"])
        if driver.llama_slots_path:
            watchdog_args.extend(["--llama-slots-url", f"http://127.0.0.1:{driver.remote_service_port}{driver.llama_slots_path}"])
        for path in driver.watch_log_paths:
            watchdog_args.extend(["--watch-log-path", path])
        return f"""
import json, os, subprocess, sys, time
from pathlib import Path
Path('/tmp/my_colab_phase').write_text('BOOTSTRAPPING')
NIL = subprocess.DEVNULL
env = {{key: value for key, value in os.environ.items() if key not in ('HF_TOKEN', 'CIVITAI_TOKEN')}}
watchdog = subprocess.Popen([sys.executable, '{worker_path}/watchdog.py', *{watchdog_args!r}],
    stdin=NIL, stdout=NIL, stderr=NIL, start_new_session=True, env=env)
agent = subprocess.Popen([sys.executable, '{worker_path}/vm_agent.py', '--host', '127.0.0.1',
    '--port', '8189', '--token-file', '/tmp/my_colab_agent.token'],
    stdin=NIL, stdout=NIL, stderr=NIL, start_new_session=True, env=env)
Path('/tmp/my_colab_meta.json').write_text(json.dumps({{
    'created_by': 'my-colab', 'session_id': {session['id']!r}, 'driver': {driver.id!r},
    'slot': {session.get('slot', driver.slot)!r}, 'preset_id': {session['preset_id']!r}, 'name': {session['name']!r},
    'created_at': {session['created_at']!r},
    'watchdog_pid': watchdog.pid, 'agent_pid': agent.pid,
}}))
print(json.dumps({{'watchdog_pid': watchdog.pid, 'agent_pid': agent.pid}}))
"""

    async def _allocate(self, name, gpus, high_mem):
        uncertain = False
        for gpu in gpus:
            high = high_mem and gpu in HIGH_MEM_SUPPORTED
            self.session.update(gpu=gpu, high_mem=high)
            self.repo.save_session(self.session)
            notebook_hash = uuid4()
            spec = {"gpu": gpu, "high_mem": high, "notebook_hash": str(notebook_hash)}
            for attempt in range(2):
                if spec not in self.pending_assignments:
                    self.pending_assignments.append(spec)
                self.assignment_pending = True
                try:
                    state = await self.adapter.assign(name, gpu, high, notebook_hash)
                except ColabError as exc:
                    if exc.status == 400:
                        if attempt == 0:
                            self._drop_pending_assignment(spec["notebook_hash"])
                        self.assignment_pending = uncertain
                        break
                    if exc.status not in RETRYABLE_ASSIGN:
                        if exc.status in {401, 403, 412}:
                            if attempt == 0:
                                self._drop_pending_assignment(spec["notebook_hash"])
                            self.assignment_pending = uncertain
                        raise
                    uncertain = True
                    excluded = self.pre_assign_endpoints | self.coordinator.tracked_endpoints(except_slot=self.slot)
                    stored = self.adapter.store_get(name)
                    if stored is not None and stored.endpoint not in excluded:
                        self._drop_pending_assignment(spec["notebook_hash"])
                        return stored, uncertain
                    owned = None
                    try:
                        owned = await self.adapter.lookup_assignment(gpu, high, notebook_hash)
                    except ColabError as lookup_exc:
                        if lookup_exc.status in {401, 403}:
                            raise lookup_exc from None
                        logger.warning("Assignment lookup by notebook_hash failed for slot %s (%s)",
                                       self.slot, lookup_exc.code)
                    if owned is not None and owned.endpoint not in excluded:
                        self._drop_pending_assignment(spec["notebook_hash"])
                        try:
                            assignments = await self.adapter.list_assignments()
                        except ColabError:
                            assignments = ()
                        listed = next((item for item in assignments if item.endpoint == owned.endpoint), None)
                        if listed is not None:
                            return self.adapter.attach(name, listed), uncertain
                        return self.adapter.attach_assignment(name, gpu, high, owned), uncertain
                    assignments = await self.adapter.list_assignments()
                    new = [item for item in assignments if item.endpoint not in excluded]
                    if new:
                        # Never adopt an unattributed external runtime; abort and alert via orphan scan.
                        raise ColabError("ambiguous_assignment", 502)
                    if attempt == 0:
                        await asyncio.sleep(5)
                else:
                    self._drop_pending_assignment(spec["notebook_hash"])
                    return state, uncertain
        raise ColabError("gpu_candidates_exhausted", 503)

    def _mark_vm_armed(self, endpoint):
        self.vm_armed_endpoint = endpoint
        try:
            self.repo.put(self._key("vm_armed_endpoint"), endpoint)
        except sqlite3.Error:
            logger.warning("Failed to persist armed endpoint for slot %s", self.slot, exc_info=True)

    def _clear_active(self):
        self.active_endpoint = self.vm_armed_endpoint = None
        self.missing_assignment = None
        try:
            self.repo.update_state({}, remove=tuple(
                self._key(key) for key in ("active_endpoint", "vm_armed_endpoint", "ctx_size")
            ))
        except sqlite3.Error:
            logger.warning("Failed to clear active runtime state for slot %s", self.slot, exc_info=True)
        self.agent_file.unlink(missing_ok=True)

    def _record_endpoint(self, endpoint):
        self.active_endpoint = endpoint
        if self.session is not None:
            self.session.update(endpoint=endpoint, slot=self.slot)
        values = {self._key("active_endpoint"): endpoint}
        if self.session and self.session.get("ctx_size") is not None:
            values[self._key("ctx_size")] = self.session["ctx_size"]
        try:
            if self.session is not None:
                self.repo.save_session(self.session, state_values=values)
            else:
                self.repo.update_state(values)
        except sqlite3.Error:
            logger.warning("Failed to persist active endpoint for slot %s", self.slot, exc_info=True)

    async def _open_tunnel(self, state, driver, token):
        await self.tunnel.open(state, driver.remote_service_port, token)
        self.agent = VMAgentClient(self.tunnel.agent_port, token)

    async def _await_ready(self, run_id, job_id):
        deadline = time.monotonic() + 1950
        while self.run_id == run_id and time.monotonic() < deadline:
            try:
                data = await self.agent.status()
            except (httpx.RequestError, httpx.HTTPStatusError):
                await asyncio.sleep(2)
                continue
            self.update_worker(data)
            phase = data.get("phase")
            job = data.get("job")
            if isinstance(job, dict) and job.get("job_id") == job_id:
                if job.get("state") in {"error", "cancelled"}:
                    logger.warning("Bootstrap failed for slot %s (step=%s, error=%s)",
                                   self.slot, job.get("step"), job.get("error"))
                    raise ColabError("bootstrap_failed")
                if phase == State.READY and job.get("state") == "succeeded":
                    try:
                        await self._check_health()
                    except httpx.HTTPError:
                        await asyncio.sleep(2)
                        continue
                    await self._mark_ready(run_id)
                    return
            if phase in {State.BOOTSTRAPPING, State.DOWNLOADING, State.STARTING} and self.state != phase:
                self.transition(run_id, State(phase))
            await asyncio.sleep(2)
        raise ColabError("bootstrap_timeout")

    def update_worker(self, data, *, download_revision=None):
        self.watchdog = data.get("watchdog")
        job = data.get("job")
        if job != self.job:
            self.job = job
            if job:
                self.events.publish("download_progress", {"slot": self.slot, "job": job, "downloads": job.get("downloads", []),
                                                          "run_id": self.run_id})
        if download_revision is not None and download_revision != self.download_revision:
            return
        downloads = data.get("model_downloads")
        if isinstance(downloads, list):
            self._cache_downloads(True, downloads, data.get("vm_disk"))
        elif "model_downloads" not in data:
            self._cache_downloads(False, [], data.get("vm_disk"))
        else:
            self._cache_downloads(self.downloads_supported, self.model_downloads, data.get("vm_disk"))

    def _reset_downloads(self):
        self.model_downloads, self.downloads_supported, self.vm_disk = [], None, None
        self.download_revision += 1

    def _download_snapshot(self):
        return {"run_id": self.run_id, "supported": self.downloads_supported,
                "items": self.model_downloads, "vm_disk": self.vm_disk}

    def _cache_downloads(self, supported, values, disk):
        items, disk = clean_downloads(values), clean_vm_disk(disk)
        before = self._download_snapshot()
        self.downloads_supported, self.model_downloads, self.vm_disk = supported, items, disk
        after = self._download_snapshot()
        if before != after and self.slot == "image":
            self.events.publish("model_downloads", after)

    def has_active_model_download(self):
        return any(item["state"] in ACTIVE_DOWNLOADS for item in self.model_downloads)

    def _download_agent(self, *, list_only=False):
        if self.state not in RUNNING or not self.active_endpoint:
            raise HTTPException(409, "runtime_not_ready")
        if not self.driver.supports_model_downloads:
            raise HTTPException(409, "downloads_unsupported_for_driver")
        if self.agent is None or self.tunnel.state != TunnelState.CONNECTED:
            raise HTTPException(503, "vm_agent_unavailable")
        if not list_only and self.downloads_supported is False:
            raise HTTPException(501, "vm_downloads_unsupported")
        return self.agent

    async def _download_request(self, agent, method, *args):
        run_id = self.run_id
        try:
            data = await getattr(agent, method)(*args)
        except VMAgentError as exc:
            status, code = exc.status_code, exc.error_code
            if status == 404 and code == "not_found":
                if run_id == self.run_id and agent is self.agent and self.state in RUNNING:
                    self.download_revision += 1
                    self._cache_downloads(False, [], self.vm_disk)
                if method == "list_downloads":
                    return LEGACY_DOWNLOADS
                raise HTTPException(501, "vm_downloads_unsupported") from None
            if code in DOWNLOAD_HTTP_ERRORS.get(status, ()):
                raise HTTPException(status, code) from None
            raise HTTPException(503, "vm_agent_unavailable") from None
        except (httpx.HTTPError, RuntimeError, ValueError):
            raise HTTPException(503, "vm_agent_unavailable") from None
        if self.run_id != run_id or agent is not self.agent or self.state not in RUNNING:
            raise HTTPException(409, "runtime_not_ready")
        return data

    def _download_response(self, data, *, mutation=False):
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise HTTPException(503, "vm_agent_unavailable")
        item = clean_downloads([data.get("item")]) if mutation else []
        if mutation and not item:
            raise HTTPException(503, "vm_agent_unavailable")
        self.download_revision += 1
        self._cache_downloads(True, data["items"], data.get("vm_disk", self.vm_disk))
        return {**self._download_snapshot(), "server_ts": time.time(), **({"item": item[0]} if mutation else {})}

    async def list_model_downloads(self):
        async with self.download_lock:
            agent = self._download_agent(list_only=True)
            data = await self._download_request(agent, "list_downloads")
            if data is LEGACY_DOWNLOADS:
                return {**self._download_snapshot(), "server_ts": time.time()}
            return self._download_response(data)

    async def enqueue_model_download(self, req):
        async with self.download_lock:
            agent = self._download_agent()
            try:
                host = download_host(req.url)
                req.url.encode("utf-8")
            except ValueError:
                raise HTTPException(422, "invalid_download_url") from None
            try:
                reject_secret_query(req.url)
            except ValueError:
                raise HTTPException(422, "url_secret_query_forbidden") from None
            try:
                validate_model_path_bytes(req.path)
            except ValueError:
                raise HTTPException(422, "invalid_model_path") from None
            download_id = str(uuid4())
            name = token_name(host)
            tokens = {name: self.settings.tokens[name]} if name in self.settings.tokens else {}
            endpoint = self.active_endpoint
            try:
                data = await self._download_request(agent, "create_download", {
                    **req.model_dump(), "id": download_id, "tokens": tokens,
                })
            finally:
                tokens.clear()
            result = self._download_response(data, mutation=True)
        try:
            # The job was accepted even if the runtime starts stopping while keepalive runs.
            with contextlib.suppress(HTTPException):
                await self.keepalive(notify=True)
        finally:
            self.repo.audit("model_download_queued", endpoint, {
                "id": download_id, "path": req.path, "host": host, "overwrite": req.overwrite,
            })
        return result

    async def cancel_model_download(self, download_id):
        async with self.download_lock:
            agent = self._download_agent()
            result = await self._download_request(agent, "cancel_download", download_id)
            if not isinstance(result, tuple) or len(result) != 2 or result[0] not in (200, 202):
                raise HTTPException(503, "vm_agent_unavailable")
            status, data = result
            data = self._download_response(data, mutation=True)
            self.repo.audit("model_download_cancel", self.active_endpoint, {"id": download_id, "state": data["item"]["state"]})
            return status, data

    async def _check_health(self):
        path = self.driver.health_path
        if path:
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                response = await client.get(f"http://127.0.0.1:{self.tunnel.service_port}{path}")
                response.raise_for_status()

    async def _mark_ready(self, run_id):
        if self.driver.id == "comfyui" and self.syncer is not None:
            await self.syncer.start(self.session, self.tunnel.service_port)
        self.session["ready_at"] = self.session["ready_at"] or time.time()
        self.last_activity = time.monotonic()
        self.extend_until = 0
        self.last_keepalive = float("-inf")
        self.transition(run_id, State.READY)
        try:
            self.repo.audit("session_ready", self.active_endpoint)
        except sqlite3.Error:
            logger.warning("Failed to write session_ready audit for slot %s", self.slot, exc_info=True)

    async def _fail_start(self, run_id, exc):
        error = exc.code if isinstance(exc, ColabError) else "session_start_failed"
        self._auth_error(exc)
        logger.warning("Session start failed (%s)", error)
        self.events.publish("error", {"slot": self.slot, "error": error, "run_id": run_id})
        try:
            self._transition_best_effort(run_id, State.STOPPING, error)
        finally:
            try:
                await self._cleanup(run_id, flush=False, initial_error=error)
            finally:
                await self.coordinator.release_allocation(self.slot)
        if isinstance(exc, ColabError) and (exc.status == 412 or exc.code == "ambiguous_assignment"):
            with contextlib.suppress(ColabError):
                await self.coordinator.scan_orphans()

    def _auth_error(self, exc):
        self.coordinator._auth_error(exc)

    async def cancel(self):
        async with self.lifecycle_lock:
            if not self._ongoing() or self.state in RUNNING | {State.STOPPING}:
                raise HTTPException(409, "nothing_to_cancel")
            old = self.operation
            old.cancel()
            self.state = State.STOPPING
            self.operation = asyncio.create_task(self._stop(self.run_id, old, False, False))
        return {"accepted": True, "run_id": self.run_id}

    async def stop(self, *, force=False, flush=True, expected_run=None):
        async with self.lifecycle_lock:
            if expected_run and expected_run != self.run_id:
                return {"accepted": False, "run_id": self.run_id}
            if self.state == State.STOPPING:
                return {"accepted": True, "run_id": self.run_id}
            if not self.active_endpoint and not self._ongoing():
                raise HTTPException(409, "no_active_session")
            old = self.operation if self._ongoing() else None
            if old:
                old.cancel()
            self.state = State.STOPPING
            self.operation = asyncio.create_task(self._stop(self.run_id, old, force, flush))
        return {"accepted": True, "run_id": self.run_id}

    async def _stop(self, run_id, old, force, flush):
        try:
            try:
                self._transition_best_effort(run_id, State.STOPPING)
            finally:
                if old:
                    await asyncio.gather(old, return_exceptions=True)
        finally:
            try:
                await self._cleanup(run_id, flush and not force)
            finally:
                await self.coordinator.release_allocation(self.slot)

    async def _run_pre_cleanup_hook(self):
        try:
            task = asyncio.ensure_future(self.pre_cleanup_hook())
        except Exception:
            logger.warning("Pre-cleanup hook failed for slot %s", self.slot)
            return

        def report(result):
            if not result.cancelled() and result.exception() is not None:
                logger.warning("Pre-cleanup hook failed for slot %s", self.slot)

        task.add_done_callback(report)
        try:
            _, pending = await asyncio.wait({task}, timeout=3)
            if pending:
                logger.warning("Pre-cleanup hook timed out for slot %s", self.slot)
        finally:
            if not task.done():
                task.cancel()

    async def _cleanup(self, run_id, flush, initial_error=None, *, assignment_missing=False):
        endpoint = self.active_endpoint
        released = not endpoint or assignment_missing
        try:
            try:
                if self.pre_cleanup_hook is not None:
                    await self._run_pre_cleanup_hook()
                if flush and self.syncer is not None and self.syncer.session is not None:
                    try:
                        await self.syncer.flush(timeout=30)
                    except Exception:
                        logger.exception("Output flush failed during runtime cleanup")
                driver = DRIVERS.get(self.session["driver"]) if self.session else None
                if self.agent and not assignment_missing:
                    cancel_downloads = getattr(self.agent, "cancel_all_downloads", None)
                    if cancel_downloads is not None:
                        with contextlib.suppress(httpx.HTTPError, RuntimeError):
                            await cancel_downloads(timeout=2)
                    if self.job and self.job.get("state") == "running":
                        with contextlib.suppress(httpx.HTTPError, RuntimeError):
                            await self.agent.cancel(self.job["job_id"])
                    if driver and driver.pre_stop_hook_name:
                        with contextlib.suppress(httpx.HTTPError, RuntimeError):
                            await self.agent.pre_stop(driver.pre_stop_hook_name)
                if endpoint and assignment_missing:
                    self.adapter.forget_assignment(endpoint)
                elif endpoint:
                    try:
                        await self.adapter.unassign(endpoint)
                        released = True
                    except ColabError as exc:
                        self._auth_error(exc)
                        if self.agent:
                            with contextlib.suppress(httpx.HTTPError, RuntimeError):
                                await self.agent.self_unassign()
                        self.uncleaned_endpoint = endpoint
                if self.assignment_pending and self.pre_assign_endpoints is not None:
                    await self._reconcile(self.pre_assign_endpoints, keep=endpoint)
                elif self.assign_baseline is not None and self.pre_assign_endpoints is not None and not endpoint:
                    self._clear_assign_baseline()
                self.assignment_pending = False
            finally:
                await self._close_connections()
                if released:
                    self._clear_uncleaned(endpoint)
                    self._clear_active()
            self.adopting_endpoint = None
            self.job = self.watchdog = self.metrics = None
            if self.model_downloads or self.downloads_supported is not None or self.vm_disk is not None:
                self._cache_downloads(None, [], None)
            self._reset_downloads()
            if self.session:
                self.session["stopped_at"] = time.time()
            if initial_error == "ambiguous_assignment" and not self._uncleaned_endpoint:
                error = initial_error
            else:
                error = "runtime_cleanup_unconfirmed" if self.uncleaned_endpoint else initial_error
            self._transition_best_effort(run_id, State.ERROR if error else State.IDLE, error)
            if self.state == State.IDLE:
                self.session = None
            try:
                self.repo.audit("session_stop", endpoint, {"error": error})
            except sqlite3.Error:
                logger.warning("Failed to write session_stop audit for slot %s", self.slot, exc_info=True)
        finally:
            await self.coordinator.release_allocation(self.slot)

    async def _reconcile(self, previous, *, keep=None):
        remaining = set()
        released = set()
        confirmed = False
        last_assignments = None
        owned_endpoints = set()
        endpoint_specs = {}
        started = time.monotonic()
        for offset in (0, 2, 8):
            delay = max(0, started + offset - time.monotonic())
            if delay:
                await asyncio.sleep(delay)
            step_confirmed = True
            tracked_other = self.coordinator.tracked_endpoints(except_slot=self.slot)
            excluded = previous | {keep} | tracked_other
            if self.session is not None:
                stored = self.adapter.store_get(self.session["name"])
                if stored is not None and stored.endpoint not in excluded:
                    owned_endpoints.add(stored.endpoint)
            try:
                assignments = await self.adapter.list_assignments()
                last_assignments = assignments
            except ColabError as exc:
                self._auth_error(exc)
                assignments = None
                step_confirmed = False
            round_owned = set()
            for spec in tuple(self.pending_assignments):
                try:
                    found = await self.adapter.lookup_assignment(
                        spec["gpu"], spec["high_mem"], UUID(spec["notebook_hash"]),
                    )
                except ColabError as exc:
                    self._auth_error(exc)
                    step_confirmed = False
                    continue
                if found is not None and found.endpoint not in excluded:
                    owned_endpoints.add(found.endpoint)
                    round_owned.add(found.endpoint)
                    endpoint_specs[found.endpoint] = spec["notebook_hash"]
            if assignments is not None:
                listed_diff = {item.endpoint for item in assignments} - excluded
                owned_candidates = (round_owned | (owned_endpoints & listed_diff)) - excluded
                unconfirmed = listed_diff - owned_endpoints
            else:
                owned_candidates = (round_owned | (owned_endpoints - released)) - excluded
                unconfirmed = set()
            remaining = set(unconfirmed) | set(owned_candidates)
            for endpoint in tuple(sorted(owned_candidates)):
                if endpoint in self.coordinator.tracked_endpoints(except_slot=self.slot):
                    remaining.discard(endpoint)
                    continue
                if endpoint in self.coordinator.destroying:
                    continue
                self.coordinator.destroying.add(endpoint)
                try:
                    await self.adapter.unassign(endpoint)
                except ColabError as exc:
                    self._auth_error(exc)
                else:
                    remaining.discard(endpoint)
                    released.add(endpoint)
                    nbh = endpoint_specs.get(endpoint)
                    if nbh is not None:
                        self._drop_pending_assignment(nbh)
                finally:
                    self.coordinator.destroying.discard(endpoint)
            confirmed = step_confirmed
        cleaned = released - remaining
        if last_assignments is not None:
            by_endpoint = {item.endpoint: item for item in last_assignments}
            kept = [item for item in self.coordinator.orphans
                    if item["endpoint"] not in cleaned and item["endpoint"] not in remaining]
            for endpoint in sorted(remaining):
                if endpoint in by_endpoint:
                    kept.append(self.coordinator._orphan_entry(by_endpoint[endpoint]))
            self.coordinator.orphans = kept
        else:
            self.coordinator.orphans = [item for item in self.coordinator.orphans if item["endpoint"] not in cleaned]
        if remaining or not confirmed:
            self.coordinator.set_ghost(self, min(remaining, default="unknown"))
        else:
            self.coordinator.set_ghost(self, None)
            self._clear_assign_baseline()
        self.coordinator._publish_orphans(self.slot)

    async def _close_connections(self):
        agent, self.agent = self.agent, None
        closers = [self.tunnel.close()]
        if self.syncer is not None:
            closers.append(self.syncer.close())
        if agent is not None:
            closers.append(agent.close())
        results = await asyncio.gather(*closers, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error("Runtime connection close failed for slot %s", self.slot, exc_info=result)

    async def keepalive(self, extend=0, *, notify=True):
        run_id = self.run_id
        if not self.active_endpoint or self.state == State.STOPPING:
            raise HTTPException(409, "no_active_session")
        now = time.monotonic()
        self.last_activity = now
        if extend:
            self.extend_until = max(now + extend, self.extend_until)
        agent = self.agent
        if notify and agent is not None and now - self.last_keepalive >= 30:
            self.last_keepalive = now
            try:
                await agent.keepalive()
            except (httpx.HTTPError, RuntimeError):
                if self.run_id == run_id:
                    self.last_keepalive = float("-inf")
        return {"ok": True, "extend_seconds": extend}

    async def reconnect(self, force):
        if self.state == State.STOPPING or not self.tunnel.target:
            raise HTTPException(409, "no_active_tunnel")
        await self.tunnel.reconnect(force)
        return {"accepted": True, "tunnel_state": self.tunnel.state}

    def _saved_token(self, endpoint):
        try:
            data = json.loads(self.agent_file.read_text())
            token = data.get("agent_token", "")
            if data.get("endpoint") == endpoint and re.fullmatch(r"[0-9a-f]{64}", token):
                redact.register(token)
                return token
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return None

    async def _check_active_assignment(self, active, endpoints):
        run_id, endpoint = active
        async with self.lifecycle_lock:
            if active != (self.run_id, self.active_endpoint) or not endpoint or self.state not in RUNNING:
                return
            if endpoint in endpoints:
                self.missing_assignment = None
            elif self.missing_assignment != active:
                self.missing_assignment = active
            else:
                self._transition_best_effort(run_id, State.STOPPING)
                self.operation = asyncio.create_task(self._cleanup(run_id, flush=False, assignment_missing=True))

    async def adopt(self, endpoint):
        run_id = str(uuid4())
        async with self.lifecycle_lock:
            if self._ongoing() or (self.active_endpoint and self.active_endpoint != endpoint) or endpoint in self.coordinator.destroying:
                raise HTTPException(409, "session_active")
            if self.state not in {State.IDLE, State.ERROR} or endpoint in self.coordinator.tracked_endpoints(except_slot=self.slot):
                raise HTTPException(409, "session_active")
            token = self._saved_token(endpoint)
            if not token and endpoint not in self.coordinator.confirmed_managed:
                raise HTTPException(409, "managed_runtime_probe_required")
            self.run_id = run_id
            self.adopting_endpoint = endpoint
            self.operation = asyncio.create_task(self._adopt(run_id, endpoint, token))
        return {"accepted": True, "run_id": run_id}

    async def _adopt(self, run_id, endpoint, token):
        self.job = self.watchdog = self.metrics = None
        self._reset_downloads()
        self.pre_assign_endpoints = None
        self.pending_assignments = []
        self.assignment_pending = False
        try:
            item = await self.coordinator._find(endpoint)
            name = f"{SLOT_PREFIX[self.slot]}{run_id[:8]}"
            driver = DRIVERS[SLOT_DEFAULT_DRIVER[self.slot]]
            metadata = self.coordinator.probed_metadata.get(endpoint, {})
            self.session = self.repo.session_for_endpoint(endpoint) or {
                "id": run_id, "name": name, "endpoint": endpoint, "slot": self.slot,
                "preset_id": SLOT_DEFAULT_PRESET[self.slot], "driver": driver.id,
                "state": State.BOOTSTRAPPING, "created_at": time.time(), "ready_at": None,
                "idle_seconds": driver.default_idle_seconds or self.settings.idle_seconds,
                "ttl_seconds": driver.default_ttl_seconds or self.settings.ttl_seconds,
            }
            preset_id = metadata.get("preset_id")
            if preset_id and self.session["id"] == run_id:
                with contextlib.suppress(HTTPException):
                    if self.presets.get(preset_id).driver == driver.id:
                        self.session["preset_id"] = preset_id
            if self.session["driver"] != driver.id:
                raise ColabError("slot_driver_mismatch", 422)
            if self.slot == "text" and self.active_endpoint == endpoint:
                ctx_size = self.repo.get(self._key("ctx_size"))
                if ctx_size is not None:
                    self.session["ctx_size"] = ctx_size
            self.session.update(gpu=gpu_name(item), high_mem=item.machine_shape.name == "HIGH_RAM",
                                stopped_at=None, error=None)
            self._record_endpoint(endpoint)
            state = self.adapter.attach(self.session["name"], item)
            self.transition(run_id, State.BOOTSTRAPPING)
            await self.adapter.ensure_ssh_key()
            if token is None:
                token = await self._rekey_agent(state, driver.id)
            await self._open_tunnel(state, driver, token)
            self._mark_vm_armed(endpoint)
            data = await self.agent.status()
            self.update_worker(data)
            if data.get("phase") in {State.READY, State.BUSY}:
                await self._check_health()
                await self._mark_ready(run_id)
            elif self.job:
                await self._await_ready(run_id, self.job["job_id"])
            elif data.get("phase") == State.BOOTSTRAPPING:
                preset = self.presets.get(self.session["preset_id"])
                if any(not self.settings.tokens.get(name) for name in preset.requires_tokens):
                    raise ColabError("preset_tokens_missing")
                manifest = self._manifest(preset)
                job_id = self.session["id"]
                self.job = await self.agent.bootstrap(job_id, driver.runner, manifest,
                                                      self._bootstrap_tokens(preset, manifest))
                await self._await_ready(run_id, job_id)
            else:
                raise ColabError("bootstrap_status_missing")
            self._clear_uncleaned(endpoint)
            self.coordinator.orphans = [entry for entry in self.coordinator.orphans if entry["endpoint"] != endpoint]
            self.coordinator._publish_orphans(self.slot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._auth_error(exc)
            error = "managed_runtime_missing" if isinstance(exc, HTTPException) and exc.status_code == 404 else "adopt_failed"
            if error == "managed_runtime_missing":
                if self.active_endpoint == endpoint:
                    self._clear_active()
                self._clear_uncleaned(endpoint)
            self.events.publish("error", {"slot": self.slot, "error": error, "run_id": run_id})
            if self.active_endpoint == endpoint and self.vm_armed_endpoint != endpoint and token:
                try:
                    self._transition_best_effort(run_id, State.STOPPING, error)
                finally:
                    await self._cleanup(run_id, flush=False, initial_error=error)
            else:
                await self._close_connections()
                self._transition_best_effort(run_id, State.ERROR, error)
        finally:
            self.adopting_endpoint = None

    async def _rekey_agent(self, state, expected_driver="comfyui"):
        # An explicit read-only probe must have identified our marker first.
        # Check it again in the same VM before replacing its loopback agent.
        if expected_driver not in DRIVERS:
            raise ValueError("invalid recovery driver")
        token = secrets.token_hex(32)
        redact.register(token)
        code = "expected_driver = " + repr(expected_driver) + "\n"
        await self.adapter.short_exec(state, code + """
import getpass, json, os, signal, subprocess, sys, time
from pathlib import Path
meta = Path('/tmp/my_colab_meta.json')
data = json.loads(meta.read_text())
agent_path = '/content/.my_colab/vm_agent.py'
if data.get('created_by') != 'my-colab' or data.get('driver') not in ('comfyui', 'llama_cpp') or data.get('driver') != expected_driver:
    raise RuntimeError('managed metadata missing')
if Path('/tmp/my_colab_phase').read_text().strip() not in ('READY', 'BUSY'):
    raise RuntimeError('managed workload is not ready for recovery')
old = data.get('agent_pid')
if isinstance(old, int) and old > 1:
    cmdline = Path(f'/proc/{old}/cmdline')
    if cmdline.exists() and agent_path.encode() in cmdline.read_bytes().split(bytes([0])):
        os.kill(old, signal.SIGTERM)
        for attempt in range(20):
            if not cmdline.exists() or not cmdline.read_bytes():
                break
            time.sleep(0.1)
token_path = '/tmp/my_colab_agent.token'
agent_token = getpass.getpass('Agent bootstrap token: ')
fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'w') as token_file:
    os.fchmod(token_file.fileno(), 0o600)
    token_file.write(agent_token)
del agent_token
try:
    agent = subprocess.Popen([sys.executable, agent_path, '--token-file', token_path],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
except Exception:
    Path(token_path).unlink(missing_ok=True)
    raise
data['agent_pid'] = agent.pid
meta.write_text(json.dumps(data))
""", stdin=token)
        private_write(self.agent_file, json.dumps({"endpoint": state.endpoint, "agent_token": token}))
        return token

    async def startup(self):
        endpoint = self.active_endpoint
        if not endpoint:
            return
        if self.settings.auto_adopt and self._saved_token(endpoint):
            await self.adopt(endpoint)
        elif self.vm_armed_endpoint != endpoint:
            session = self.repo.session_for_endpoint(endpoint)
            if session and session["state"] in PROVISIONING:
                self.session = session
                self.run_id = str(uuid4())
                await self.stop(flush=False)

    async def shutdown(self):
        unarmed_start = self._ongoing() and (
            not self.active_endpoint or self.vm_armed_endpoint != self.active_endpoint
        )
        if self.state == State.STOPPING and self.operation:
            await self.operation
        elif (self.settings.stop_on_shutdown and self.active_endpoint) or unarmed_start:
            await self.stop(force=False, flush=True)
            await self.operation
        elif self._ongoing():
            self.operation.cancel()
            await asyncio.gather(self.operation, return_exceptions=True)
        await self._close_connections()


class RuntimeCoordinator:
    """Own shared Colab account state and route operations to the two runtimes."""

    _IMAGE_PROXY_ATTRS = frozenset({
        "tunnel", "syncer", "lifecycle_lock", "state", "session", "run_id", "operation", "agent",
        "pre_assign_endpoints", "assign_baseline", "pending_assignments", "startup_baseline_check_after",
        "assignment_pending",
        "active_endpoint", "missing_assignment", "vm_armed_endpoint", "agent_file", "watchdog", "metrics",
        "job", "last_activity", "extend_until", "last_keepalive", "error", "pre_cleanup_hook",
        "transition", "update_worker", "_ongoing", "_start", "_allocate", "_open_tunnel", "_await_ready",
        "_mark_ready", "_fail_start", "_cleanup", "_stop", "_reconcile", "_close_connections",
        "_record_endpoint", "_mark_vm_armed", "_clear_active", "_clear_uncleaned", "_clear_assign_baseline",
        "_saved_token", "_rekey_agent", "_bootstrap_tokens", "_check_active_assignment",
        "model_downloads", "downloads_supported", "vm_disk", "has_active_model_download",
        "list_model_downloads", "enqueue_model_download", "cancel_model_download",
    })
    _launch_code = staticmethod(SlotManager._launch_code)

    def __init__(self, settings, repo, presets, adapter, tunnel=None, syncer=None, events=None, *, tunnels=None):
        self.settings, self.repo, self.presets, self.adapter = settings, repo, presets, adapter
        slot_tunnels = dict(tunnels or {})
        if tunnel is not None:
            slot_tunnels.setdefault("image", tunnel)
        existing_tunnel = next(iter(slot_tunnels.values()), None)
        self.events = events if events is not None else getattr(existing_tunnel, "events", None) or EventBus()
        self.auth_state = AuthState.UNKNOWN if adapter.credentials_status() else AuthState.MISSING
        self.ccu = repo.latest_ccu()
        self.orphans = []
        self.confirmed_managed = set()
        self.probed_metadata = {}
        self.destroying = set()
        self.alloc_cond = asyncio.Condition()
        self.scan_lock = asyncio.Lock()
        self.alloc_owner = None
        self.uncleaned_ghost_endpoint = repo.get("uncleaned_ghost_endpoint")
        baseline = repo.get("assign_baseline")
        owner = repo.get("assign_baseline_slot")
        legacy_cleanup = repo.get("uncleaned_endpoint")
        if baseline is not None and owner not in SLOTS:
            owner = "image"
            migrated = {"assign_baseline_slot": owner}
            if (legacy_cleanup is not None and self.uncleaned_ghost_endpoint is None
                    and legacy_cleanup != repo.get("active_endpoint")):
                self.uncleaned_ghost_endpoint = legacy_cleanup
                migrated["uncleaned_ghost_endpoint"] = legacy_cleanup
            repo.update_state(migrated)
        self._migrate_legacy_state(legacy_cleanup)

        self.slots = {}
        for slot in SLOTS:
            local_tunnel = slot_tunnels.get(slot)
            if local_tunnel is None:
                local_tunnel = TunnelManager(settings, adapter, self.events, slot=slot)
            else:
                local_tunnel.slot = slot
                local_tunnel.events = self.events
            self.slots[slot] = SlotManager(self, slot, local_tunnel, syncer if slot == "image" else None)
        if baseline is not None:
            self.slots[owner].assign_baseline = baseline
        self.persist_uncleaned(self.slots["image"])

    def _migrate_legacy_state(self, legacy_cleanup):
        active = self.repo.get("active_endpoint")
        armed = self.repo.get("vm_armed_endpoint")
        values, legacy_keys = {}, []
        cleanup = legacy_cleanup if legacy_cleanup != self.uncleaned_ghost_endpoint else None
        for key, endpoint in (("active_endpoint", active), ("vm_armed_endpoint", armed), ("uncleaned_endpoint", cleanup)):
            if endpoint is not None:
                row = self.repo.session_for_endpoint(endpoint)
                slot = DRIVER_SLOT.get(row["driver"], "image") if row else "image"
                new_key = f"slot:{slot}:{key}"
                if self.repo.get(new_key) is None:
                    values[new_key] = endpoint
                if key != "uncleaned_endpoint":
                    legacy_keys.append(key)
        if values or legacy_keys:
            self.repo.update_state(values, remove=legacy_keys)
        legacy_file = self.settings.state_dir / "active_agent.json"
        try:
            data = json.loads(legacy_file.read_text())
            endpoint = data["endpoint"]
            row = self.repo.session_for_endpoint(endpoint)
            slot = DRIVER_SLOT.get(row["driver"], "image") if row else "image"
            target = legacy_file.with_name(f"active_agent_{slot}.json")
            if not target.exists():
                token = data.get("agent_token", "")
                if not re.fullmatch(r"[0-9a-f]{64}", token):
                    return
                private_write(target, json.dumps({"endpoint": endpoint, "agent_token": token}))
            legacy_file.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def __getattr__(self, name):
        if name in self._IMAGE_PROXY_ATTRS:
            return getattr(self.slots["image"], name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in self._IMAGE_PROXY_ATTRS:
            setattr(self.slots["image"], name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        if name in self._IMAGE_PROXY_ATTRS:
            delattr(self.slots["image"], name)
        else:
            super().__delattr__(name)

    @property
    def uncleaned_endpoint(self):
        return self.slots["image"].uncleaned_endpoint

    @uncleaned_endpoint.setter
    def uncleaned_endpoint(self, endpoint):
        self.slots["image"].uncleaned_endpoint = endpoint

    def persist_uncleaned(self, slot):
        values, remove = {}, []
        keys = {slot._key("uncleaned_endpoint"): slot._uncleaned_endpoint}
        if slot.slot == "image":
            keys["uncleaned_endpoint"] = slot.uncleaned_endpoint
        for key, endpoint in keys.items():
            if endpoint is None:
                remove.append(key)
            else:
                values[key] = endpoint
        try:
            self.repo.update_state(values, remove=remove)
        except sqlite3.Error:
            logger.warning("Failed to persist uncleaned endpoint for slot %s", slot.slot, exc_info=True)

    def set_ghost(self, slot, endpoint):
        self.uncleaned_ghost_endpoint = endpoint
        values, remove = {}, []
        for key, value in (("uncleaned_ghost_endpoint", endpoint),
                           ("uncleaned_endpoint", slot.uncleaned_endpoint if slot.slot == "image" else self.uncleaned_endpoint)):
            if value is None:
                remove.append(key)
            else:
                values[key] = value
        try:
            self.repo.update_state(values, remove=remove)
        except sqlite3.Error:
            logger.warning("Failed to persist ghost endpoint for slot %s", slot.slot, exc_info=True)

    def tracked_endpoints(self, *, except_slot=None, running_only=False):
        return {
            endpoint for name, slot in self.slots.items() if name != except_slot
            for endpoint in (slot.active_endpoint, slot.adopting_endpoint)
            if endpoint and (not running_only or endpoint == slot.adopting_endpoint
                             or slot.state not in {State.IDLE, State.ERROR})
        }

    def billing_warning(self):
        return bool(self.uncleaned_ghost_endpoint or self.orphans or any(
            slot._uncleaned_endpoint or (slot.assign_baseline is not None and self.alloc_owner != slot.slot)
            or (slot.active_endpoint and slot.state in {State.IDLE, State.ERROR} and not slot.adopting_endpoint)
            for slot in self.slots.values()
        ))

    _billing_warning = billing_warning

    async def acquire_allocation(self, slot):
        async with self.alloc_cond:
            await self.alloc_cond.wait_for(lambda: self.alloc_owner is None)
            if self.billing_warning():
                raise ColabError("billing_warning", 409)
            self.alloc_owner = slot

    async def release_allocation(self, slot):
        async with self.alloc_cond:
            if self.alloc_owner == slot:
                self.alloc_owner = None
                self.alloc_cond.notify_all()

    def _auth_error(self, exc):
        if isinstance(exc, ColabError) and exc.status in {401, 403}:
            self.auth_state = AuthState.MISSING if exc.code == "adc_missing" else AuthState.EXPIRED

    def _publish_orphans(self, slot=None):
        self.events.publish("orphan_alert", {"slot": slot, "orphans": self.orphans,
                                             "uncleaned_endpoint": self.uncleaned_endpoint,
                                             "uncleaned_endpoints": self._uncleaned_endpoints(),
                                             "billing_warning": self.billing_warning()})

    def _uncleaned_endpoints(self):
        return {name: slot.uncleaned_endpoint for name, slot in self.slots.items() if slot.uncleaned_endpoint}

    def snapshot(self):
        path = self.settings.outputs_dir
        disk = shutil.disk_usage(path if path.exists() else self.settings.root)
        slots = {name: slot.snapshot() for name, slot in self.slots.items()}
        image = {key: value for key, value in slots["image"].items() if key not in {"slot", "driver", "default_preset_id"}}
        return {
            **image, "server_ts": time.time(), "auth_state": self.auth_state, "ccu": self.ccu,
            "orphans": self.orphans, "disk": {"total_bytes": disk.total, "used_bytes": disk.used, "free_bytes": disk.free},
            "system": {"driver": self.session["driver"] if self.session else None,
                       "auto_adopt": self.settings.auto_adopt, "stop_on_shutdown": self.settings.stop_on_shutdown,
                       "model_subdirs": sorted(SUBDIRS), "download_domains": sorted(DOMAINS),
                       "tokens_configured": {key: key in self.settings.tokens for key in ("HF_TOKEN", "CIVITAI_TOKEN")},
                       "slots_supported": list(SLOTS)},
            "billing_warning": self.billing_warning(), "slots": slots, "uncleaned_endpoints": self._uncleaned_endpoints(),
        }

    async def start(self, request, *, slot=None):
        if slot is not None and request.slot not in (None, slot):
            raise HTTPException(422, "slot_mismatch")
        slot = slot or request.slot or DRIVER_SLOT[self.presets.get(request.preset_id).driver]
        return await self.slots[slot].start(request)

    async def cancel(self, *, slot="image"):
        return await self.slots[slot].cancel()

    async def stop(self, *, force=False, flush=True, expected_run=None, slot="image"):
        return await self.slots[slot].stop(force=force, flush=flush, expected_run=expected_run)

    async def keepalive(self, extend=0, *, notify=True, slot="image"):
        return await self.slots[slot].keepalive(extend, notify=notify)

    async def reconnect(self, force, *, slot="image"):
        return await self.slots[slot].reconnect(force)

    async def refresh_ccu(self):
        try:
            ccu = await self.adapter.ccu_info()
        except ColabError as exc:
            self._auth_error(exc)
            raise
        self.auth_state = AuthState.OK
        self.ccu = {"server_ts": time.time(), **ccu}
        self.repo.add_ccu(self.ccu)
        self.events.publish("metrics", {"ccu": self.ccu})
        return self.ccu

    @staticmethod
    def _ephemeral(item):
        proxy = item.runtime_proxy_info
        return SessionState(name="my-colab-probe", endpoint=item.endpoint, token=proxy.token,
                            url=proxy.url, token_expires_at=proxy.expires_at())

    async def probe(self, endpoint):
        item = await self._find(endpoint)
        data = await self.adapter.short_exec(self._ephemeral(item), PROBE_CODE, record=False)
        try:
            metadata = json.loads(data.splitlines()[-1])
        except (IndexError, ValueError):
            metadata = None
        managed = isinstance(metadata, dict) and metadata.get("created_by") == "my-colab"
        if managed:
            self.confirmed_managed.add(endpoint)
        # Remote JSON is not authoritative for local settings or credentials.
        public_meta = ({key: metadata[key] for key in ("created_by", "session_id", "driver", "slot", "preset_id", "name", "created_at")
                        if key in metadata and isinstance(metadata[key], (str, int, float))} if managed else None)
        if managed:
            self.probed_metadata[endpoint] = public_meta
        else:
            self.confirmed_managed.discard(endpoint)
            self.probed_metadata.pop(endpoint, None)
        await self.scan_orphans()
        return {"endpoint": endpoint, "classification": "recoverable_managed" if managed else "external_unknown",
                "metadata": public_meta}

    async def _find(self, endpoint):
        assignments = await self.adapter.list_assignments()
        for item in assignments:
            if item.endpoint == endpoint:
                return item
        raise HTTPException(404, "runtime_not_found")

    def _ownership(self, endpoint, local):
        if local and local["driver"] in DRIVER_SLOT:
            return DRIVER_SLOT[local["driver"]], local["driver"]
        metadata = self.probed_metadata.get(endpoint, {})
        driver = metadata.get("driver")
        if driver in DRIVER_SLOT:
            return DRIVER_SLOT[driver], driver
        slot = metadata.get("slot")
        if slot in SLOTS:
            return slot, SLOT_DEFAULT_DRIVER[slot]
        for name, manager in self.slots.items():
            if endpoint == manager.active_endpoint or manager._saved_token(endpoint):
                return name, SLOT_DEFAULT_DRIVER[name]
        return None, None

    async def adopt(self, endpoint, *, slot=None):
        owner, _ = self._ownership(endpoint, self.repo.session_for_endpoint(endpoint))
        if slot is not None and owner is not None and slot != owner:
            raise HTTPException(409, "slot_driver_mismatch")
        return await self.slots[owner or slot or "image"].adopt(endpoint)

    def _orphan_entry(self, item):
        endpoint = item.endpoint
        try:
            local = self.repo.session_for_endpoint(endpoint)
        except sqlite3.Error:
            logger.warning("Failed to read session metadata for orphan %s", endpoint, exc_info=True)
            local = None
        slot, driver = self._ownership(endpoint, local)
        managed = endpoint in self.confirmed_managed or bool(slot and self.slots[slot]._saved_token(endpoint))
        return {
            "endpoint": endpoint, "gpu": gpu_name(item),
            "high_mem": item.machine_shape.name == "HIGH_RAM", "slot": slot, "driver": driver,
            "classification": "recoverable_managed" if managed else "external_unknown",
            "name": local["name"] if local else None,
        }

    async def scan_orphans(self, *, settle_baseline=True):
        async with self.scan_lock:
            active = {name: (slot.run_id, slot.active_endpoint) for name, slot in self.slots.items()}
            baseline = {name: slot.assign_baseline for name, slot in self.slots.items()}
            try:
                assignments = await self.adapter.list_assignments()
            except ColabError as exc:
                for name, slot in self.slots.items():
                    if slot.missing_assignment == active[name]:
                        slot.missing_assignment = None
                self._auth_error(exc)
                raise
            self.auth_state = AuthState.OK
            excluded = self.tracked_endpoints(running_only=True)
            allocator = self.slots[self.alloc_owner] if self.alloc_owner is not None else None
            entries = []
            for item in assignments:
                endpoint = item.endpoint
                if endpoint in excluded or (allocator and allocator.assignment_pending
                                            and allocator.pre_assign_endpoints is not None
                                            and endpoint not in allocator.pre_assign_endpoints):
                    continue
                entries.append(self._orphan_entry(item))
            changed = entries != self.orphans
            self.orphans = entries
            endpoints = {item.endpoint for item in assignments}
            for name, slot in self.slots.items():
                await slot._check_active_assignment(active[name], endpoints)
                if settle_baseline and not slot._ongoing() and active[name] == (slot.run_id, slot.active_endpoint):
                    changed |= self._settle_scan(slot, endpoints, baseline[name])
            if changed or not settle_baseline:
                self._publish_orphans()
            return self.orphans

    def _settle_scan(self, slot, endpoints, baseline):
        cleanup = slot.uncleaned_endpoint
        previous_baseline = slot.assign_baseline
        untracked = endpoints - self.tracked_endpoints()
        if baseline is not None and baseline is previous_baseline:
            extra = untracked - set(baseline)
            if extra:
                if self.uncleaned_ghost_endpoint not in extra:
                    self.set_ghost(slot, min(extra))
            elif time.monotonic() >= slot.startup_baseline_check_after:
                self.set_ghost(slot, None)
                slot._clear_assign_baseline()
            elif self.uncleaned_ghost_endpoint not in (None, "unknown"):
                self.set_ghost(slot, None)
        local = slot._uncleaned_endpoint
        if local and local not in endpoints:
            try:
                legacy_baseline = self.repo.get("cleanup_baseline", baseline or []) if local == "unknown" else None
            except sqlite3.Error:
                legacy_baseline = baseline or []
            if legacy_baseline is None or slot.assign_baseline is None and not untracked - set(legacy_baseline):
                slot.uncleaned_endpoint = None
                try:
                    self.repo.discard("cleanup_baseline")
                except sqlite3.Error:
                    logger.warning("Failed to discard legacy cleanup_baseline", exc_info=True)
        active_missing = (slot.active_endpoint is not None and slot.active_endpoint not in endpoints
                          and slot.state in {State.ERROR, State.IDLE})
        if active_missing:
            slot._clear_active()
        return active_missing or cleanup != slot.uncleaned_endpoint or previous_baseline is not slot.assign_baseline

    async def destroy(self, endpoint):
        if endpoint in self.tracked_endpoints(running_only=True) or endpoint in self.destroying:
            raise HTTPException(409, "session_active")
        self.destroying.add(endpoint)
        try:
            await self.adapter.unassign(endpoint)
            for slot in self.slots.values():
                if slot.active_endpoint == endpoint:
                    slot._clear_active()
                slot._clear_uncleaned(endpoint)
            self.confirmed_managed.discard(endpoint)
            self.probed_metadata.pop(endpoint, None)
            self.orphans = [entry for entry in self.orphans if entry["endpoint"] != endpoint]
            self._publish_orphans()
            self.repo.audit("orphan_destroy", endpoint)
        finally:
            self.destroying.discard(endpoint)
        return {"ok": True, "endpoint": endpoint}

    async def startup(self):
        if any(slot.assign_baseline is not None for slot in self.slots.values()):
            # A cancelled allocation may still appear in Colab after process restart.
            for slot in self.slots.values():
                if slot.assign_baseline is not None:
                    slot.startup_baseline_check_after = time.monotonic() + 8
            try:
                await self.scan_orphans(settle_baseline=False)
            except ColabError:
                logger.warning("Could not check the saved assignment baseline at startup")
                self._publish_orphans()
        for slot in self.slots.values():
            await slot.startup()

    async def shutdown(self):
        results = await asyncio.gather(*(slot.shutdown() for slot in self.slots.values()), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result


SessionManager = RuntimeCoordinator
