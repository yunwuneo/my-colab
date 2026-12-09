"""Control-plane idle/TTL timers, telemetry and SSE log polling."""
import asyncio
import logging
import time

import httpx

from app.core.logging import redact
from app.drivers.registry import SLOTS
from app.models.schemas import LifecycleState as State, TunnelState
from .session_manager import RUNNING

logger = logging.getLogger(__name__)


class WatchdogController:
    def __init__(self, manager, logs, chat_service=None):
        self.manager = manager
        self.logs = logs
        self.chat_service = chat_service
        self.client = httpx.AsyncClient(trust_env=False, timeout=3)
        self.tasks = []
        self.slot_offsets = {slot: {} for slot in (*SLOTS, None)}
        self.slot_run_ids = dict.fromkeys(SLOTS)
        self._dl_marker: tuple[str, int] | None = None
        self._dl_verify_since: tuple[str, float] | None = None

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
            await asyncio.sleep(2 if self.manager.has_active_model_download() else 5)

    def download_activity(self, items, now):
        advancing = False
        active = 0
        verifying = None
        for item in items:
            state, download_id = item["state"], item["id"]
            if state in {"downloading", "verifying", "cancelling"}:
                active += 1
            if state == "downloading":
                size = item.get("bytes_downloaded")
                if type(size) is int and size > 0 and (
                    self._dl_marker is None or self._dl_marker[0] != download_id or size > self._dl_marker[1]
                ):
                    self._dl_marker = (download_id, size)
                    advancing = True
            if state == "verifying":
                verifying = download_id
        if verifying is None:
            self._dl_verify_since = None
        else:
            if self._dl_verify_since is None or self._dl_verify_since[0] != verifying:
                self._dl_verify_since = (verifying, now)
            advancing |= now - self._dl_verify_since[1] <= 300
        return active, advancing

    async def tick(self):
        control = self.logs.read(self.slot_offsets[None].get("control", 0), 32768)
        self.emit_log(control, self.manager.run_id, None)
        results = await asyncio.gather(*(self.tick_slot(self.manager.slots[name]) for name in SLOTS),
                                       return_exceptions=True)
        for name, result in zip(SLOTS, results):
            if isinstance(result, Exception):
                logger.error("Runtime telemetry check failed for slot %s", name, exc_info=result)

    async def tick_slot(self, manager):
        slot = manager.slot
        run_id, session = manager.run_id, manager.session
        if run_id != self.slot_run_ids[slot]:
            self.slot_run_ids[slot] = run_id
            self.slot_offsets[slot].clear()
            if slot == "image":
                self._dl_marker = self._dl_verify_since = None

        if session is None or not manager.active_endpoint or manager.state == State.STOPPING:
            return
        if time.time() - session["created_at"] >= session["ttl_seconds"]:
            await manager.stop(expected_run=run_id)
            return

        queue_running = queue_pending = 0
        llama_busy = llama_total = 0
        agent = manager.agent
        data = None
        download_revision = manager.download_revision
        if agent is not None and manager.tunnel.state == TunnelState.CONNECTED:
            try:
                data = await agent.status()
            except (httpx.HTTPError, RuntimeError):
                pass
            if manager.run_id != run_id or manager.state == State.STOPPING:
                return
            if isinstance(data, dict):
                manager.update_worker(data, download_revision=download_revision)
            if manager.state in RUNNING:
                driver = manager.driver
                path = driver.queue_path or driver.llama_slots_path
                if path:
                    try:
                        response = await self.client.get(f"http://127.0.0.1:{manager.tunnel.service_port}{path}")
                        response.raise_for_status()
                        payload = response.json()
                        if driver.queue_path and isinstance(payload, dict):
                            queue_running = len(payload.get("queue_running") or [])
                            queue_pending = len(payload.get("queue_pending") or [])
                        elif driver.llama_slots_path and isinstance(payload, list):
                            llama_total = len(payload)
                            llama_busy = sum(
                                isinstance(item, dict) and item.get("is_processing") is True for item in payload
                            )
                    except (httpx.HTTPError, ValueError):
                        pass
            if manager.run_id != run_id or manager.state == State.STOPPING:
                return
            await self.worker_logs(manager, agent, run_id)

        if manager.run_id != run_id or manager.state == State.STOPPING:
            return
        worker = manager.watchdog or {}
        reasons = worker.get("busy_reasons") or []
        age = data.get("watchdog_age_seconds") if isinstance(data, dict) else None
        gpu_busy = bool(manager.tunnel.state == TunnelState.CONNECTED and
                        isinstance(age, (int, float)) and 0 <= age < 20 and
                        any(reason.startswith(("gpu_util=", "gpu_power=")) for reason in reasons))
        active_chat = (slot == "text" and manager.state in RUNNING and self.chat_service is not None
                       and self.chat_service.has_active_generation())
        busy = bool(queue_running or queue_pending or llama_busy or gpu_busy or active_chat)
        now = time.monotonic()
        active_downloads, download_keepalive = 0, False
        if (slot == "image" and isinstance(data, dict) and isinstance(data.get("model_downloads"), list)
                and manager.download_revision == download_revision and manager.tunnel.state == TunnelState.CONNECTED):
            active_downloads, download_keepalive = self.download_activity(manager.model_downloads, now)
        if download_keepalive:
            manager.last_activity = now
        if ((manager.extend_until > now or active_chat or download_keepalive)
                and agent is not None and manager.tunnel.state == TunnelState.CONNECTED):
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
            "slot": slot, "server_ts": time.time(), "run_id": run_id, "watchdog": manager.watchdog,
            "queue_running": queue_running,
            "queue_pending": queue_pending, "idle_remaining_seconds": max(0, round(remaining, 1)),
            "active_downloads": active_downloads, "download_keepalive": download_keepalive,
            "ttl_remaining_seconds": max(0, round(session["ttl_seconds"] - (time.time() - session["created_at"]), 1)),
        }
        if slot == "text":
            manager.metrics.update(
                llama_slots_busy=llama_busy, llama_slots_total=llama_total,
                active_conversation_id=self.chat_service.active_conversation_id() if active_chat else None,
            )
        manager.events.publish("metrics", manager.metrics)

    async def worker_logs(self, manager, agent, run_id):
        slot = manager.slot
        streams = ("bootstrap", manager.driver.log_stream, "watchdog")
        offsets = self.slot_offsets[slot]
        results = await asyncio.gather(*(agent.logs(stream, offsets.get(stream, 0), 8192)
                                         for stream in streams if stream), return_exceptions=True)
        if manager.run_id != run_id or manager.state == State.STOPPING:
            return
        for result in results:
            if isinstance(result, dict):
                self.emit_log(result, run_id, slot)

    def emit_log(self, chunk, run_id, slot):
        self.slot_offsets[slot][chunk["stream"]] = chunk["next_offset"]
        if chunk["text"] or chunk["reset"]:
            self.manager.events.publish("log_chunk", {**chunk, "slot": slot, "text": redact(chunk["text"]), "run_id": run_id})
