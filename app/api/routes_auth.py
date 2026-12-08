import asyncio
import hmac
import secrets
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from app.core.config import SESSION_COOKIE
from app.core.security import request_origin, sid_hash, sign_cookie, verify_password
from app.middleware.auth_asgi import credential_id
from app.models.schemas import Login

router = APIRouter()


def secure_cookie(request, settings):
    origin = request_origin(request.scope, request.headers, settings)
    return bool(settings.cookie_secure == "true" or settings.cookie_secure == "auto" and origin and origin[0] == "https")


@router.get("/_colab/healthz")
async def health():
    return {"status": "ok"}


@router.get("/_colab/login")
async def login_page(request: Request):
    path = request.app.state.settings.root / "app" / "static" / "login.html"
    if path.is_file():
        return FileResponse(path)
    return HTMLResponse('<!doctype html><html lang="en"><title>my-colab login</title>'
                        '<body><p>my-colab login UI is unavailable.</p></body></html>')


@router.post("/_colab/api/auth/login")
async def login(payload: Login, request: Request):
    state = request.app.state
    settings = state.settings
    if not state.limiter.consume(state.limiter.ip(request)):
        raise HTTPException(429, "login_rate_limited", headers={"Retry-After": "900"})
    valid = await asyncio.to_thread(verify_password, payload.password, settings.password_hash)
    username = payload.username if payload.username is not None else settings.username
    if not valid or not hmac.compare_digest(username.encode(), settings.username.encode()):
        state.repo.audit("login_failed", state.limiter.ip(request))
        raise HTTPException(401, "invalid_credentials")
    sid = secrets.token_urlsafe(32)
    expires = int(time.time()) + settings.auth_ttl
    state.repo.add_auth(sid_hash(sid), settings.username, expires, credential_id(settings))
    state.repo.audit("login", settings.username)
    response = JSONResponse({"authenticated": True, "username": settings.username, "expires_at": expires})
    response.set_cookie(SESSION_COOKIE, sign_cookie(settings.session_secret, sid, expires),
                        max_age=settings.auth_ttl, httponly=True, samesite="lax",
                        secure=secure_cookie(request, settings), path="/")
    return response


@router.post("/_colab/api/auth/logout")
async def logout(request: Request):
    auth = request.state.auth
    request.app.state.repo.revoke_auth(auth["sid_hash"])
    request.app.state.repo.audit("logout", auth["username"])
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                           secure=secure_cookie(request, request.app.state.settings))
    return response


@router.get("/_colab/api/auth/me")
async def me(request: Request):
    auth = request.state.auth
    return {"authenticated": True, "username": auth["username"], "expires_at": auth["expires_at"]}
