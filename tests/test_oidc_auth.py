"""OIDC / Casdoor regressions with isolated state, a loopback IdP, and generated keys."""

import asyncio
import base64
import hashlib
import itertools
import json
import socket
import subprocess
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.api import routes_auth
from app.core import oidc
from app.core.config import ConfigError, OIDC_CALLBACK_PATH, OIDC_PATH, OIDC_TX_COOKIE, SESSION_COOKIE, Settings
from app.core.logging import ControlLogs, redact
from app.core.security import hash_password, sign_cookie
from app.db import repositories
from app.main import create_app
from app.services.colab_adapter import ColabAdapter
from app.services.watchdog_ctrl import WatchdogController

from conftest import API, CSRF, PASSWORD, ROOT

pytestmark = pytest.mark.anyio
ORIGIN = "https://console.example.test"
ISSUER = "https://idp.example.test:8443/casdoor"
CLIENT_ID = "console:app"
CLIENT_SECRET = "offline client+secret"
SUBJECT = "Offline-Subject"
EMAIL = "account@example.test"
LOGIN = f"{API}/auth/login"
ME = f"{API}/auth/me"
PROVIDERS = f"{API}/auth/providers"
OIDC_LOGIN = f"{OIDC_PATH}/login"
DISCOVERY = ".well-known/openid-configuration"
ACCESS_TOKEN = "offline-access-token"
CODE = "offline-authorization-code"


def oidc_values(**overrides):
    return {
        "WEB_AUTH_LOCAL_ENABLED": "false",
        "OIDC_ENABLED": "true",
        "OIDC_ISSUER": ISSUER,
        "OIDC_CLIENT_ID": CLIENT_ID,
        "OIDC_CLIENT_SECRET": CLIENT_SECRET,
        "PUBLIC_ORIGIN": ORIGIN,
        **overrides,
    }


@pytest.mark.parametrize(("local", "enabled", "password", "provider"), [
    pytest.param(local, enabled, password, provider, id=f"local-{local}-oidc-{enabled}-{password}-{provider}")
    for local, enabled, password, provider in itertools.product(
        (False, True), (False, True), ("empty", "valid", "bad"), ("absent", "valid", "bad"),
    )
])
def test_auth_configuration_matrix(tmp_path, password_hash, local, enabled, password, provider):
    values = oidc_values(WEB_AUTH_LOCAL_ENABLED=str(local), OIDC_ENABLED=str(enabled),
                         WEB_AUTH_PASSWORD_HASH={"empty": "", "valid": password_hash, "bad": "damaged"}[password])
    if provider == "absent":
        values = {key: value for key, value in values.items() if not key.startswith("OIDC_") or key == "OIDC_ENABLED"}
    if provider == "bad":
        values["OIDC_ISSUER"] = "http://idp.example.test"

    if not local and not enabled:
        error = "At least one authentication method must be enabled"
    elif local and password == "empty":
        error = ("WEB_AUTH_PASSWORD_HASH is required or set WEB_AUTH_LOCAL_ENABLED=false"
                 if enabled else "^WEB_AUTH_PASSWORD_HASH is required$")
    elif password == "bad":
        error = "WEB_AUTH_PASSWORD_HASH is invalid"
    else:
        error = "OIDC_ISSUER" if enabled and provider != "valid" else None

    if error:
        with pytest.raises(ConfigError, match=error):
            Settings.load(tmp_path, env=values)
        assert not (tmp_path / "state").exists()
    else:
        configured = Settings.load(tmp_path, env=values)
        assert (configured.local_auth_enabled, configured.oidc_enabled) == (local, enabled)
        assert configured.password_hash == (password_hash if password == "valid" else None)
        assert configured.oidc_redirect_uri == (ORIGIN + OIDC_CALLBACK_PATH if enabled else None)


@pytest.mark.parametrize(("overrides", "error"), [
    ({"OIDC_ISSUER": "http://idp.example.test"}, "OIDC_ISSUER"),
    ({"OIDC_ISSUER": "https://idp.example.test.."}, "OIDC_ISSUER"),
    ({"OIDC_ISSUER": ISSUER + "?tenant=alpha"}, "OIDC_ISSUER"),
    ({"OIDC_ISSUER": ISSUER + "#fragment"}, "OIDC_ISSUER"),
    ({"OIDC_ISSUER": "https://user@idp.example.test"}, "OIDC_ISSUER"),
    ({"OIDC_ISSUER": "https://169.254.169.254"}, "OIDC_ISSUER"),
    ({"PUBLIC_ORIGIN": ""}, "OIDC_REDIRECT_URI or PUBLIC_ORIGIN"),
    ({"PUBLIC_ORIGIN": "http://console.example.test"}, "OIDC_REDIRECT_URI"),
    ({"PUBLIC_ORIGIN": "", "OIDC_REDIRECT_URI": "http://console.example.test" + OIDC_CALLBACK_PATH}, "OIDC_REDIRECT_URI"),
    ({"OIDC_REDIRECT_URI": ORIGIN + "/callback"}, "OIDC_REDIRECT_URI"),
    ({"OIDC_REDIRECT_URI": ISSUER + OIDC_CALLBACK_PATH}, "OIDC_REDIRECT_URI"),
    ({"OIDC_REDIRECT_URI": ORIGIN + OIDC_CALLBACK_PATH + "?"}, "OIDC_REDIRECT_URI"),
    ({"OIDC_INTERNAL_BASE_URL": "http://127.0.0.1/casdoor"}, "OIDC_INTERNAL_BASE_URL"),
    ({"OIDC_INTERNAL_BASE_URL": "http://idp.internal"}, "OIDC_INTERNAL_BASE_URL"),
    ({"OIDC_INTERNAL_BASE_URL": "http://127.0.0.1", "OIDC_USE_PROXY": "true"}, "OIDC_USE_PROXY"),
    ({"OIDC_ALLOWED_EMAILS": "*@example.test"}, "OIDC_ALLOWED_EMAILS"),
    ({"OIDC_ALLOWED_SUBJECTS": "tenant*"}, "OIDC_ALLOWED_SUBJECTS"),
    ({"OIDC_SCOPES": "profile email"}, "OIDC_SCOPES"),
    ({"OIDC_CLIENT_ID": ""}, "OIDC_CLIENT_ID"),
    ({"OIDC_CLIENT_SECRET": ""}, "OIDC_CLIENT_SECRET"),
    ({"OIDC_DISPLAY_NAME": ""}, "OIDC_DISPLAY_NAME"),
])
def test_invalid_oidc_settings_do_not_create_state(tmp_path, overrides, error):
    with pytest.raises(ConfigError, match=error):
        Settings.load(tmp_path, env=oidc_values(**overrides))
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("origin", [ORIGIN, "http://127.0.0.1:8000", "http://[::1]:8000"])
def test_explicit_redirect_without_public_origin(tmp_path, origin):
    redirect = origin + OIDC_CALLBACK_PATH
    configured = Settings.load(tmp_path, env=oidc_values(PUBLIC_ORIGIN="", OIDC_REDIRECT_URI=redirect))
    assert configured.oidc_redirect_uri == redirect


