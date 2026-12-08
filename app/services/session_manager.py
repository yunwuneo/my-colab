"""Single-runtime lifecycle, reconciliation, and managed-runtime recovery."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import shutil
import time
from uuid import uuid4

import httpx
from colab_cli.state import SessionState
from fastapi import HTTPException

from app.core.config import HIGH_MEM_SUPPORTED, private_write
from app.core.logging import redact
from app.drivers.registry import DRIVERS
from app.models.schemas import AuthState, LifecycleState as State, TunnelState
from worker.bootstrap_comfyui import download_host, token_name
from .colab_adapter import ColabError
from .vm_agent_client import VMAgentClient

logger = logging.getLogger(__name__)
PROVISIONING = {State.ALLOCATING, State.BOOTSTRAPPING, State.DOWNLOADING, State.STARTING}
RUNNING = {State.READY, State.BUSY}
RETRYABLE_ASSIGN = {502, 503, 504}
WORKER_NAMES = ("watchdog.py", "vm_agent.py", "bootstrap_comfyui.py")
PROBE_CODE = """
import json
from pathlib import Path
meta = Path('/tmp/my_colab_meta.json')
print(json.dumps(json.loads(meta.read_text()) if meta.is_file() else None))
"""


def gpu_name(assignment):
    value = assignment.accelerator.value
    return value if value != "NONE" else "CPU"


class SessionManager:
    def __init__(self, settings, repo, presets, adapter, tunnel, syncer, events):
        self.settings = settings
        self.repo = repo
        self.presets = presets
        self.adapter = adapter
        self.tunnel = tunnel
        self.syncer = syncer
        self.events = events
        self.lifecycle_lock = asyncio.Lock()
        self.state = State.IDLE
        self.auth_state = AuthState.UNKNOWN if adapter.credentials_status() else AuthState.MISSING
        self.session = None
        self.run_id = None
        self.operation = None
        self.agent = None
        self.pre_assign_endpoints = None
        self.assign_baseline = repo.get("assign_baseline")
        self.startup_baseline_check_after = 0
        self.assignment_pending = False
        self.active_endpoint = repo.get("active_endpoint")
        self.missing_assignment = None
        self.vm_armed_endpoint = repo.get("vm_armed_endpoint")
        self.uncleaned_endpoint = repo.get("uncleaned_endpoint")
        self.agent_file = settings.state_dir / "active_agent.json"
        self.orphans = []
        self.confirmed_managed = set()
        self.destroying = set()
        self.watchdog = None
        self.metrics = None
        self.job = None
        self.ccu = repo.latest_ccu()
        self.last_activity = time.monotonic()
        self.extend_until = 0
        self.last_keepalive = float("-inf")
        self.error = None

    def _ongoing(self):
        return self.operation is not None and not self.operation.done()

    def _billing_warning(self):
        return bool(self.uncleaned_endpoint or self.orphans
                    or self.assign_baseline is not None and not self.assignment_pending
                    or self.active_endpoint and self.state == State.ERROR)

    def _publish_orphans(self):
        self.events.publish("orphan_alert", {"orphans": self.orphans,
                                             "uncleaned_endpoint": self.uncleaned_endpoint,
                                             "billing_warning": self._billing_warning()})

    def _clear_uncleaned(self, endpoint):
        if endpoint is not None and self.uncleaned_endpoint == endpoint:
            self.uncleaned_endpoint = None
            self.repo.discard("uncleaned_endpoint")

    def _clear_assign_baseline(self):
        self.repo.discard("assign_baseline")
        self.assign_baseline = None
        self.startup_baseline_check_after = 0

    def _bootstrap_tokens(self, preset, manifest):
        names = set(preset.requires_tokens)
        names.update(token_name(download_host(model["url"])) for model in manifest.get("models", []))
        return {name: value for name, value in self.settings.tokens.items() if name in names}

    def snapshot(self):
        path = self.settings.outputs_dir
        disk = shutil.disk_usage(path if path.exists() else self.settings.root)
        return {
            "server_ts": time.time(), "state": self.state, "tunnel_state": self.tunnel.state,
            "auth_state": self.auth_state, "session": self.session, "watchdog": self.watchdog, "job": self.job,
            "ccu": self.ccu, "orphans": self.orphans, "run_id": self.run_id, "metrics": self.metrics,
            "disk": {"total_bytes": disk.total, "used_bytes": disk.used, "free_bytes": disk.free},
            "system": {"driver": self.session["driver"] if self.session else None,
                       "auto_adopt": self.settings.auto_adopt, "stop_on_shutdown": self.settings.stop_on_shutdown},
            "billing_warning": self._billing_warning(),
            "uncleaned_endpoint": self.uncleaned_endpoint, "error": self.error,
        }

    def transition(self, run_id, state, error=None):
        if self.run_id != run_id:
            return False
        self.state, self.error = state, error
        if self.session:
            self.session.update(state=state, error=error)
            self.repo.save_session(self.session)
        self.events.publish("state_changed", {"state": state, "tunnel_state": self.tunnel.state,
                                             "run_id": run_id, "error": error, "billing_warning": self._billing_warning(),
                                             "uncleaned_endpoint": self.uncleaned_endpoint})
        return True

    async def start(self, request):
        preset = self.presets.get(request.preset_id)
        if any(not self.settings.tokens.get(name) for name in preset.requires_tokens):
            raise HTTPException(422, "preset_tokens_missing")
        overrides = request.overrides.model_dump(exclude_none=True) if request.overrides else {}
        overrides.update(request.model_dump(exclude={"preset_id", "name", "overrides"}, exclude_none=True))
        gpus = [overrides["gpu"]] if overrides.get("gpu") else overrides.get("gpu_candidates", preset.gpu_candidates)
        run_id = str(uuid4())
        now = time.time()
        session = {
            "id": run_id, "name": request.name or f"my-colab-{run_id[:8]}", "endpoint": None,
            "preset_id": preset.id, "driver": preset.driver, "gpu": None, "high_mem": False,
            "state": self.state, "created_at": now, "ready_at": None, "stopped_at": None, "error": None,
            "idle_seconds": overrides.get("idle_seconds", preset.idle_seconds or self.settings.idle_seconds),
            "ttl_seconds": overrides.get("ttl_seconds", preset.ttl_seconds or self.settings.ttl_seconds),
        }
        async with self.lifecycle_lock:
            if self._ongoing() or self.active_endpoint or self._billing_warning() or self.state not in {State.IDLE, State.ERROR}:
                raise HTTPException(409, "session_active")
            self.session, self.run_id = session, run_id
            self.job = self.watchdog = self.metrics = self.error = None
            self.pre_assign_endpoints = None
            self.assignment_pending = False
            self.operation = asyncio.create_task(self._start(run_id, preset, tuple(dict.fromkeys(gpus)),
                                                             overrides.get("high_mem", preset.high_mem)))
        return {"accepted": True, "run_id": run_id, "session_id": session["id"]}

    async def _start(self, run_id, preset, gpus, high_mem):
        try:
            self.pre_assign_endpoints = {item.endpoint for item in await self.adapter.list_assignments()}
            self.auth_state = AuthState.OK
            self.transition(run_id, State.ALLOCATING)
            name = self.session["name"]
            if self.adapter.store.get(name) is not None:
                raise ColabError("session_name_exists", 409)
            self.assign_baseline = sorted(self.pre_assign_endpoints)
            self.repo.put("assign_baseline", self.assign_baseline)
            state, uncertain = await self._allocate(name, gpus, high_mem)
            self._record_endpoint(state.endpoint)
            if uncertain:
                await self._reconcile(self.pre_assign_endpoints, keep=state.endpoint)
            else:
                self._clear_assign_baseline()
            self.assignment_pending = False
            self.transition(run_id, State.BOOTSTRAPPING)
            driver = DRIVERS[preset.driver]
            token = secrets.token_hex(32)
            redact.register(token)
            private_write(self.agent_file, json.dumps({"endpoint": state.endpoint, "agent_token": token}))
            await self.adapter.ensure_ssh_key()
            files = {name: self.settings.root / "worker" / name for name in WORKER_NAMES}
            await self.adapter.upload_files(state, files, token)
            code = self._launch_code(driver, self.session, self.settings.vm_idle_buffer_seconds)
            await self.adapter.short_exec(state, code)
            self._mark_vm_armed(state.endpoint)
            await self._open_tunnel(state, driver, token)
            manifest = driver.manifest(preset, self.session["gpu"])
            self.job = await self.agent.bootstrap(self.session["id"], driver.runner, manifest,
                                                  self._bootstrap_tokens(preset, manifest))
            await self._await_ready(run_id, self.session["id"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._fail_start(run_id, exc)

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
    'preset_id': {session['preset_id']!r}, 'name': {session['name']!r},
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
            for attempt in range(2):
                self.assignment_pending = True
                try:
                    return await self.adapter.assign(name, gpu, high, notebook_hash), uncertain
                except ColabError as exc:
                    if exc.status == 400:
                        self.assignment_pending = uncertain
                        break
                    if exc.status not in RETRYABLE_ASSIGN:
                        if exc.status in {401, 403, 412}:
                            self.assignment_pending = uncertain
                        raise
                    uncertain = True
                    assignments = await self.adapter.list_assignments()
                    new = [item for item in assignments if item.endpoint not in self.pre_assign_endpoints]
                    matching = [item for item in new if gpu_name(item) == gpu]
                    if len(new) == len(matching) == 1:
                        return self.adapter.attach(name, matching[0]), uncertain
                    if new:
                        raise ColabError("ambiguous_assignment", 502)
                    if attempt == 0:
                        await asyncio.sleep(5)
        raise ColabError("gpu_candidates_exhausted", 503)

    def _mark_vm_armed(self, endpoint):
        self.vm_armed_endpoint = endpoint
        self.repo.put("vm_armed_endpoint", endpoint)

    def _clear_active(self):
        self.active_endpoint = self.vm_armed_endpoint = None
        self.missing_assignment = None
        self.repo.discard("active_endpoint")
        self.repo.discard("vm_armed_endpoint")
        self.agent_file.unlink(missing_ok=True)

    def _record_endpoint(self, endpoint):
        self.active_endpoint = endpoint
        self.session["endpoint"] = endpoint
        self.repo.put("active_endpoint", endpoint)
        self.repo.save_session(self.session)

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
                    raise ColabError("bootstrap_failed")
                if phase == State.READY and job.get("state") == "succeeded":
                    await self._mark_ready(run_id)
                    return
            if phase in {State.BOOTSTRAPPING, State.DOWNLOADING, State.STARTING} and self.state != phase:
                self.transition(run_id, State(phase))
            await asyncio.sleep(2)
        raise ColabError("bootstrap_timeout")

    def update_worker(self, data):
        self.watchdog = data.get("watchdog")
        job = data.get("job")
        if job != self.job:
            self.job = job
            if job:
                self.events.publish("download_progress", {"job": job, "downloads": job.get("downloads", []),
                                                          "run_id": self.run_id})

    async def _mark_ready(self, run_id):
        if self.session["driver"] == "comfyui":
            await self.syncer.start(self.session, self.tunnel.service_port)
        self.session["ready_at"] = self.session["ready_at"] or time.time()
        self.last_activity = time.monotonic()
        self.extend_until = 0
        self.last_keepalive = float("-inf")
        self.transition(run_id, State.READY)
        self.repo.audit("session_ready", self.active_endpoint)

    async def _fail_start(self, run_id, exc):
        error = exc.code if isinstance(exc, ColabError) else "session_start_failed"
        self._auth_error(exc)
        logger.warning("Session start failed (%s)", error)
        self.events.publish("error", {"error": error, "run_id": run_id})
        self.transition(run_id, State.STOPPING, error)
        await self._cleanup(run_id, flush=False, initial_error=error)
        if isinstance(exc, ColabError) and exc.status == 412:
            with contextlib.suppress(ColabError):
                await self.scan_orphans()

    def _auth_error(self, exc):
        if isinstance(exc, ColabError) and exc.status in {401, 403}:
            self.auth_state = AuthState.MISSING if exc.code == "adc_missing" else AuthState.EXPIRED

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
        self.transition(run_id, State.STOPPING)
        if old:
            await asyncio.gather(old, return_exceptions=True)
        await self._cleanup(run_id, flush and not force)

    async def _cleanup(self, run_id, flush, initial_error=None, *, assignment_missing=False):
        endpoint = self.active_endpoint
        released = not endpoint or assignment_missing
        if flush and self.syncer.session is not None:
            try:
                await self.syncer.flush(timeout=30)
            except Exception:
                logger.exception("Output flush failed during runtime cleanup")
        driver = DRIVERS.get(self.session["driver"]) if self.session else None
        if self.agent and not assignment_missing:
            if self.job and self.job.get("state") == "running":
                with contextlib.suppress(httpx.HTTPError):
                    await self.agent.cancel(self.job["job_id"])
            if driver and driver.pre_stop_hook_name:
                with contextlib.suppress(httpx.HTTPError):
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
                    with contextlib.suppress(httpx.HTTPError):
                        await self.agent.self_unassign()
                self.uncleaned_endpoint = endpoint
                self.repo.put("uncleaned_endpoint", endpoint)
        if self.assignment_pending and self.pre_assign_endpoints is not None:
            await self._reconcile(self.pre_assign_endpoints, keep=endpoint)
        elif self.assign_baseline is not None and self.pre_assign_endpoints is not None and not endpoint:
            self._clear_assign_baseline()
        self.assignment_pending = False
        await self._close_connections()
        if released:
            self._clear_uncleaned(endpoint)
            self._clear_active()
        if not self.uncleaned_endpoint:
            self.repo.discard("cleanup_baseline")
        self.job = self.watchdog = self.metrics = None
        if self.session:
            self.session["stopped_at"] = time.time()
        error = "runtime_cleanup_unconfirmed" if self.uncleaned_endpoint else initial_error
        self.transition(run_id, State.ERROR if error else State.IDLE, error)
        if self.state == State.IDLE:
            self.session = None
        self.repo.audit("session_stop", endpoint, {"error": error})

    async def _reconcile(self, previous, *, keep=None):
        remaining = set()
        released = set()
        confirmed = False
        started = time.monotonic()
        for offset in (0, 2, 8):
            delay = max(0, started + offset - time.monotonic())
            if delay:
                await asyncio.sleep(delay)
            try:
                assignments = await self.adapter.list_assignments()
            except ColabError as exc:
                self._auth_error(exc)
                confirmed = False
                continue
            confirmed = True
            remaining = {item.endpoint for item in assignments} - previous - {keep}
            for endpoint in tuple(remaining):
                try:
                    await self.adapter.unassign(endpoint)
                except ColabError as exc:
                    self._auth_error(exc)
                    continue
                remaining.discard(endpoint)
                released.add(endpoint)
        cleaned = released - remaining
        self.orphans = [item for item in self.orphans if item["endpoint"] not in cleaned]
        if remaining or not confirmed:
            if self.uncleaned_endpoint is None:
                self.uncleaned_endpoint = min(remaining, default="unknown")
                self.repo.put("uncleaned_endpoint", self.uncleaned_endpoint)
        else:
            self._clear_assign_baseline()
        self._publish_orphans()

    async def _close_connections(self):
        agent, self.agent = self.agent, None
        await self.syncer.close()
        if agent is not None:
            await agent.close()
        await self.tunnel.close()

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

    async def scan_orphans(self, *, settle_baseline=True):
        active = self.run_id, self.active_endpoint
        baseline = self.assign_baseline
        can_settle = settle_baseline and not self._ongoing()
        try:
            assignments = await self.adapter.list_assignments()
        except ColabError as exc:
            if self.missing_assignment == active:
                self.missing_assignment = None
            self._auth_error(exc)
            raise
        self.auth_state = AuthState.OK
        entries = []
        for item in assignments:
            endpoint = item.endpoint
            if endpoint == self.active_endpoint and self.state not in {State.IDLE, State.ERROR}:
                continue
            managed = bool(endpoint in self.confirmed_managed or self._saved_token(endpoint))
            local = self.repo.session_for_endpoint(endpoint)
            entries.append({"endpoint": endpoint, "gpu": gpu_name(item),
                            "high_mem": item.machine_shape.name == "HIGH_RAM",
                            "classification": "recoverable_managed" if managed else "external_unknown",
                            "name": local["name"] if local else None})
        changed = entries != self.orphans
        self.orphans = entries
        endpoints = {item.endpoint for item in assignments}
        await self._check_active_assignment(active, endpoints)
        if can_settle and not self._ongoing() and active == (self.run_id, self.active_endpoint):
            changed |= self._settle_scan(endpoints, baseline)
        if changed or not settle_baseline:
            self._publish_orphans()
        return entries

    def _settle_scan(self, endpoints, baseline):
        cleanup = self.uncleaned_endpoint
        untracked = endpoints - {self.active_endpoint}
        if baseline is not None and baseline is self.assign_baseline:
            extra = untracked - set(baseline)
            if not extra and time.monotonic() >= self.startup_baseline_check_after:
                self._clear_assign_baseline()
            elif extra and (cleanup is None or cleanup not in endpoints):
                self.uncleaned_endpoint = min(extra)
                self.repo.put("uncleaned_endpoint", self.uncleaned_endpoint)
        if cleanup and cleanup == self.uncleaned_endpoint and cleanup not in endpoints:
            legacy_baseline = self.repo.get("cleanup_baseline", baseline or []) if cleanup == "unknown" else None
            if legacy_baseline is None or self.assign_baseline is None and not untracked - set(legacy_baseline):
                self._clear_uncleaned(cleanup)
                self.repo.discard("cleanup_baseline")
        active_missing = (self.active_endpoint is not None and self.active_endpoint not in endpoints
                          and self.state in {State.ERROR, State.IDLE})
        if active_missing:
            self._clear_active()
        return active_missing or cleanup != self.uncleaned_endpoint or baseline is not self.assign_baseline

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
                self.transition(run_id, State.STOPPING)
                self.operation = asyncio.create_task(self._cleanup(run_id, flush=False, assignment_missing=True))

    async def _find(self, endpoint):
        assignments = await self.adapter.list_assignments()
        for item in assignments:
            if item.endpoint == endpoint:
                return item
        raise HTTPException(404, "runtime_not_found")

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
        await self.scan_orphans()
        # Remote JSON is not authoritative for local settings or credentials.
        public_meta = ({key: metadata[key] for key in ("created_by", "session_id", "driver", "preset_id", "name", "created_at")
                        if key in metadata and isinstance(metadata[key], (str, int, float))} if managed else None)
        return {"endpoint": endpoint, "classification": "recoverable_managed" if managed else "external_unknown",
                "metadata": public_meta}

    async def adopt(self, endpoint):
        run_id = str(uuid4())
        async with self.lifecycle_lock:
            if self._ongoing() or (self.active_endpoint and self.active_endpoint != endpoint) or endpoint in self.destroying:
                raise HTTPException(409, "session_active")
            if self.state not in {State.IDLE, State.ERROR}:
                raise HTTPException(409, "session_active")
            token = self._saved_token(endpoint)
            if not token and endpoint not in self.confirmed_managed:
                raise HTTPException(409, "managed_runtime_probe_required")
            self.run_id = run_id
            self.operation = asyncio.create_task(self._adopt(run_id, endpoint, token))
        return {"accepted": True, "run_id": run_id}

    async def _adopt(self, run_id, endpoint, token):
        self.job = self.watchdog = self.metrics = None
        self.pre_assign_endpoints = None
        self.assignment_pending = False
        try:
            item = await self._find(endpoint)
            name = f"my-colab-{run_id[:8]}"
            self.session = self.repo.session_for_endpoint(endpoint) or {
                "id": run_id, "name": name, "endpoint": endpoint, "preset_id": "pure-comfyui",
                "driver": "comfyui", "state": State.BOOTSTRAPPING, "created_at": time.time(), "ready_at": None,
                "idle_seconds": self.settings.idle_seconds, "ttl_seconds": self.settings.ttl_seconds,
            }
            self.session.update(gpu=gpu_name(item), high_mem=item.machine_shape.name == "HIGH_RAM",
                                stopped_at=None, error=None)
            self._record_endpoint(endpoint)
            state = self.adapter.attach(self.session["name"], item)
            self.transition(run_id, State.BOOTSTRAPPING)
            await self.adapter.ensure_ssh_key()
            if token is None:
                token = await self._rekey_agent(state)
            await self._open_tunnel(state, DRIVERS[self.session["driver"]], token)
            self._mark_vm_armed(endpoint)
            data = await self.agent.status()
            self.update_worker(data)
            if data.get("phase") in {State.READY, State.BUSY}:
                if self.session["driver"] == "comfyui":
                    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                        response = await client.get(f"http://127.0.0.1:{self.tunnel.service_port}/system_stats")
                        response.raise_for_status()
                await self._mark_ready(run_id)
            elif self.job:
                await self._await_ready(run_id, self.job["job_id"])
            elif data.get("phase") == State.BOOTSTRAPPING:
                preset = self.presets.get(self.session["preset_id"])
                if any(not self.settings.tokens.get(name) for name in preset.requires_tokens):
                    raise ColabError("preset_tokens_missing")
                driver = DRIVERS[self.session["driver"]]
                manifest = driver.manifest(preset, self.session["gpu"])
                job_id = self.session["id"]
                self.job = await self.agent.bootstrap(job_id, driver.runner, manifest,
                                                      self._bootstrap_tokens(preset, manifest))
                await self._await_ready(run_id, job_id)
            else:
                raise ColabError("bootstrap_status_missing")
            self._clear_uncleaned(endpoint)
            self.orphans = [entry for entry in self.orphans if entry["endpoint"] != endpoint]
            self._publish_orphans()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._auth_error(exc)
            error = "managed_runtime_missing" if isinstance(exc, HTTPException) and exc.status_code == 404 else "adopt_failed"
            if error == "managed_runtime_missing":
                if self.active_endpoint == endpoint:
                    self._clear_active()
                self._clear_uncleaned(endpoint)
            self.events.publish("error", {"error": error, "run_id": run_id})
            if self.active_endpoint == endpoint and self.vm_armed_endpoint != endpoint and token:
                self.transition(run_id, State.STOPPING, error)
                await self._cleanup(run_id, flush=False, initial_error=error)
            else:
                await self._close_connections()
                self.transition(run_id, State.ERROR, error)

    async def _rekey_agent(self, state):
        # An explicit read-only probe must have identified our marker first.
        # Check it again in the same VM before replacing its loopback agent.
        token = secrets.token_hex(32)
        redact.register(token)
        await self.adapter.short_exec(state, """
