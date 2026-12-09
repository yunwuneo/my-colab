"""Colab API and killable subprocess boundary."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import signal
import sys
import threading
from datetime import datetime, timezone
from urllib.parse import urljoin
from uuid import UUID

import requests
from colab_cli.client import (
    Accelerator, Assignment, Client, ColabRequestError, Prod, TooManyAssignmentsError, Variant,
    resolve_assign_shape,
)
from colab_cli.consumption import CcuInfo
from colab_cli.state import SessionState, StateStore
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from pydantic import Field

from app.core.config import HIGH_MEM_SUPPORTED, private_dir
from app.core.logging import redact

ENDPOINT = re.compile(r"[A-Za-z0-9_~.=-]{1,256}\Z")


def assign_spec(gpu, high_mem):
    accel = Accelerator.NONE if gpu == "CPU" else Accelerator(gpu)
    variant = Variant.DEFAULT if gpu == "CPU" else Variant.GPU
    shape = resolve_assign_shape(accel, high_mem=high_mem and gpu in HIGH_MEM_SUPPORTED)
    return variant, accel, shape


class ExtendedCcuInfo(CcuInfo):
    eligible_gpus: list[str] = Field(default_factory=list, alias="eligibleGpus")
    eligible_tpus: list[str] = Field(default_factory=list, alias="eligibleTpus")


class ColabError(RuntimeError):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.code = code
        self.status = status


def classify(exc):
    if isinstance(exc, ColabError):
        return exc
    if isinstance(exc, FileNotFoundError):
        return ColabError("adc_missing", 401)
    if isinstance(exc, RefreshError):
        return ColabError("adc_refresh_failed", 403)
    if isinstance(exc, TooManyAssignmentsError):
        return ColabError("too_many_assignments", 412)
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return ColabError("colab_read_timeout", 504)
    if isinstance(exc, (ColabRequestError, requests.exceptions.HTTPError)):
        status = getattr(exc.response, "status_code", None)
        return ColabError(f"colab_http_{status}", status)
    if isinstance(exc, (OSError, requests.exceptions.RequestException)):
        return ColabError("colab_transport_error", 503)
    return ColabError("colab_request_failed", 502)


class BoundedSession(AuthorizedSession):
    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", 15)
        return super().request(method, url, **kwargs)


def open_client(adc_path, public_api):
    try:
        creds = Credentials.from_authorized_user_file(str(adc_path))
    except (json.JSONDecodeError, ValueError):
        raise ColabError("adc_invalid", 403) from None
    redact.register(creds.refresh_token, creds.token, creds.client_secret)
    return Client(Prod(), BoundedSession(creds, refresh_timeout=15), use_public_api=public_api)


async def terminate(process, *, grace=1, group=False):
    if process.returncode is not None:
        return

    def send(sig):
        try:
            if group:
                os.killpg(process.pid, sig)
            else:
                process.send_signal(sig)
        except ProcessLookupError:
            pass

    send(signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), grace)
    except TimeoutError:
        send(signal.SIGKILL)
        await process.wait()


class ColabAdapter:
    def __init__(self, settings):
        self.settings = settings
        self.store = StateStore(str(settings.state_file))
        self._client = None
        self._fingerprint = None
        self._client_lock = asyncio.Lock()
        self._exec_locks: dict[str, asyncio.Lock] = {}
        self._store_lock = threading.Lock()
        self._ssh_lock = asyncio.Lock()

    async def reload(self):
        async with self._client_lock:
            if self._client:
                self._client.session.close()
            self._client = None
            self._fingerprint = None

    def _call_sync(self, operation, *args):
        stat = self.settings.adc_path.stat()
        identity = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
        if identity != self._fingerprint:
            new = open_client(self.settings.adc_path, self.settings.public_api)
            if self._client:
                self._client.session.close()
            self._client, self._fingerprint = new, identity
        return operation(self._client, *args)

    async def _call(self, operation, *args):
        async with self._client_lock:
            # The AuthorizedSession is shared. Let its bounded request finish if a caller cancels.
            call = asyncio.create_task(asyncio.to_thread(self._call_sync, operation, *args))
            try:
                return await asyncio.shield(call)
            except asyncio.CancelledError:
                await asyncio.gather(call, return_exceptions=True)
                raise
            except Exception as exc:
                raise classify(exc) from None

    def credentials_status(self):
        return self.settings.adc_path.is_file()

    async def list_assignments(self):
        assignments = await self._call(lambda client: client.list_assignments())
        redact.register(*(item.runtime_proxy_info.token for item in assignments))
        return assignments

    async def lookup_assignment(self, gpu, high_mem, notebook_hash):
        """Read-only GET /tun/m/assign?nbh=... check for an assignment bound to notebook_hash."""
        variant, accel, shape = assign_spec(gpu, high_mem)
        nbh = notebook_hash if isinstance(notebook_hash, UUID) else UUID(str(notebook_hash))
        result = await self._call(
            lambda client: client._get_assignment(nbh, variant=variant, accelerator=accel, shape=shape)
        )
        if isinstance(result, Assignment):
            redact.register(result.runtime_proxy_info.token)
            return result
        return None

    async def ccu_info(self):
        info = await self._call(lambda c: c._issue_request(
            urljoin(c.colab_domain, "/tun/m/ccu-info"), schema=ExtendedCcuInfo,
        ))
        return info.model_dump(mode="json")

    async def whoami(self):
        def request(client):
            session = client.session
            token_info = session.get("https://www.googleapis.com/oauth2/v3/userinfo")
            if token_info.status_code == 403:
                return {"provider": "adc", "email": None, "scopes": list(session.credentials.scopes or ())}
            token_info.raise_for_status()
            data = token_info.json()
            return {"provider": "adc", "email": data.get("email"), "scopes": list(session.credentials.scopes or ())}

        return await self._call(request)

    async def unassign(self, endpoint):
        if not ENDPOINT.fullmatch(endpoint) or endpoint in (".", ".."):
            raise ColabError("invalid_endpoint", 400)
        last = None
        for attempt in range(4):
            try:
                await self._call(lambda client, value: client.unassign(value), endpoint)
                break
            except ColabError as exc:
                if exc.status == 404:
                    break
                if exc.status not in (429, 500, 502, 503, 504):
                    raise
                last = exc
                if attempt < 3:
                    await asyncio.sleep(attempt + 1)
        else:
            raise last
        self.forget_assignment(endpoint)

    def store_get(self, name):
        with self._store_lock:
            return self.store.get(name)

    def forget_assignment(self, endpoint):
        with self._store_lock:
            for name, state in self.store.list().items():
                if state.endpoint == endpoint:
                    self.store.remove(name)

    def environment(self):
        env = {key: value for key, value in os.environ.items()
               if key not in {"HF_TOKEN", "CIVITAI_TOKEN", "WEB_AUTH_PASSWORD_HASH", "SESSION_SECRET",
                              "LMS_PRIVATE_KEY", "LMS_KEY_ID", "LMS_PUBLIC_KEY", "OIDC_CLIENT_SECRET"}}
        return env | {
            "HOME": str(self.settings.state_dir),
            "XDG_CONFIG_HOME": str(self.settings.state_dir / ".config"),
            "GOOGLE_APPLICATION_CREDENTIALS": str(self.settings.adc_path),
            "COLAB_CLI_ASSIGN_RETRIES": "0",
            "COLAB_CLI_REQUEST_TIMEOUT": "45",
        }

    async def _subprocess(self, operation, payload, timeout):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.services._assign_worker", operation,
            cwd=self.settings.root, env=self.environment(), start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), timeout)
        except (asyncio.CancelledError, TimeoutError) as exc:
            await terminate(proc, group=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ColabError("colab_read_timeout", 504) from None
        try:
            result = json.loads(raw)
        except ValueError:
            raise ColabError("colab_worker_failed", 502) from None
        if proc.returncode:
            raise ColabError(result.get("error", "colab_worker_failed"), result.get("status"))
        return result

    async def assign(self, name, gpu, high_mem, notebook_hash):
        data = await self._subprocess("assign", {
            "name": name, "gpu": gpu, "high_mem": high_mem, "notebook_hash": str(notebook_hash),
            "public_api": self.settings.public_api,
        }, 100)
        state = SessionState.model_validate(data)
        redact.register(state.token)
        with self._store_lock:
            if self.store.get(name) is not None:
                raise ColabError("session_name_exists", 409)
            self.store.add(state)
        return state

    def attach(self, name, assignment):
        with self._store_lock:
            return self._attach(name, assignment)

    def attach_assignment(self, name, gpu, high_mem, assignment):
        variant, accel, shape = assign_spec(gpu, high_mem)
        info = assignment.runtime_proxy_info
        with self._store_lock:
            existing = self.store.get(name)
            if existing is not None and existing.endpoint != assignment.endpoint:
                raise ColabError("session_name_exists", 409)
            state = SessionState(
                name=name, endpoint=assignment.endpoint, token=info.token, url=info.url,
                token_expires_at=info.expires_at(), variant=variant.name, accelerator=accel.value,
                machine_shape=shape.name,
                kernel_id=existing.kernel_id if existing and existing.endpoint == assignment.endpoint else None,
                session_id=existing.session_id if existing and existing.endpoint == assignment.endpoint else None,
            )
            redact.register(state.token)
            self.store.add(state)
            return state

    def _attach(self, name, assignment):
        existing = self.store.get(name)
        if existing is not None and existing.endpoint != assignment.endpoint:
            raise ColabError("session_name_exists", 409)
        info = assignment.runtime_proxy_info
        variant = assignment.variant.name
        state = SessionState(
            name=name, endpoint=assignment.endpoint, token=info.token, url=info.url,
            token_expires_at=info.expires_at(), variant=variant, accelerator=assignment.accelerator.value,
            machine_shape=assignment.machine_shape.name,
            kernel_id=existing.kernel_id if existing and existing.endpoint == assignment.endpoint else None,
            session_id=existing.session_id if existing and existing.endpoint == assignment.endpoint else None,
        )
        redact.register(state.token)
        self.store.add(state)
        return state

    async def short_exec(self, state, code, *, timeout=25, stdin=None, record=True):
        async with self._exec_locks.setdefault(state.endpoint, asyncio.Lock()):
            current = self.store_get(state.name)
            state = current if current and current.endpoint == state.endpoint else state
            if state.token_expires_at and (state.token_expires_at - datetime.now(timezone.utc)).total_seconds() < 60:
                assignment = next((item for item in await self.list_assignments() if item.endpoint == state.endpoint), None)
                if assignment is None:
                    raise ColabError("runtime_disappeared", 404)
                if record:
                    state = self.attach(state.name, assignment)
                else:
                    info = assignment.runtime_proxy_info
                    state = state.model_copy(update={"token": info.token, "url": info.url})
            result = await self._subprocess("exec", {
                "session": state.model_dump(mode="json"), "code": code, "timeout": timeout, "stdin": stdin,
            }, timeout)
            if record:
                with self._store_lock:
                    latest = self.store.get(state.name)
                    if latest and latest.endpoint == state.endpoint:
                        self.store.add(latest.model_copy(update={key: result[key] for key in ("kernel_id", "session_id")}))
            return result["stdout"]

    async def upload_files(self, state, files, agent_token):
        data = {remote: base64.b64encode(local.read_bytes()).decode() for remote, local in files.items()}
        # Jupyter stdin keeps the one-time token out of kernel execution history.
        script = f"""