def test_loopback_redirect_from_public_origin(tmp_path):
    origin = "http://localhost:8000"
    configured = Settings.load(tmp_path, env=oidc_values(PUBLIC_ORIGIN=origin))
    assert configured.oidc_redirect_uri == origin + OIDC_CALLBACK_PATH


def test_disabled_oidc_ignores_empty_display_name(tmp_path, password_hash):
    configured = Settings.load(tmp_path, env={
        "WEB_AUTH_PASSWORD_HASH": password_hash, "OIDC_ENABLED": "false", "OIDC_DISPLAY_NAME": "",
    })
    assert not configured.oidc_enabled
    assert configured.oidc_display_name == "SSO"


@pytest.mark.parametrize(("mode", "expected", "diagnostic"), [
    ("dual", "auth=local, OIDC", ""),
    ("oidc-only", "auth=OIDC", ""),
    ("invalid", "", "Configuration invalid (ConfigError)"),
    ("local-only", "auth=local", "OIDC_ENABLED=false with additional OIDC_* settings present"),
])
def test_cli_check_config(tmp_path, password_hash, mode, expected, diagnostic):
    values = oidc_values(OIDC_ALLOWED_EMAILS=EMAIL, OIDC_ALLOWED_SUBJECTS=SUBJECT)
    if mode in {"dual", "local-only"}:
        values.update(WEB_AUTH_LOCAL_ENABLED="true", WEB_AUTH_PASSWORD_HASH=password_hash)
    if mode == "invalid":
        values.update(OIDC_ALLOWED_EMAILS=f"{EMAIL},*@example.test")
    if mode == "local-only":
        values.update(OIDC_ENABLED="false", OIDC_ISSUER="http://invalid.example.test")
    (tmp_path / "config").symlink_to(ROOT / "config", target_is_directory=True)
    # Run the module's __main__ path with its config root isolated from the checkout.
    script = """
from pathlib import Path
import runpy
import sys
from app.core import config

config.ROOT = Path.cwd()
sys.argv = ["app.cli", "check-config"]
runpy.run_module("app.cli", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, text=True, capture_output=True, timeout=10,
        env={"PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1", **values},
    )
    assert result.returncode == (2 if mode == "invalid" else 0), result.stderr
    if expected:
        assert result.stdout.startswith("Configuration OK") and expected in result.stdout
    else:
        assert not result.stdout
    if diagnostic:
        assert diagnostic in result.stderr
    else:
        assert not result.stderr
    for private in (CLIENT_SECRET, EMAIL, SUBJECT, password_hash):
        assert private not in result.stdout + result.stderr
    if mode == "invalid":
        assert not (tmp_path / "state").exists()


def b64url(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def json_bytes(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def jwk(key, kid):
    numbers = key.public_key().public_numbers()
    return {
        "kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
        "n": b64url(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
        "e": b64url(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
    }


def jwt(key, header, claims, *, fault=None):
    raw_header, raw_claims = json_bytes(header), json_bytes(claims)
    if fault == "duplicate-header":
        raw_header = raw_header[:-1] + b',"alg":"RS256"}'
    if fault == "duplicate-claim":
        raw_claims = raw_claims[:-1] + b',"nonce":' + json_bytes(claims["nonce"]) + b"}"
    segments = [b64url(raw_header), b64url(raw_claims)]
    if fault == "padding":
        segments[1] += "="
    signed = ".".join(segments)
    signature = key.sign(signed.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    if fault == "tampered-signature":
        signature = bytes([signature[0] ^ 1]) + signature[1:]
    return f"{signed}.{b64url(signature)}"


@pytest.fixture(scope="module")
def signing_keys():
    return tuple(rsa.generate_private_key(public_exponent=65537, key_size=size) for size in (2048, 2048, 1024))


@dataclass
class OfflineIdP:
    key: rsa.RSAPrivateKey
    now: int = field(default_factory=lambda: int(time.time()))
    header: dict = field(default_factory=lambda: {"alg": "RS256", "typ": "JWT", "kid": "first"})
    claims: dict = field(default_factory=dict)
    userinfo: dict = field(default_factory=lambda: {"sub": SUBJECT})
    discovery: dict = field(default_factory=lambda: {
        "issuer": ISSUER, "authorization_endpoint": ISSUER + "/authorize?tenant=offline",
        "token_endpoint": ISSUER + "/token", "userinfo_endpoint": ISSUER + "/userinfo",
        "jwks_uri": ISSUER + "/jwks", "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic"],
    })
    overrides: dict = field(default_factory=dict)
    authorizations: dict = field(default_factory=dict)
    requests: list = field(default_factory=list)
    fault: str | None = None
    token_started: asyncio.Event = field(default_factory=asyncio.Event)
    release_token: asyncio.Event | None = None

    def __post_init__(self):
        self.keys = [jwk(self.key, self.header["kid"])]

    async def respond(self, endpoint, request: Request):
        self.requests.append(endpoint)
        assert request.headers["host"] == "idp.example.test:8443"
        assert "cookie" not in request.headers
        if endpoint in self.overrides:
            return self.overrides[endpoint]
        if endpoint == DISCOVERY:
            return JSONResponse(self.discovery)
        if endpoint == "jwks":
            return JSONResponse({"keys": self.keys}, media_type="application/jwk-set+json")
        if endpoint == "userinfo":
            assert request.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
            return JSONResponse(self.userinfo)

        assert endpoint == "token" and request.method == "POST"
        fields = {key: values[0] for key, values in parse_qs((await request.body()).decode()).items()}
        auth = self.authorizations[fields["code"]]
        verifier = fields.pop("code_verifier")
        assert 43 <= len(verifier) <= 128
        assert b64url(hashlib.sha256(verifier.encode("ascii")).digest()) == auth["code_challenge"]
        if "client_secret_basic" in self.discovery["token_endpoint_auth_methods_supported"]:
            assert base64.b64decode(request.headers["authorization"].removeprefix("Basic ")) == (
                b"console%3Aapp:offline+client%2Bsecret"
            )
        else:
            assert "authorization" not in request.headers
            assert fields.pop("client_id") == CLIENT_ID
            assert fields.pop("client_secret") == CLIENT_SECRET
        assert fields == {"code": fields["code"], "grant_type": "authorization_code", "redirect_uri": auth["redirect_uri"]}
        self.token_started.set()
        if self.release_token is not None:
            await asyncio.wait_for(self.release_token.wait(), 5)
        claims = {
            "iss": ISSUER, "aud": CLIENT_ID, "sub": SUBJECT, "nonce": auth["nonce"], "exp": self.now + 120,
            "iat": self.now, "at_hash": b64url(hashlib.sha256(ACCESS_TOKEN.encode("ascii")).digest()[:16]),
            **self.claims,
        }
        return JSONResponse({
            "access_token": ACCESS_TOKEN, "token_type": "Bearer",
            "id_token": jwt(self.key, self.header, claims, fault=self.fault),
        })


@pytest.fixture
async def idp(app_server, signing_keys, monkeypatch):
    provider = OfflineIdP(signing_keys[0])
    monkeypatch.setattr(oidc, "time", SimpleNamespace(time=lambda: provider.now, monotonic=time.monotonic))
    upstream = FastAPI()
    upstream.add_api_route("/casdoor/{endpoint:path}", provider.respond, methods=["GET", "POST"])
    async with app_server(upstream) as port:
        provider.base_url = f"http://127.0.0.1:{port}"
        yield provider


@pytest.fixture
def build_app(settings, password_hash):
    def build(**overrides):
        values = oidc_values(WEB_AUTH_LOCAL_ENABLED="true", WEB_AUTH_PASSWORD_HASH=password_hash) | overrides
        return create_app(Settings.load(settings.root, env=values))

    return build


@asynccontextmanager
async def browser(application, *, peer="127.0.0.1"):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application, client=(peer, 1234)), base_url=ORIGIN,
        headers={"Origin": ORIGIN, **CSRF},
    ) as client:
        yield client


@pytest.fixture
def oidc_app(idp, build_app):
    @asynccontextmanager
    async def run(**overrides):
        application = build_app(**({"OIDC_INTERNAL_BASE_URL": idp.base_url} | overrides))
        try:
            yield application
        finally:
            if application.state.oidc is not None:
                await application.state.oidc.close()

    return run


async def start(client, idp, *, code=CODE, next_path="/_colab/"):
    response = await client.get(OIDC_LOGIN, params={"next": next_path})
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == ISSUER + "/authorize"
    auth = {key: values[0] for key, values in parse_qs(location.query).items()}
    assert auth["code_challenge_method"] == "S256"
    idp.authorizations[code] = auth
    return response, {"state": auth["state"], "code": code}


def assert_failure(response, code, *, clear=False):
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert (location.scheme, location.netloc, location.path) == ("", "", "/_colab/login")
    assert parse_qs(location.query)["error"] == [code]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    cookies = response.headers.get_list("set-cookie")
    if clear:
        assert len(cookies) == 1 and cookies[0].startswith(f'{OIDC_TX_COOKIE}=""')
        assert "Max-Age=0" in cookies[0] and f"Path={OIDC_PATH}" in cookies[0]
    else:
        assert cookies == []


def assert_success(response, target="/_colab/", *, secure=True):
    assert response.status_code == 302
    assert response.headers["location"] == target
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    session, cleared = response.headers.get_list("set-cookie")
    assert session.startswith(f"{SESSION_COOKIE}=v1.")
    assert all(flag in session for flag in ("Path=/", "HttpOnly", "SameSite=lax"))
    assert ("Secure" in session.split("; ")) == secure
    assert cleared.startswith(f'{OIDC_TX_COOKIE}=""') and "Max-Age=0" in cleared
    assert f"Path={OIDC_PATH}" in cleared


@pytest.mark.parametrize(("auth_method", "local_enabled"), [("client_secret_basic", True), ("client_secret_post", False)])
async def test_real_loopback_idp_flow(idp, oidc_app, auth_method, local_enabled, password_hash):
    idp.discovery["token_endpoint_auth_methods_supported"] = [auth_method]
    idp.claims.update(email=" Account@Example.Test ", email_verified=True)
    async with oidc_app(WEB_AUTH_LOCAL_ENABLED=str(local_enabled),
                        WEB_AUTH_PASSWORD_HASH=password_hash if local_enabled else "",
                        OIDC_ALLOWED_EMAILS=EMAIL) as application, browser(application) as client:
        assert (await client.get(PROVIDERS)).json() == {
            "local": {"enabled": local_enabled},
            "oidc": {"enabled": True, "display_name": "SSO", "login_url": OIDC_LOGIN},
            "primary": "oidc",
        }
        if not local_enabled:
            local = await client.post(LOGIN, json={"password": PASSWORD})
            assert (local.status_code, local.json()) == (403, {"error": "local_auth_disabled"})
        response, callback = await start(client, idp, next_path="/?tab=gallery")
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"
        binding = response.headers["set-cookie"]
        assert binding.startswith(f"{OIDC_TX_COOKIE}=oidc1.")
        assert all(flag in binding for flag in ("HttpOnly", "Secure", "SameSite=lax", f"Path={OIDC_PATH}"))
        auth = idp.authorizations[CODE]
        assert {key: auth[key] for key in ("tenant", "client_id", "response_type", "redirect_uri", "scope")} == {
            "tenant": "offline", "client_id": CLIENT_ID, "response_type": "code",
            "redirect_uri": ORIGIN + OIDC_CALLBACK_PATH, "scope": "openid profile email",
        }
        assert_success(await client.get(OIDC_CALLBACK_PATH, params=callback), "/?tab=gallery")
        assert OIDC_TX_COOKIE not in client.cookies and SESSION_COOKIE in client.cookies
        me = await client.get(ME)
        assert me.status_code == 200
        assert me.json() == {
            "authenticated": True, "username": EMAIL, "auth_method": "oidc", "expires_at": me.json()["expires_at"],
        }
    assert idp.requests == [DISCOVERY, "token", "jwks", "userinfo"]


@pytest.mark.parametrize(("cookie_secure", "secure"), [("auto", True), ("false", False)])
async def test_oidc_session_cookie_uses_https_redirect_behind_http_proxy(idp, oidc_app, cookie_secure, secure):
    idp.claims["isAdmin"] = True
    async with oidc_app(PUBLIC_ORIGIN="", OIDC_REDIRECT_URI=ORIGIN + OIDC_CALLBACK_PATH,
                        COOKIE_SECURE=cookie_secure) as application:
        assert application.state.settings.public_origin is None

        async def proxy(scope, receive, send):
            assert not any(name == b"x-forwarded-proto" for name, _ in scope["headers"])
            await application({**scope, "scheme": "http"}, receive, send)

        async with browser(proxy) as client:
            _, callback = await start(client, idp)
            assert_success(await client.get(OIDC_CALLBACK_PATH, params=callback), secure=secure)
            assert (await client.get(ME)).status_code == 200


@pytest.mark.parametrize("valid_credentials", [(), ("active",)])
def test_add_auth_rejects_invalid_credentials_without_revoking_sessions(application, valid_credentials):
    repo = application.state.repo
    expires = int(time.time()) + 60
    repo.add_auth("existing", "admin", expires, "active")
    with pytest.raises(ValueError, match="^invalid credential_id$"):
        repo.add_auth("new", "admin", expires, "invalid", valid_credentials, revoke_sid_hashes=("existing",))
    assert repo.get_auth("existing", expires, "active") is not None
    assert repo.get_auth("new", expires, "invalid") is None


async def test_unreachable_idp_does_not_block_startup_or_local_login(build_app, monkeypatch):
    monkeypatch.setattr("app.main.configure_logging", ControlLogs)
    monkeypatch.setattr(WatchdogController, "start", lambda self: None)
    # Reserve an ephemeral port without listening, so a connection must fail locally.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        application = build_app(OIDC_INTERNAL_BASE_URL=f"http://127.0.0.1:{unavailable.getsockname()[1]}")
        async with application.router.lifespan_context(application), browser(application) as client:
            assert application.state.oidc._client is None
            assert (await client.get("/_colab/healthz")).json() == {"status": "ok"}
            assert_failure(await client.get(OIDC_LOGIN), "oidc_discovery_failed")
            local = await client.post(LOGIN, json={"password": PASSWORD})
            assert local.status_code == 200
            assert (await client.get(ME)).json()["auth_method"] == "local"


@pytest.mark.parametrize("metadata", [
    {"issuer": ISSUER + "/different"},
    {"authorization_endpoint": "https://other.example.test/authorize"},
    {"authorization_endpoint": ISSUER + "/authorize?nonce=unexpected"},
    {"token_endpoint": "http://127.0.0.1:8080/token"},
    {"token_endpoint": ISSUER + "/token?query=forbidden"},
    {"userinfo_endpoint": ISSUER + "/userinfo?query=forbidden"},
    {"jwks_uri": "https://169.254.169.254/jwks"},
    {"jwks_uri": ISSUER + "/jwks?query=forbidden"},
    {"code_challenge_methods_supported": ["plain"]},
    {"id_token_signing_alg_values_supported": ["HS256"]},
    {"token_endpoint_auth_methods_supported": ["none"]},
])
async def test_invalid_discovery_metadata_fails_without_contacting_endpoints(idp, oidc_app, metadata):
    idp.discovery.update(metadata)
    async with oidc_app() as application, browser(application) as client:
        assert_failure(await client.get(OIDC_LOGIN), "oidc_discovery_failed")
    assert idp.requests == [DISCOVERY]


@pytest.mark.parametrize("fault", ["redirect", "oversize", "non-json", "compressed"])
async def test_discovery_response_boundaries(idp, oidc_app, fault):
    payload = json_bytes(idp.discovery)
    if fault == "redirect":
        # Use a relative redirect to the same loopback IdP to detect accidental redirect following.
        response = RedirectResponse("/casdoor/unexpected", status_code=302)
    elif fault == "oversize":
        assert len(payload) < 262_145
        response = Response(payload.ljust(262_145), media_type="application/json")
    elif fault == "non-json":
        response = Response(payload, media_type="text/html")
    else:
        response = Response(payload, media_type="application/json", headers={"Content-Encoding": "gzip"})
    idp.overrides[DISCOVERY] = response
    async with oidc_app() as application, browser(application) as client:
        assert_failure(await client.get(OIDC_LOGIN), "oidc_discovery_failed")
    assert idp.requests == [DISCOVERY]


async def test_discovery_and_jwks_ttl(idp, oidc_app, monkeypatch):
    cache_clock = SimpleNamespace(now=10_000.0)
    monkeypatch.setattr(oidc.time, "monotonic", lambda: cache_clock.now)
    idp.claims["isAdmin"] = True
    async with oidc_app() as application, browser(application) as client:
        for elapsed in (0, 3599, 1):
            cache_clock.now += elapsed
            _, callback = await start(client, idp)
            assert_success(await client.get(OIDC_CALLBACK_PATH, params=callback))
            expected = 2 if cache_clock.now == 13_600.0 else 1
            assert Counter(idp.requests)[DISCOVERY] == expected
            assert Counter(idp.requests)["jwks"] == expected
    assert Counter(idp.requests) == {DISCOVERY: 2, "jwks": 2, "token": 3, "userinfo": 3}


async def test_jwks_rotation_refreshes_only_after_cooldown(idp, oidc_app, monkeypatch, signing_keys):
    cache_clock = SimpleNamespace(now=10_000.0)
    monkeypatch.setattr(oidc.time, "monotonic", lambda: cache_clock.now)
    idp.claims["isAdmin"] = True

    async def callback(client):
        _, params = await start(client, idp)
        return await client.get(OIDC_CALLBACK_PATH, params=params)

    async with oidc_app() as application, browser(application) as client:
        assert_success(await callback(client))
        idp.key = signing_keys[1]
        idp.keys = [jwk(idp.key, "rotated")]
        idp.header["kid"] = "rotated"
        cache_clock.now += 29
        assert_failure(await callback(client), "oidc_invalid_token", clear=True)
        assert idp.requests.count("jwks") == 1
        cache_clock.now += 1
        assert_success(await callback(client))
        assert idp.requests.count("jwks") == 2
        idp.header["kid"] = "unpublished"
        assert_failure(await callback(client), "oidc_invalid_token", clear=True)
        assert idp.requests.count("jwks") == 2
    assert idp.requests.count(DISCOVERY) == 1


@pytest.mark.parametrize(("scenario", "error"), [
    ("no-kid-single", None),
    ("no-kid-multiple", "oidc_invalid_token"),
    ("duplicate-kid", "oidc_invalid_token"),
    ("weak-rsa", "oidc_jwks_failed"),
])
async def test_signing_key_selection(idp, oidc_app, signing_keys, scenario, error):
    idp.claims["isAdmin"] = True
    if scenario.startswith("no-kid"):
        del idp.header["kid"]
    if scenario == "no-kid-multiple":
        idp.keys.append(jwk(signing_keys[1], "second"))
    if scenario == "duplicate-kid":
        idp.keys.append(jwk(signing_keys[1], "first"))
    if scenario == "weak-rsa":
        idp.key = signing_keys[2]
        idp.keys = [jwk(idp.key, "first")]
    async with oidc_app() as application, browser(application) as client:
        _, params = await start(client, idp)
        response = await client.get(OIDC_CALLBACK_PATH, params=params)
        if error:
            assert_failure(response, error, clear=True)
            assert "userinfo" not in idp.requests
        else:
            assert_success(response)


async def test_concurrent_and_sequential_callback_replay(idp, oidc_app):
    idp.claims["isAdmin"] = True
    idp.release_token = asyncio.Event()
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        headers = {"Cookie": f"{OIDC_TX_COOKIE}={client.cookies[OIDC_TX_COOKIE]}"}
        first = asyncio.create_task(client.get(OIDC_CALLBACK_PATH, params=callback, headers=headers))
        try:
            await asyncio.wait_for(idp.token_started.wait(), 3)
            second = await asyncio.wait_for(client.get(OIDC_CALLBACK_PATH, params=callback, headers=headers), 3)
            assert_failure(second, "oidc_state_invalid", clear=True)
        finally:
            idp.release_token.set()
            completed = await asyncio.wait_for(first, 3)
        assert_success(completed)
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback, headers=headers),
                       "oidc_state_invalid", clear=True)
    assert idp.requests == [DISCOVERY, "token", "jwks", "userinfo"]


@pytest.mark.parametrize("fault", ["missing", "tampered", "wrong-domain", "forged-domain", "other-browser"])
async def test_cookie_mismatch_preserves_original_transaction(idp, oidc_app, fault):
    idp.claims["isAdmin"] = True
    async with oidc_app() as application, browser(application) as victim, browser(application) as other:
        _, callback = await start(victim, idp)
        binding = victim.cookies[OIDC_TX_COOKIE]
        if fault == "missing":
            headers = {}
        elif fault == "tampered":
            prefix, signature = binding.rsplit(".", 1)
            first = "A" if signature[0] != "A" else "B"
            headers = {"Cookie": f"{OIDC_TX_COOKIE}={prefix}.{first}{signature[1:]}"}
        elif fault in {"wrong-domain", "forged-domain"}:
            _, token, expires, _ = binding.split(".")
            signed = sign_cookie(application.state.settings.session_secret, token, int(expires))
            if fault == "forged-domain":
                signed = signed.replace("v1.", "oidc1.", 1)
            headers = {"Cookie": f"{OIDC_TX_COOKIE}={signed}"}
        else:
            await start(other, idp, code="other-code")
            headers = {}
        other_binding = other.cookies.get(OIDC_TX_COOKIE)
        rejected = await other.get(OIDC_CALLBACK_PATH, params=callback, headers=headers)
        assert_failure(rejected, "oidc_state_invalid")
        assert other.cookies.get(OIDC_TX_COOKIE) == other_binding
        assert victim.cookies[OIDC_TX_COOKIE] == binding
        assert idp.requests == [DISCOVERY]
        assert_success(await victim.get(OIDC_CALLBACK_PATH, params=callback))
        if other_binding:
            other_state = idp.authorizations["other-code"]["state"]
            assert_success(await other.get(OIDC_CALLBACK_PATH, params={"state": other_state, "code": "other-code"}))


async def test_expired_transaction_is_removed(idp, oidc_app, monkeypatch):
    clock = SimpleNamespace(now=time.time())
    for module in (routes_auth, repositories):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.now))
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        headers = {"Cookie": f"{OIDC_TX_COOKIE}={client.cookies[OIDC_TX_COOKIE]}"}
        clock.now += 601
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback, headers=headers),
                       "oidc_state_expired", clear=True)
        assert OIDC_TX_COOKIE not in client.cookies
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback, headers=headers),
                       "oidc_state_invalid", clear=True)
    assert idp.requests == [DISCOVERY]


async def test_pending_transaction_limit_and_expiry_pruning(idp, oidc_app, monkeypatch):
    clock = SimpleNamespace(now=time.time())
    for module in (routes_auth, repositories):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.now))
    async with oidc_app() as application, browser(application) as client:
        # Exercise the database limit independently of the OIDC global limit of 60.
        application.state.oidc_limiter.global_limit = 100
        for index in range(64):
            response = await client.get(OIDC_LOGIN, headers={"X-Forwarded-For": f"192.0.2.{index + 1}"})
            assert urlsplit(response.headers["location"]).netloc == "idp.example.test:8443"
        assert_failure(await client.get(OIDC_LOGIN), "oidc_rate_limited")
        clock.now += 601
        await start(client, idp)
        assert (await client.post(LOGIN, json={"password": PASSWORD})).status_code == 200
    assert idp.requests == [DISCOVERY]


@pytest.mark.parametrize("limited_by", ["per_ip", "global"])
async def test_oidc_login_limiter_has_a_separate_password_bucket(idp, oidc_app, limited_by):
    async with oidc_app() as application, browser(application) as client:
        for index in range(20 if limited_by == "per_ip" else 60):
            headers = {} if limited_by == "per_ip" else {"X-Forwarded-For": f"192.0.2.{index + 1}"}
            response = await client.get(OIDC_LOGIN, headers=headers)
            assert urlsplit(response.headers["location"]).netloc == "idp.example.test:8443"
        assert_failure(await client.get(OIDC_LOGIN), "oidc_rate_limited")
        assert (await client.post(LOGIN, json={"password": PASSWORD})).status_code == 200
    assert idp.requests == [DISCOVERY]


@pytest.mark.parametrize("error", ["oidc_rate_limited", "oidc_callback_invalid"])
async def test_rejected_callback_preserves_pending_binding(idp, oidc_app, monkeypatch, error):
    idp.claims["isAdmin"] = True
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        binding = client.cookies[OIDC_TX_COOKIE]
        params = callback.copy()
        with monkeypatch.context() as patch:
            if error == "oidc_rate_limited":
                patch.setattr(application.state.oidc_limiter, "global_limit", 1)
            else:
                params["extra"] = "a" * 16385
            rejected = await client.get(OIDC_CALLBACK_PATH, params=params, headers={"Sec-Fetch-Site": "cross-site"})
        assert_failure(rejected, error)
        assert client.cookies[OIDC_TX_COOKIE] == binding
        assert idp.requests == [DISCOVERY]
        assert_success(await client.get(OIDC_CALLBACK_PATH, params=callback))


@pytest.mark.parametrize(("params", "error"), [
    ([("state", "callback-state")], "oidc_state_invalid"),
    ([("code", "second-code")], "oidc_callback_invalid"),
    ([("iss", "https://other.example.test")], "oidc_callback_invalid"),
    ([("error", "access_denied"), ("error_description", "private<malicious>")], "oidc_access_denied"),
    ([("error", "server_error"), ("error_description", "private<malicious>")], "oidc_provider_error"),
])
async def test_invalid_callback_and_provider_error_do_not_leak_details(idp, oidc_app, params, error):
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp, next_path="/?tab=gallery")
        if any(name == "error" for name, _ in params):
            callback.pop("code")
        response = await client.get(OIDC_CALLBACK_PATH, params=list(callback.items()) + params)
        assert_failure(response, error, clear=True)
        query = parse_qs(urlsplit(response.headers["location"]).query)
        expected = {"error": [error]}
        if error != "oidc_state_invalid":  # A duplicated state never identifies a transaction.
            expected["next"] = ["/?tab=gallery"]
        assert query == expected
    assert idp.requests == [DISCOVERY]


@pytest.mark.parametrize("target", ["//evil.com", "/_colab/login", OIDC_LOGIN, "/.%2f_colab/login"])
async def test_oidc_success_rejects_external_and_self_loop_next(idp, oidc_app, target):
    idp.claims["isAdmin"] = True
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp, next_path=target)
        assert_success(await client.get(OIDC_CALLBACK_PATH, params={**callback, "iss": ISSUER}))


@pytest.mark.parametrize(("endpoint", "error"), [
    ("token", "oidc_token_exchange_failed"),
    ("userinfo", "oidc_userinfo_failed"),
])
@pytest.mark.parametrize("with_result", [False, True])
async def test_casdoor_http_200_error_body_is_rejected(idp, oidc_app, endpoint, error, with_result):
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        document = {"status": "error", "msg": "offline private provider details", "data": None}
        if with_result and endpoint == "token":
            document.update(
                access_token=ACCESS_TOKEN, token_type="Bearer",
                id_token=jwt(idp.key, idp.header, {
                    "iss": ISSUER, "aud": CLIENT_ID, "sub": SUBJECT, "isAdmin": True,
                    "nonce": idp.authorizations[CODE]["nonce"], "exp": idp.now + 120, "iat": idp.now,
                }),
            )
        if with_result and endpoint == "userinfo":
            document.update(sub=SUBJECT, isAdmin=True)
        idp.overrides[endpoint] = JSONResponse(document)
        response = await client.get(OIDC_CALLBACK_PATH, params=callback)
        assert_failure(response, error, clear=True)
        assert "private" not in response.headers["location"]
    assert idp.requests == ([DISCOVERY, "token"] if endpoint == "token" else [DISCOVERY, "token", "jwks", "userinfo"])


@pytest.mark.parametrize("headers", [
    {"alg": "none"}, {"alg": "HS256"}, {"typ": "at+jwt"},
    {"jku": "https://other.example.test/keys"}, {"jwk": {}}, {"x5u": "https://other.example.test/key"},
    {"x5c": []}, {"crit": []},
])
async def test_invalid_jose_header_rejected_before_key_lookup(idp, oidc_app, headers):
    idp.header.update(headers)
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback), "oidc_invalid_token", clear=True)
    assert idp.requests == [DISCOVERY, "token"]


@pytest.mark.parametrize("fault", ["padding", "duplicate-header", "duplicate-claim", "tampered-signature"])
async def test_malformed_or_tampered_jwt_rejected(idp, oidc_app, fault):
    idp.fault = fault
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback), "oidc_invalid_token", clear=True)
    assert "userinfo" not in idp.requests


@pytest.mark.parametrize("claims", [
    {"iss": ISSUER + "/mismatch"},
    {"aud": "other-client"},
    {"aud": [CLIENT_ID, "other-client"]},
    {"aud": [CLIENT_ID, "other-client"], "azp": "other-client"},
    {"aud": CLIENT_ID, "azp": "other-client"},
    {"nonce": "wrong-nonce"},
    {"at_hash": "wrong-access-token-hash"},
    {"exp": True},
    {"nbf": False},
    {"iat": True},
])
async def test_invalid_id_token_claims_fail_before_userinfo(idp, oidc_app, claims):
    idp.claims.update(claims)
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback), "oidc_invalid_token", clear=True)
    assert idp.requests == [DISCOVERY, "token", "jwks"]


@pytest.mark.parametrize(("claim", "offset", "valid"), [
    ("exp", -60, False), ("exp", -59, True),
    ("nbf", 60, True), ("nbf", 61, False),
    ("iat", 60, True), ("iat", 61, False),
    ("iat", -660, True), ("iat", -661, False),
])
async def test_numeric_date_boundaries_with_clock_skew(idp, oidc_app, claim, offset, valid):
    idp.claims.update(aud=[CLIENT_ID, "second-audience"], azp=CLIENT_ID, isAdmin=True)
    idp.claims[claim] = idp.now + offset
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        response = await client.get(OIDC_CALLBACK_PATH, params=callback)
        if valid:
            assert_success(response)
        else:
            assert_failure(response, "oidc_invalid_token", clear=True)
            assert "userinfo" not in idp.requests


@pytest.mark.parametrize(("claims", "userinfo"), [
    ({}, {"sub": "Different-Subject"}),
    ({"email": EMAIL}, {"email": "different@example.test"}),
    ({"isAdmin": "true"}, {}),
    ({}, {"isAdmin": 1}),
    ({"isForbidden": "false"}, {}),
    ({}, {"isForbidden": 0}),
    ({"isDeleted": 0}, {}),
    ({}, {"isAdmin": None}),
    ({"isForbidden": None}, {}),
    ({"email_verified": "true"}, {}),
])
async def test_identity_claims_must_agree_and_use_correct_types(idp, oidc_app, claims, userinfo):
    idp.claims.update({"isAdmin": True} | claims)
    idp.userinfo.update(userinfo)
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        assert_failure(await client.get(OIDC_CALLBACK_PATH, params=callback), "oidc_invalid_token", clear=True)
    assert idp.requests == [DISCOVERY, "token", "jwks", "userinfo"]


@pytest.mark.parametrize(("config", "claims", "userinfo", "allowed"), [
    pytest.param({}, {"isAdmin": True}, {}, True, id="token-admin"),
    pytest.param({}, {}, {"isAdmin": True}, True, id="userinfo-admin"),
    pytest.param({}, {}, {}, False, id="no-admin"),
    pytest.param({}, {"isAdmin": True}, {"isAdmin": False}, False, id="userinfo-denies-admin"),
    pytest.param({}, {"isAdmin": False}, {"isAdmin": True}, False, id="conflicting-admin"),
    pytest.param({}, {"isAdmin": True, "isForbidden": True}, {"isForbidden": False}, False, id="token-forbidden"),
    pytest.param({}, {"isAdmin": True, "isDeleted": True}, {}, False, id="token-deleted"),
    pytest.param({"OIDC_ALLOWED_SUBJECTS": SUBJECT}, {}, {"isForbidden": True}, False, id="allowlisted-forbidden"),
    pytest.param({"OIDC_ALLOWED_SUBJECTS": SUBJECT}, {}, {"isDeleted": True}, False, id="allowlisted-deleted"),
    pytest.param({"OIDC_ALLOWED_SUBJECTS": "unrelated"}, {"isAdmin": True}, {}, False, id="admin-not-allowlisted"),
    pytest.param({"OIDC_ALLOWED_EMAILS": EMAIL.upper()}, {"email": EMAIL.upper()}, {"email": EMAIL, "email_verified": True},
                 True, id="case-insensitive-verified-email"),
    pytest.param({"OIDC_ALLOWED_EMAILS": EMAIL}, {}, {"email": EMAIL}, False, id="verification-required-by-default"),
    pytest.param({"OIDC_ALLOWED_EMAILS": EMAIL, "OIDC_REQUIRE_EMAIL_VERIFIED": "true"},
                 {"email": EMAIL, "email_verified": True}, {"email_verified": False}, False, id="negative-verification"),
    pytest.param({"OIDC_ALLOWED_EMAILS": EMAIL, "OIDC_REQUIRE_EMAIL_VERIFIED": "false"},
                 {"email": EMAIL, "email_verified": False}, {}, True, id="verification-optional"),
    pytest.param({"OIDC_ALLOWED_SUBJECTS": SUBJECT.lower()}, {}, {}, False, id="subject-is-case-sensitive"),
    pytest.param({"OIDC_ALLOWED_SUBJECTS": SUBJECT, "OIDC_ALLOWED_EMAILS": EMAIL},
                 {"email": "different@example.test"}, {}, True, id="subject-match-is-sufficient"),
    pytest.param({"OIDC_ALLOWED_SUBJECTS": "unrelated", "OIDC_ALLOWED_EMAILS": EMAIL},
                 {"email": EMAIL, "email_verified": True}, {}, True, id="email-match-is-sufficient"),
])
async def test_account_admission(idp, oidc_app, config, claims, userinfo, allowed):
    idp.claims.update(claims)
    idp.userinfo.update(userinfo)
    async with oidc_app(**config) as application, browser(application) as client:
        _, callback = await start(client, idp)
        response = await client.get(OIDC_CALLBACK_PATH, params=callback)
        if allowed:
            assert_success(response)
            assert (await client.get(ME)).json()["auth_method"] == "oidc"
        else:
            assert_failure(response, "oidc_forbidden", clear=True)
            assert (await client.get(ME)).status_code == 401


@pytest.mark.parametrize(("claims", "userinfo", "name"), [
    ({"email": " Account@Example.Test ", "preferred_username": "token"}, {"preferred_username": "profile"}, EMAIL),
    ({"preferred_username": "token", "name": "token name"}, {"preferred_username": "  Pro\u0000file\u007f  "}, "Profile"),
    ({"preferred_username": "  Token  "}, {"preferred_username": "\u0000 ", "name": "profile name"}, "Token"),
    ({"name": "token name"}, {"name": " profile name ", "displayName": "display"}, "profile name"),
    ({"displayName": "x" * 150}, {"name": 123}, "x" * 128),
    ({}, {"preferred_username": "", "name": "\u0000"}, f"oidc:{SUBJECT}"),
])
async def test_display_username_precedence_and_sanitization(idp, oidc_app, claims, userinfo, name):
    idp.claims.update({"isAdmin": True} | claims)
    idp.userinfo.update(userinfo)
    async with oidc_app() as application, browser(application) as client:
        _, callback = await start(client, idp)
        assert_success(await client.get(OIDC_CALLBACK_PATH, params=callback))
        assert (await client.get(ME)).json()["username"] == name


async def create_two_sessions(application, idp):
    async with browser(application) as local, browser(application) as remote:
        assert (await local.post(LOGIN, json={"password": PASSWORD})).status_code == 200
        _, callback = await start(remote, idp)
        assert_success(await remote.get(OIDC_CALLBACK_PATH, params=callback))
        assert (await local.get(ME)).json()["auth_method"] == "local"
        assert (await remote.get(ME)).json()["auth_method"] == "oidc"
        return local.cookies[SESSION_COOKIE], remote.cookies[SESSION_COOKIE]


@pytest.mark.parametrize(("change", "local_valid", "oidc_valid"), [
    ("local-password", False, True), ("disable-local", False, True), ("oidc-secret", True, False),
    ("oidc-allowlist", True, False), ("disable-oidc", True, False), ("reorder-emails", True, True),
])
async def test_auth_methods_have_independent_session_credentials(idp, oidc_app, change, local_valid, oidc_valid):
    email_list = f"{EMAIL},second@example.test"
    idp.claims.update(email=EMAIL, email_verified=True)
    async with oidc_app(OIDC_ALLOWED_EMAILS=email_list) as before:
        local, remote = await create_two_sessions(before, idp)

    overrides = {"OIDC_ALLOWED_EMAILS": email_list}
    overrides.update({
        "local-password": {"WEB_AUTH_PASSWORD_HASH": hash_password("changed test password")},
        "disable-local": {"WEB_AUTH_LOCAL_ENABLED": "false", "WEB_AUTH_PASSWORD_HASH": ""},
        "oidc-secret": {"OIDC_CLIENT_SECRET": "new offline secret"},
        "oidc-allowlist": {"OIDC_ALLOWED_EMAILS": "second@example.test"},
        "disable-oidc": {"OIDC_ENABLED": "false"},
        "reorder-emails": {"OIDC_ALLOWED_EMAILS": f"second@example.test,{EMAIL}"},
    }[change])
    async with oidc_app(**overrides) as after, browser(after) as client:
        for method, cookie, valid in (("local", local, local_valid), ("oidc", remote, oidc_valid)):
            response = await client.get(ME, headers={"Cookie": f"{SESSION_COOKIE}={cookie}"})
            assert response.status_code == (200 if valid else 401)
            if valid:
                assert response.json()["auth_method"] == method
    assert idp.requests == [DISCOVERY, "token", "jwks", "userinfo"]


@pytest.mark.parametrize("logged_out", ["local", "oidc"])
async def test_logout_revokes_only_current_session_without_contacting_provider(idp, oidc_app, logged_out):
    idp.claims["isAdmin"] = True
    async with oidc_app() as application, browser(application) as client:
        local, remote = await create_two_sessions(application, idp)
        current, other = (local, remote) if logged_out == "local" else (remote, local)
        headers = {"Cookie": f"{SESSION_COOKIE}={current}"}
        response = await client.post(f"{API}/auth/logout", headers=headers)
        assert response.status_code == 200 and response.json() == {"ok": True}
        assert response.headers["set-cookie"].startswith(f'{SESSION_COOKIE}=""')
        assert (await client.get(ME, headers=headers)).status_code == 401
        assert (await client.get(ME, headers={"Cookie": f"{SESSION_COOKIE}={other}"})).status_code == 200
    assert idp.requests == [DISCOVERY, "token", "jwks", "userinfo"]


def test_oidc_secrets_excluded_from_colab_environment_and_logs(build_app, monkeypatch):
    monkeypatch.setenv("OIDC_CLIENT_SECRET", CLIENT_SECRET)
    application = build_app()
    assert "OIDC_CLIENT_SECRET" not in ColabAdapter(application.state.settings).environment()
    assert redact(CLIENT_SECRET) == "[redacted]"
    credentials = base64.b64encode(b"console:offline secret").decode("ascii")
    binding = f"oidc1.{('A' * 43)}.2000000000.signature"
    compact_jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJvZmZsaW5lIn0.signature"
    values = {key: f"offline-{key}" for key in (
        "code", "state", "nonce", "client_secret", "code_verifier", "session_state", "error_description",
        "access_token", "id_token", "refresh_token",
    )}
    assert redact("OIDC_CLIENT_SECRET=unregistered-secret") == "OIDC_CLIENT_SECRET=[redacted]"
    assert redact(f"Basic {credentials}") == "Basic [redacted]"
    assert redact(f"my_colab_oidc={binding}") == "my_colab_oidc=[redacted]"
    assert redact(f"binding {binding} JWT {compact_jwt}") == "binding [redacted] JWT [redacted]"
    url = OIDC_CALLBACK_PATH + "?" + "&".join(f"{key}={value}" for key, value in values.items()) + "&ok=public"
    assert redact(url) == OIDC_CALLBACK_PATH + "?" + "&".join(f"{key}=[redacted]" for key in values) + "&ok=public"
    ordinary_log = '"state": "READY", WebSocket close code=1008'
    assert redact(ordinary_log) == ordinary_log
