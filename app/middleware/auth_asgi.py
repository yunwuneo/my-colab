"""ASGI authentication, same-origin checks and security headers."""
import hashlib
import logging
from urllib.parse import quote

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, RedirectResponse

from app.core.config import SESSION_COOKIE
from app.core.security import SAFE_METHODS, same_origin, validate_next_url, verify_cookie

logger = logging.getLogger(__name__)

PUBLIC = {
    ("GET", f"/_colab/{path}") for path in (
        "healthz", "login", "css/tokens.css", "css/base.css", "css/components.css", "css/views.css",
        "js/login.js", "assets/icons.svg", "favicon.ico",
    )
} | {("POST", "/_colab/api/auth/login")}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; media-src 'self'; connect-src 'self'; frame-ancestors 'self'; "
    "base-uri 'none'; form-action 'self'; object-src 'none'"
)


def credential_id(settings):
    return hashlib.sha256(f"{settings.username}\0{settings.password_hash}".encode()).hexdigest()


class AuthMiddleware:
    def __init__(self, app, settings, repositories):
        self.app = app
        self.settings = settings
        self.repositories = repositories
        self.credential = credential_id(settings)

    def authenticate(self, headers):
        checked = 0
        for header in headers.getlist("cookie"):
            for part in header.split(";"):
                name, separator, token = part.strip().partition("=")
                if not separator or name != SESSION_COOKIE:
                    continue
                checked += 1
                if token.startswith('"') and token.endswith('"'):
                    token = token[1:-1]
                value = verify_cookie(self.settings.session_secret, token)
                if value is not None:
                    sid, expires = value
                    row = self.repositories.get_auth(sid, expires, self.credential)
                    if row:
                        return {**row, "sid_hash": sid}
                if checked == 8:
                    return None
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