import getpass, json, os, signal, subprocess, sys, time
from pathlib import Path
meta = Path('/tmp/my_colab_meta.json')
data = json.loads(meta.read_text())
agent_path = '/content/.my_colab/vm_agent.py'
if data.get('created_by') != 'my-colab' or data.get('driver') != 'comfyui':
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

    async def destroy(self, endpoint):
        async with self.lifecycle_lock:
            if (self.active_endpoint == endpoint and self.state not in {State.IDLE, State.ERROR}) or endpoint in self.destroying:
                raise HTTPException(409, "session_active")
            self.destroying.add(endpoint)
        try:
            await self.adapter.unassign(endpoint)
            if self.active_endpoint == endpoint:
                self._clear_active()
            self._clear_uncleaned(endpoint)
            self.confirmed_managed.discard(endpoint)
            self.orphans = [entry for entry in self.orphans if entry["endpoint"] != endpoint]
            self._publish_orphans()
            self.repo.audit("orphan_destroy", endpoint)
        finally:
            self.destroying.discard(endpoint)
        return {"ok": True, "endpoint": endpoint}

    async def startup(self):
        if self.assign_baseline is not None:
            # A cancelled allocation may still appear in Colab after process restart.
            self.startup_baseline_check_after = time.monotonic() + 8
            try:
                await self.scan_orphans(settle_baseline=False)
            except ColabError:
                logger.warning("Could not check the saved assignment baseline at startup")
                self._publish_orphans()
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
            not self.active_endpoint or self.vm_armed_endpoint != self.active_endpoint and self.state in PROVISIONING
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
