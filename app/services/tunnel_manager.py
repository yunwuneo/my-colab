"""One SSH process with loopback forwards for the workload and VM agent."""
import asyncio
import contextlib
import logging
import shlex
import socket
import sys
from time import monotonic

import httpx

from app.models.schemas import TunnelState
from .colab_adapter import ColabError, terminate

logger = logging.getLogger(__name__)


def free_ports(count):
    with contextlib.ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


class TunnelManager:
    def __init__(self, settings, adapter, events, slot: str = "image"):
        self.settings = settings
        self.adapter = adapter
        self.events = events
        self.slot = slot
        self.state = TunnelState.DISCONNECTED
        self.service_port = self.agent_port = None
        self.task = None
        self.target = None
        self.ready = asyncio.Event()
        self.lock = asyncio.Lock()
        self.last_error = None

    def set_state(self, state):
        if self.state != state:
            self.state = state
            self.events.publish("state_changed", {"slot": self.slot, "tunnel_state": state})

    def _command(self, session, remote, force):
        proxy = [
            sys.executable, "-m", "app.services._assign_worker", "ssh",
            str(self.settings.state_file), session.name, session.endpoint,
            "--auth", "adc", "--config", str(self.settings.state_file),
            "--public-api" if self.settings.public_api else "--no-public-api",
            "ssh", "--proxy-mode", "-i", str(self.settings.ssh_key), "-s", session.name,
        ]
        if force:
            proxy.append("--force")
        # OpenSSH expands percent tokens in ProxyCommand before invoking the shell.
        proxy_command = shlex.join(proxy).replace("%", "%%")
        argv = ["ssh", "-N", "-T", "-C", "-o", "BatchMode=yes", "-o", f"ProxyCommand={proxy_command}",
                "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3", "-o", "LogLevel=ERROR",
                "-i", str(self.settings.ssh_key), "-L", f"127.0.0.1:{self.agent_port}:127.0.0.1:8189"]
        if remote is not None:
            argv.extend(["-L", f"127.0.0.1:{self.service_port}:127.0.0.1:{remote}"])
        argv.append("root@colab-runtime")
        return argv

    async def _read_stderr(self, process, rejected):
        while True:
            try:
                line = await process.stderr.readline()
            except (ValueError, asyncio.LimitOverrunError):
                logger.warning("Colab SSH: skipped an oversized stderr line")
                continue
            if not line:
                return
            if b"HTTP 429" in line or b"already-active-session" in line:
                rejected.set()
            logger.warning("Colab SSH: %s", line.decode(errors="replace").strip())

    async def _probe(self, client, token):
        try:
            response = await client.get(f"http://127.0.0.1:{self.agent_port}/health",
                                        headers={"X-Agent-Token": token})
            return response.status_code == 200
        except httpx.RequestError:
            return False

    async def _run(self, session, remote, token, force, reconnecting):
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            await self._connect_loop(client, session, remote, token, force, reconnecting)

    async def _connect_loop(self, client, session, remote, token, force, initially_connected):
        delay = 1
        while True:
            self.ready.clear()
            self.set_state(TunnelState.RECONNECTING if initially_connected else TunnelState.CONNECTING)
            entry = self.adapter.store_get(session.name)
            if entry is None or entry.endpoint != session.endpoint:
                self.last_error = "ssh_session_missing"
                self.set_state(TunnelState.DISCONNECTED)
                self.ready.set()
                return
            rejected = asyncio.Event()
            try:
                process = await asyncio.create_subprocess_exec(
                    *self._command(session, remote, force), cwd=self.settings.root,
                    env=self.adapter.environment(), stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, start_new_session=True,
                )
            except OSError:
                self.last_error = "ssh_launch_failed"
                self.set_state(TunnelState.DISCONNECTED)
                self.ready.set()
                return
            drain = asyncio.create_task(self._read_stderr(process, rejected))
            try:
                connect_deadline = monotonic() + (30 if force else 20)
                misses = 0
                while process.returncode is None:
                    connected = await self._probe(client, token)
                    if process.returncode is not None:
                        break
                    if connected:
                        misses = 0
                        initially_connected = True
                        delay = 1
                        self.last_error = None
                        self.set_state(TunnelState.CONNECTED)
                        self.ready.set()
                        await asyncio.sleep(3)
                    else:
                        misses += 1
                        if self.ready.is_set() and misses >= 3:
                            break
                        if not self.ready.is_set() and monotonic() >= connect_deadline:
                            break
                        await asyncio.sleep(0.5)
            finally:
                await terminate(process, group=True)
                try:
                    await asyncio.wait_for(drain, 2)
                except TimeoutError:
                    pass
            force = rejected.is_set()
            self.last_error = "ssh_429" if force else "ssh_tunnel_unavailable"
            self.ready.clear()
            self.set_state(TunnelState.RECONNECTING)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)

    async def open(self, session, remote, token):
        async with self.lock:
            await self._stop()
            self.target = (session, remote, token)
            self.service_port, self.agent_port = free_ports(2)
            self.task = asyncio.create_task(self._run(*self.target, False, False))
        await self.wait_ready(60)

    async def wait_ready(self, timeout):
        try:
            await asyncio.wait_for(self.ready.wait(), timeout)
        except TimeoutError:
            raise ColabError(self.last_error or "ssh_tunnel_timeout", 503) from None
        if self.state != TunnelState.CONNECTED:
            raise ColabError(self.last_error or "ssh_tunnel_unavailable", 503)

    async def reconnect(self, force=False):
        async with self.lock:
            if self.target is None:
                raise ColabError("no_tunnel", 409)
            await self._stop()
            self.task = asyncio.create_task(self._run(*self.target, force, True))

    async def _stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.ready.clear()
        self.set_state(TunnelState.DISCONNECTED)

    async def close(self):
        async with self.lock:
            await self._stop()
            self.target = None
            self.service_port = self.agent_port = None
