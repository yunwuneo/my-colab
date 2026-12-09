import asyncio
import hmac
import logging
import posixpath
import re
import secrets
import sqlite3
import time
from urllib.parse import unquote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from app.core.config import OIDC_CALLBACK_PATH, OIDC_PATH, OIDC_TX_COOKIE, SESSION_COOKIE
from app.core.oidc import OIDCError
from app.core.security import (cookie_candidates, request_origin, sid_hash, sign_cookie, sign_oidc_cookie,
                               validate_next_url, verify_cookie, verify_oidc_cookie, verify_password)
from app.middleware.auth_asgi import active_credential_ids, local_credential_id, oidc_credential_id
from app.models.schemas import Login

router = APIRouter()
logger = logging.getLogger(__name__)
OIDC_TX_TTL = 600
OIDC_COOKIE_TTL = 900
OIDC_LOGIN_PATH = f"{OIDC_PATH}/login"
OIDC_ERRORS = frozenset({
    "oidc_access_denied", "oidc_forbidden", "oidc_state_invalid", "oidc_state_expired", "oidc_callback_invalid",
    "oidc_invalid_token", "oidc_token_exchange_failed", "oidc_userinfo_failed", "oidc_discovery_failed",
    "oidc_jwks_failed", "oidc_provider_error", "oidc_disabled", "oidc_rate_limited",
})


def secure_cookie(request, settings):
    origin = request_origin(request.scope, request.headers, settings)
    return bool(settings.cookie_secure == "true" or settings.cookie_secure == "auto" and origin and origin[0] == "https")


def _set_session_cookie(response, request, sid, expires, *, force_secure=False):
    settings = request.app.state.settings
    response.set_cookie(SESSION_COOKIE, sign_cookie(settings.session_secret, sid, expires),
                        max_age=settings.auth_ttl, httponly=True, samesite="lax",
                        secure=force_secure or secure_cookie(request, settings), path="/")


def _safe_post_login_next(raw):
    target = validate_next_url(raw)
    decoded = target
    for _ in range(5):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    path = re.split(r"[?#]", decoded, maxsplit=1)[0]
    path = posixpath.normpath(re.sub(r"/+", "/", path))
    return "/_colab/" if path == "/_colab/login" or path.startswith(OIDC_PATH) else target


def _oidc_redirect(target):
    return RedirectResponse(target, status_code=302, headers={"Referrer-Policy": "no-referrer"})


def _oidc_cookie_flags(request):
    settings = request.app.state.settings
    secure = secure_cookie(request, settings)
    if settings.cookie_secure == "auto" and settings.oidc_redirect_uri:
        secure = settings.oidc_redirect_uri.lower().startswith("https://")
    return {"path": OIDC_PATH, "secure": secure, "httponly": True, "samesite": "lax"}


def _oidc_failure(request, code, next_path=None, *, clear_cookie=False):
    if code not in OIDC_ERRORS:
        code = "oidc_provider_error"
    params = {"error": code}
    if next_path:
        params["next"] = next_path
    response = _oidc_redirect("/_colab/login?" + urlencode(params))
    if clear_cookie:
        response.delete_cookie(OIDC_TX_COOKIE, **_oidc_cookie_flags(request))
    return response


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


@router.get("/_colab/api/auth/providers")
async def providers(request: Request):
    settings = request.app.state.settings
    return {
        "local": {"enabled": settings.local_auth_enabled},
        "oidc": {
            "enabled": settings.oidc_enabled,
            "display_name": settings.oidc_display_name if settings.oidc_enabled else None,
            "login_url": OIDC_LOGIN_PATH if settings.oidc_enabled else None,
        },
        "primary": "oidc" if settings.oidc_enabled else "local",
    }


@router.get(OIDC_LOGIN_PATH)
async def oidc_login(request: Request):
    state = request.app.state
    settings = state.settings
    next_path = _safe_post_login_next(request.query_params.get("next"))
    if state.oidc is None:
        return _oidc_failure(request, "oidc_disabled", next_path)
    if not state.oidc_limiter.consume(state.oidc_limiter.ip(request)):
        return _oidc_failure(request, "oidc_rate_limited", next_path)

    state_token = secrets.token_urlsafe(32)
    bind_token = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    try:
        target = await state.oidc.authorization_url(state_token, nonce, code_verifier)
        now = int(time.time())
        if not state.repo.put_oidc_tx(sid_hash(state_token), {
            "bind_hash": sid_hash(bind_token), "nonce": nonce, "code_verifier": code_verifier,
            "expires_at": now + OIDC_TX_TTL, "next": next_path, "credential_id": oidc_credential_id(settings),
        }):
            return _oidc_failure(request, "oidc_rate_limited", next_path)
    except OIDCError as exc:
        logger.warning("OIDC login failed (%s, %s)", exc.error_code, exc.reason)
        return _oidc_failure(request, exc.error_code, next_path)
    except sqlite3.Error:
        logger.error("OIDC login transaction could not be stored")
        return _oidc_failure(request, "oidc_provider_error", next_path)

    response = _oidc_redirect(target)
    response.set_cookie(OIDC_TX_COOKIE, sign_oidc_cookie(bind_token, now + OIDC_COOKIE_TTL, settings.session_secret),
                        max_age=OIDC_COOKIE_TTL, **_oidc_cookie_flags(request))
    return response


