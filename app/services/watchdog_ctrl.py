"""Control-plane idle/TTL timers, telemetry and SSE log polling."""
import asyncio
import logging
import time

import httpx

from app.core.logging import redact
from app.models.schemas import LifecycleState as State, TunnelState
from .session_manager import RUNNING

logger = logging.getLogger(__name__)


class WatchdogController:
    def __init__(self, manager, logs):
        self.manager = manager
        self.logs = logs
        self.client = httpx.AsyncClient(trust_env=False, timeout=3)
        self.tasks = []
        self.offsets = {}
        self.run_id = None

    def start(self):
        self.tasks = [asyncio.create_task(self.run()), asyncio.create_task(self.account())]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.client.aclose()

    async def account(self):
        while True:
            try:
                if self.manager.adapter.credentials_status():
                    for fn in (self.manager.refresh_ccu, self.manager.scan_orphans):
                        try:
                            await fn()
                        except Exception:
                            logger.exception("Account check failed: %s", fn.__name__)
            except Exception:
                logger.exception("Account polling failed")
            await asyncio.sleep(60)

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Runtime telemetry check failed")
            await asyncio.sleep(5)

    async def tick(self):
        manager = self.manager
        run_id, session = manager.run_id, manager.session
        if run_id != self.run_id:
            self.run_id = run_id
            self.offsets = {"control": self.offsets.get("control", 0)}
        control = self.logs.read(self.offsets.get("control", 0), 32768)
        self.emit_log(control, run_id)

        if session is None or not manager.active_endpoint or manager.state == State.STOPPING:
            return
        if time.time() - session["created_at"] >= session["ttl_seconds"]:
            await manager.stop(expected_run=run_id)
            return

        queue_running = queue_pending = 0
        agent = manager.agent
        data = None
        if agent is not None and manager.tunnel.state == TunnelState.CONNECTED:
            try:
                data = await agent.status()
            except (httpx.HTTPError, RuntimeError):
                pass
            if manager.run_id != run_id or manager.state == State.STOPPING:
                return
            if isinstance(data, dict):
                manager.update_worker(data)
            if manager.state in RUNNING and session["driver"] == "comfyui":
                try:
                    response = await self.client.get(f"http://127.0.0.1:{manager.tunnel.service_port}/queue")
                    response.raise_for_status()
                    queue = response.json()
                    queue_running = len(queue.get("queue_running") or [])
                    queue_pending = len(queue.get("queue_pending") or [])
                except (httpx.HTTPError, ValueError):
                    pass
            if manager.run_id != run_id or manager.state == State.STOPPING:
                return
            await self.worker_logs(agent, run_id)

        if manager.run_id != run_id or manager.state == State.STOPPING:
            return
        worker = manager.watchdog or {}
        reasons = worker.get("busy_reasons") or []
        age = data.get("watchdog_age_seconds") if isinstance(data, dict) else None
        gpu_busy = bool(manager.tunnel.state == TunnelState.CONNECTED and
                        isinstance(age, (int, float)) and 0 <= age < 20 and
                        any(reason.startswith(("gpu_util=", "gpu_power=")) for reason in reasons))
        busy = bool(queue_running or queue_pending or gpu_busy)
        now = time.monotonic()
        if manager.extend_until > now and agent is not None and manager.tunnel.state == TunnelState.CONNECTED:
            if now - manager.last_keepalive >= 30:
                manager.last_keepalive = now
                try:
                    await agent.keepalive()
                except (httpx.HTTPError, RuntimeError):
                    if manager.run_id == run_id:
                        manager.last_keepalive = float("-inf")
        if manager.run_id != run_id or manager.state == State.STOPPING:
            return
        if manager.state in RUNNING:
            if busy:
                manager.last_activity = now
            state = State.BUSY if busy else State.READY
            if manager.state != state:
                manager.transition(run_id, state)
            remaining = max(manager.last_activity + session["idle_seconds"], manager.extend_until) - now
            if remaining <= 0:
                await manager.stop(expected_run=run_id)
                return
        else:
            remaining = session["idle_seconds"]
        manager.metrics = {
            "server_ts": time.time(), "run_id": run_id, "watchdog": manager.watchdog, "queue_running": queue_running,
            "queue_pending": queue_pending, "idle_remaining_seconds": max(0, round(remaining, 1)),
            "ttl_remaining_seconds": max(0, round(session["ttl_seconds"] - (time.time() - session["created_at"]), 1)),
        }
        manager.events.publish("metrics", manager.metrics)

    async def worker_logs(self, agent, run_id):
        streams = ("bootstrap", "comfyui", "watchdog")
        results = await asyncio.gather(*(agent.logs(stream, self.offsets.get(stream, 0), 8192)
                                         for stream in streams), return_exceptions=True)
        if self.manager.run_id != run_id or self.manager.state == State.STOPPING:
            return
        for result in results:
            if isinstance(result, dict):
                self.emit_log(result, run_id)

    def emit_log(self, chunk, run_id):
        self.offsets[chunk["stream"]] = chunk["next_offset"]
        if chunk["text"] or chunk["reset"]:
            self.manager.events.publish("log_chunk", {**chunk, "text": redact(chunk["text"]), "run_id": run_id})
