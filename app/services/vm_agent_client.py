"""Loopback client for the VM agent protocol."""
import httpx


class VMAgentClient:
    def __init__(self, port, token):
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False,
            headers={"X-Agent-Token": token}, timeout=httpx.Timeout(8),
        )

    async def request(self, method, path, *, payload=None, params=None, timeout=8):
        response = await self.client.request(method, path, json=payload, params=params, timeout=timeout)
        response.raise_for_status()
        return response.json()

    async def status(self):
        return await self.request("GET", "/status")

    async def logs(self, stream, offset, limit):
        return await self.request("GET", "/logs", params={"stream": stream, "offset": offset, "limit": limit})

    async def bootstrap(self, job_id, runner, manifest, tokens):
        return await self.request("POST", "/jobs/bootstrap",
                                  payload={"job_id": job_id, "runner": runner, "manifest": manifest, "tokens": tokens})

    async def cancel(self, job_id):
        return await self.request("POST", "/jobs/bootstrap/cancel", payload={"job_id": job_id})

    async def keepalive(self):
        return await self.request("POST", "/keepalive")

    async def phase(self, phase):
        return await self.request("POST", "/phase", payload={"phase": phase})

    async def pre_stop(self, hook):
        return await self.request("POST", "/pre-stop", payload={"hook": hook}, timeout=32)

    async def self_unassign(self):
        return await self.request("POST", "/self-unassign")

    async def close(self):
        await self.client.aclose()
