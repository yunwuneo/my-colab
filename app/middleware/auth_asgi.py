"""ASGI authentication, same-origin checks and security headers."""
import hashlib
import json
import logging
from urllib.parse import quote

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, RedirectResponse

from app.core.config import ConfigError, OIDC_CALLBACK_PATH, OIDC_PATH, SESSION_COOKIE
from app.core.security import SAFE_METHODS, cookie_candidates, same_origin, validate_next_url, verify_cookie

logger = logging.getLogger(__name__)

PUBLIC = {
    ("GET", f"/_colab/{path}") for path in (
        "healthz", "login", "css/tokens.css", "css/base.css", "css/components.css", "css/views.css",
        "js/login.js", "assets/icons.svg", "favicon.ico",
    )
} | {
    ("POST", "/_colab/api/auth/login"), ("GET", "/_colab/api/auth/providers"),
    ("GET", f"{OIDC_PATH}/login"), ("GET", OIDC_CALLBACK_PATH),
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; media-src 'self'; connect-src 'self'; frame-ancestors 'self'; "
    "base-uri 'none'; form-action 'self'; object-src 'none'"
)


def local_credential_id(settings):
    if not settings.local_auth_enabled or not settings.password_hash:
        return None
    return hashlib.sha256(f"{settings.username}\0{settings.password_hash}".encode()).hexdigest()


def oidc_credential_id(settings):
    if not settings.oidc_enabled:
        return None
    parameters = (
        settings.oidc_issuer, settings.oidc_client_id, settings.oidc_client_secret, settings.oidc_redirect_uri,
        settings.oidc_allowed_subjects, settings.oidc_allowed_emails, settings.oidc_require_email_verified,
    )
    return hashlib.sha256(b"oidc\0" + json.dumps(parameters, separators=(",", ":")).encode()).hexdigest()


def active_credential_ids(settings):
    return tuple(value for value in (local_credential_id(settings), oidc_credential_id(settings)) if value is not None)


class AuthMiddleware:
    def __init__(self, app, settings, repositories):
        self.app = app
        self.settings = settings
        self.repositories = repositories
        self.credentials = active_credential_ids(settings)
        if not self.credentials:
            raise ConfigError("At least one authentication method must be enabled (WEB_AUTH_LOCAL_ENABLED or OIDC_ENABLED)")
        self.oidc_credential = oidc_credential_id(settings)

    def authenticate(self, headers):
        for token in cookie_candidates(headers, SESSION_COOKIE):
            value = verify_cookie(self.settings.session_secret, token)
            if value is not None:
                sid, expires = value
                row = self.repositories.get_auth(sid, expires, self.credentials)
                if row:
                    method = "oidc" if row["credential_id"] == self.oidc_credential else "local"
                    return {"username": row["username"], "expires_at": row["expires_at"],
                            "sid_hash": sid, "auth_method": method}
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)

        websocket = scope["type"] == "websocket"
        headers = Headers(scope=scope)
        path = scope["path"]
        control = path == "/_colab" or path.startswith("/_colab/")
        method = scope.get("method", "")
        public = (method, path) in PUBLIC

        response_started = False

        async def send_secure(message):
            nonlocal response_started
            if message["type"] in {"http.response.start", "websocket.http.response.start"}:
                response_started = True
                outgoing = MutableHeaders(scope=message)
                outgoing["X-Content-Type-Options"] = "nosniff"
                outgoing["X-Frame-Options"] = "SAMEORIGIN"
                if control:
                    outgoing["Content-Security-Policy"] = CSP
                    if "cache-control" not in outgoing or not path.endswith("/file"):
                        outgoing["Cache-Control"] = "no-store"
                elif "content-security-policy" in outgoing:
                    outgoing.append("Content-Security-Policy", "frame-ancestors 'self'")
                else:
                    outgoing["Content-Security-Policy"] = "frame-ancestors 'self'"
            await send(message)

        async def deny(status, detail):
            if not websocket:
                return await JSONResponse({"error": detail}, status)(scope, receive, send_secure)
            if "websocket.http.response" in scope.get("extensions", {}):
                await send_secure({"type": "websocket.http.response.start", "status": status,
                                   "headers": [(b"content-type", b"application/json")]})
                error = b'{"error":"unauthorized"}' if status == 401 else b'{"error":"forbidden"}'
                return await send({"type": "websocket.http.response.body", "body": error})
            return await send({"type": "websocket.close", "code": 1008})

        auth = None if public else self.authenticate(headers)
        if not public and auth is None:
            if not websocket and method in {"GET", "HEAD"} and "text/html" in headers.get("accept", "") and not path.startswith("/_colab/api/"):
                raw = (scope.get("raw_path") or quote(path).encode()).decode("ascii", "replace")
                query = scope.get("query_string", b"").decode("ascii", "replace")
                target = validate_next_url(raw + ("?" + query if query else ""))
                response = RedirectResponse("/_colab/login?next=" + quote(target, safe=""), status_code=302)
                return await response(scope, receive, send_secure)
            return await deny(401, "unauthorized")
        if websocket or method not in SAFE_METHODS:
            if not same_origin(scope, headers, self.settings, websocket=websocket):
                return await deny(403, "origin_forbidden")
            if path.startswith("/_colab/api/") and not public and not websocket:
                if headers.get("x-requested-with") != "my-colab":
                    return await deny(403, "csrf_header_required")

        scope.setdefault("state", {})["auth"] = auth
        try:
            return await self.app(scope, receive, send_secure)
        except Exception:
            if websocket or response_started:
                raise
            logger.exception("Unhandled control-plane request failure")
            return await deny(500, "internal_error")
