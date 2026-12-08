"""Two-step remote PKCE OAuth with single-use pending flows."""
import asyncio
import functools
import hmac
import json
import secrets
import time
from importlib import resources
from urllib.parse import parse_qs, urlsplit

from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI
from fastapi import HTTPException
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow

from app.core.config import private_write
from app.core.logging import redact

FLOW_TTL = 600


class ColabOAuth:
    def __init__(self, settings, adapter):
        self.path = settings.secrets_dir / ".oauth_pending.json"
        self.adc_path = settings.adc_path
        self.adapter = adapter
        self.lock = asyncio.Lock()

    @staticmethod
    def flow(verifier=None):
        config = json.loads(resources.files("colab_cli").joinpath("oauth_config.json").read_text())
        flow = InstalledAppFlow.from_client_config(
            config, PUBLIC_SCOPES, code_verifier=verifier, autogenerate_code_verifier=verifier is None,
        )
        flow.redirect_uri = REMOTE_REDIRECT_URI
        return flow

    async def start(self):
        async with self.lock:
            flow = self.flow()
            flow_id = secrets.token_urlsafe(24)
            url, state = flow.authorization_url(prompt="consent", access_type="offline", token_usage="remote")
            redact.register(flow.code_verifier)
            private_write(self.path, json.dumps({"flow_id": flow_id, "state": state,
                                                 "expires_at": time.time() + FLOW_TTL,
                                                 "code_verifier": flow.code_verifier}))
            return {"flow_id": flow_id, "auth_url": url, "expires_in": FLOW_TTL}

    @staticmethod
    def exchange(verifier, code):
        flow = ColabOAuth.flow(verifier)
        flow.oauth2session.scope = None
        token = flow.fetch_token(code=code, timeout=20)
        flow.oauth2session.scope = token.get("scope")
        creds = flow.credentials
        if not creds.refresh_token:
            raise ValueError("Refresh token missing")
        redact.register(creds.refresh_token, creds.token, creds.client_secret)
        creds.refresh(functools.partial(Request(), timeout=20))
        redact.register(creds.token)
        return {"type": "authorized_user", **json.loads(creds.to_json())}

    async def finish(self, flow_id, pasted):
        async with self.lock:
            try:
                pending = json.loads(self.path.read_text())
            except (FileNotFoundError, ValueError):
                raise HTTPException(400, "oauth_flow_missing") from None
            expected_flow = pending.get("flow_id")
            if not isinstance(expected_flow, str) or not hmac.compare_digest(expected_flow.encode(), flow_id.encode()):
                raise HTTPException(400, "oauth_flow_mismatch")
            self.path.unlink()
            if pending["expires_at"] <= time.time():
                raise HTTPException(400, "oauth_flow_expired")
            try:
                code = pasted.strip()
                if "://" in code:
                    url = urlsplit(code)
                    destinations = urlsplit(REMOTE_REDIRECT_URI)
                    query = parse_qs(url.query)
                    if (url.scheme, url.netloc, url.path) != (destinations.scheme, destinations.netloc, destinations.path):
                        raise ValueError
                    if "state" in query and query["state"] != [pending["state"]]:
                        raise ValueError
                    code, = query.get("code", ())
                if not code or any(char.isspace() for char in code):
                    raise ValueError
                redact.register(code)
                data = await asyncio.to_thread(self.exchange, pending["code_verifier"], code)
            except Exception:
                raise HTTPException(400, "oauth_exchange_failed") from None
            private_write(self.adc_path, json.dumps(data))
            await self.adapter.reload()
            return {"ok": True, "auth_state": "OK"}