@router.get(OIDC_CALLBACK_PATH)
async def oidc_callback(request: Request):
    state = request.app.state
    settings = state.settings
    if state.oidc is None:
        return _oidc_failure(request, "oidc_disabled", clear_cookie=True)
    if not state.oidc_limiter.consume(state.oidc_limiter.ip(request)):
        return _oidc_failure(request, "oidc_rate_limited", clear_cookie=False)
    if len(request.scope["query_string"]) > 16384:
        return _oidc_failure(request, "oidc_callback_invalid", clear_cookie=False)

    params = request.query_params
    state_tokens = params.getlist("state")
    if len(state_tokens) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state_tokens[0]):
        return _oidc_failure(request, "oidc_state_invalid", clear_cookie=True)
    bindings = [value[0] for token in cookie_candidates(request.headers, OIDC_TX_COOKIE)
                if (value := verify_oidc_cookie(token, settings.session_secret)) is not None]
    next_path = None
    try:
        status, transaction = state.repo.consume_oidc_tx(sid_hash(state_tokens[0]), bindings)
        if transaction:
            next_path = _safe_post_login_next(transaction["next"])
        if status == "expired":
            return _oidc_failure(request, "oidc_state_expired", next_path, clear_cookie=True)
        credential = oidc_credential_id(settings)
        if status != "ok" or transaction["credential_id"] != credential:
            return _oidc_failure(request, "oidc_state_invalid", next_path, clear_cookie=status != "mismatch")

        code, error, issuer = params.get("code"), params.get("error"), params.get("iss")
        if (any(len(params.getlist(name)) > 1 for name in ("code", "error", "iss", "error_description", "session_state"))
                or (code is None) == (error is None) or issuer is not None and issuer != settings.oidc_issuer
                or code is not None and (not code.strip() or not re.fullmatch(r"[ -~]{1,8192}", code))
                or error is not None and not re.fullmatch(r"[!-~]{1,256}", error)):
            return _oidc_failure(request, "oidc_callback_invalid", next_path, clear_cookie=True)
        if error is not None:
            mapped = "oidc_access_denied" if error == "access_denied" else "oidc_provider_error"
            return _oidc_failure(request, mapped, next_path, clear_cookie=True)

        identity = await state.oidc.authenticate(code, transaction["code_verifier"], transaction["nonce"])
        sid = secrets.token_urlsafe(32)
        sid_digest = sid_hash(sid)
        expires = int(time.time()) + settings.auth_ttl
        previous = [value[0] for token in cookie_candidates(request.headers, SESSION_COOKIE)
                    if (value := verify_cookie(settings.session_secret, token)) is not None]
        state.repo.add_auth(sid_digest, identity.username, expires, credential, active_credential_ids(settings),
                            revoke_sid_hashes=previous,
                            audit_event=("login_oidc", {"grant": identity.grant, "sid_prefix": sid_digest[:12]}))
    except OIDCError as exc:
        logger.warning("OIDC callback failed (%s, %s)", exc.error_code, exc.reason)
        return _oidc_failure(request, exc.error_code, next_path, clear_cookie=True)
    except sqlite3.Error:
        logger.error("OIDC callback transaction could not be completed")
        return _oidc_failure(request, "oidc_provider_error", next_path, clear_cookie=True)

    response = _oidc_redirect(next_path)
    cookie_flags = _oidc_cookie_flags(request)
    _set_session_cookie(response, request, sid, expires,
                        force_secure=settings.cookie_secure == "auto" and cookie_flags["secure"])
    response.delete_cookie(OIDC_TX_COOKIE, **cookie_flags)
    return response


@router.post("/_colab/api/auth/login")
async def login(payload: Login, request: Request):
    state = request.app.state
    settings = state.settings
    if not settings.local_auth_enabled:
        raise HTTPException(403, "local_auth_disabled")
    if not state.limiter.consume(state.limiter.ip(request)):
        raise HTTPException(429, "login_rate_limited", headers={"Retry-After": "900"})
    valid = await asyncio.to_thread(verify_password, payload.password, settings.password_hash)
    username = payload.username if payload.username is not None else settings.username
    if not valid or not hmac.compare_digest(username.encode(), settings.username.encode()):
        state.repo.audit("login_failed", state.limiter.ip(request))
        raise HTTPException(401, "invalid_credentials")
    sid = secrets.token_urlsafe(32)
    expires = int(time.time()) + settings.auth_ttl
    state.repo.add_auth(sid_hash(sid), settings.username, expires, local_credential_id(settings),
                        active_credential_ids(settings))
    state.repo.audit("login", settings.username)
    response = JSONResponse({"authenticated": True, "username": settings.username, "expires_at": expires,
                             "auth_method": "local"})
    _set_session_cookie(response, request, sid, expires)
    return response


@router.post("/_colab/api/auth/logout")
async def logout(request: Request):
    auth = request.state.auth
    request.app.state.repo.revoke_auth(auth["sid_hash"])
    request.app.state.repo.audit("logout", auth["username"],
                                 {"auth_method": auth["auth_method"], "sid_prefix": auth["sid_hash"][:12]})
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                           secure=secure_cookie(request, request.app.state.settings))
    return response


@router.get("/_colab/api/auth/me")
async def me(request: Request):
    auth = request.state.auth
    return {"authenticated": True, "username": auth["username"], "expires_at": auth["expires_at"],
            "auth_method": auth["auth_method"]}