import base64, getpass, os
from pathlib import Path
stage = Path('/content/.my_colab')
stage.mkdir(mode=0o700, exist_ok=True)
for name, payload in {data!r}.items():
    (stage / name).write_bytes(base64.b64decode(payload))
fd = os.open('/tmp/my_colab_agent.token', os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'w') as f:
    os.fchmod(f.fileno(), 0o600)
    f.write(getpass.getpass('Agent bootstrap token: '))
"""
        await self.short_exec(state, script, stdin=agent_token)

    async def ensure_ssh_key(self):
        path = self.settings.ssh_key
        pub = path.with_suffix(".pub")
        async with self._ssh_lock:
            private_dir(path.parent)
            if not path.is_file() and not pub.exists():
                await self._keygen("-q", "-t", "ed25519", "-N", "", "-C", "my-colab", "-f", str(path))
            if not path.is_file() or not pub.is_file():
                raise ColabError("ssh_keypair_incomplete")
            path.chmod(0o600)
            output = await self._keygen("-lf", str(pub), "-E", "sha256")
            fields = output.split()
            if len(fields) < 3 or not fields[1].startswith("SHA256:") or fields[-1] != "(ED25519)":
                raise ColabError("ssh_key_invalid")
            return fields[1]

    @staticmethod
    async def _keygen(*args):
        process = await asyncio.create_subprocess_exec(
            "ssh-keygen", *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 10)
        except (TimeoutError, asyncio.CancelledError):
            await terminate(process)
            raise
        if process.returncode:
            raise ColabError("ssh_keygen_failed")
        return output.decode()
