"""Loopback client for the VM agent protocol."""
import httpx


class VMAgentError(httpx.HTTPStatusError):
    def __init__(self, response):
        super().__init__("VM agent request failed", request=response.request, response=response)
        self.status_code = response.status_code
        self.error_code = None
        try:
            data = response.json()
        except (ValueError, RecursionError):
            return
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            self.error_code = data["error"]


class VMAgentClient:
    def __init__(self, port, token):
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False,
            headers={"X-Agent-Token": token}, timeout=httpx.Timeout(8),
        )

    async def request(self, method, path, *, payload=None, params=None, timeout=8, with_status=False):
        response = await self.client.request(method, path, json=payload, params=params, timeout=timeout)
        if not response.is_success:
            raise VMAgentError(response)
        try:
            data = response.json()
        except (ValueError, RecursionError):
            raise RuntimeError("invalid VM agent response") from None
        return (response.status_code, data) if with_status else data

    async def status(self):
        return await self.request("GET", "/status")

    async def list_downloads(self):
        return await self.request("GET", "/downloads")

    async def create_download(self, payload):
        return await self.request("POST", "/downloads", payload=payload)

    async def cancel_download(self, download_id):
        return await self.request("POST", f"/downloads/{download_id}/cancel", with_status=True)

    async def cancel_all_downloads(self, timeout=2):
        return await self.request("POST", "/downloads/cancel-all", timeout=timeout)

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
