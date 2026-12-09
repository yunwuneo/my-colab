"""Authentication, request isolation, and input validation through public entry points."""

import base64
import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.datastructures import Headers
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from app.core.config import ConfigError, OIDC_TX_COOKIE, SESSION_COOKIE, Settings
from app.core.logging import ControlLogs, DYNAMIC_SECRET_LIMIT, Redactor, redact
from app.core.security import encode, hash_password, request_origin, validate_next_url, validate_download_url, verify_password
from app.main import create_app
from app.models.presets import Preset
from app.services.colab_adapter import ColabAdapter
from app.services.preset_service import PresetService
from worker import bootstrap_comfyui

from conftest import API, CSRF, ORIGIN, PASSWORD, ROOT, install_session

pytestmark = pytest.mark.anyio
LOGIN = f"{API}/auth/login"


def test_missing_password_exits_with_code_two(tmp_path):
    # The app's real startup factory receives an isolated config root and environment.
    script = """
from app import main
from app.core.config import Settings
from pathlib import Path

load = Settings.load
Settings.load = staticmethod(lambda: load(Path.cwd(), env={}))
main.create_app()
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path,
        env={"PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2
    assert "WEB_AUTH_PASSWORD_HASH is required" in result.stderr
    assert not list(tmp_path.iterdir())


def test_scrypt_password_hash(password_hash):
    assert verify_password(PASSWORD, password_hash)
    assert not verify_password(PASSWORD + "!", password_hash)
    for malformed in ("", "sha256$16384$8$1$x$y", "scrypt$1$8$1$x$y",
                      "scrypt$16384$8$1$*$*", password_hash.rsplit("$", 1)[0]):
        assert not verify_password(PASSWORD, malformed)


@pytest.mark.parametrize("path", ["/", "/_colab/"])
async def test_anonymous_html_redirects_to_login(client, path):
    response = await client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 302
    location = urlsplit(response.headers["Location"])
    assert location.path == "/_colab/login"
    assert parse_qs(location.query) == {"next": [path]}


@pytest.mark.parametrize(("method", "path"), [
    ("GET", f"{API}/status"), ("GET", f"{API}/outputs"), ("GET", f"{API}/events"),
    ("POST", "/prompt"), ("GET", "/_colab/js/main.js"), ("GET", LOGIN),
    ("HEAD", "/_colab/healthz"), ("GET", "/_colab/api/unknown"),
    ("GET", f"{API}/chat/status"), ("GET", f"{API}/chat/conversations"),
    ("POST", f"{API}/chat/conversations"), ("GET", "/_colab/css/chat.css"),
    ("POST", f"{API}/slots/text/start"), ("POST", f"{API}/slots/image/stop"),
])
async def test_anonymous_requests_are_denied(client, method, path):
    response = await client.request(method, path)
    assert response.status_code == 401


async def test_anonymous_websocket_is_denied(application, app_server):
    async with app_server(application) as port:
        with pytest.raises(InvalidStatus) as denied:
            async with connect(f"ws://127.0.0.1:{port}/ws", proxy=None):
                pytest.fail("unauthenticated WebSocket was accepted")
    assert denied.value.response.status_code == 401


@pytest.mark.parametrize("path", [
    "/_colab/healthz", "/_colab/login", "/_colab/css/tokens.css", "/_colab/css/base.css",
    "/_colab/css/components.css", "/_colab/css/views.css", "/_colab/js/login.js",
    "/_colab/assets/icons.svg", "/_colab/favicon.ico",
])
async def test_public_login_allowlist(client, path):
    assert (await client.get(path)).status_code == 200


NEXT_PATHS = [("//evil.com", "/_colab/"), ("/\\evil.com", "/_colab/"),
              ("https://evil.com", "/_colab/"), ("/%2fexample.invalid", "/_colab/"), ("/?tab=test", "/?tab=test")]


@pytest.mark.parametrize(("target", "expected"), NEXT_PATHS)
def test_backend_next_requires_safe_local_path(target, expected):
    assert validate_next_url(target) == expected


@pytest.mark.parametrize(("target", "expected"), NEXT_PATHS)
def test_login_submit_redirects_to_safe_local_path(target, expected, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to execute the login JavaScript")
    # Exercise the actual browser submit handler with a minimal DOM and a successful local mock.
    script = """
const fs = require('node:fs');
const vm = require('node:vm');
const button = {};
const elements = new Map();
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, {
    dataset: {}, querySelector: () => button, removeAttribute() {}, setAttribute() {}, focus() {},
    addEventListener(type, handler) { this[type] = handler; },
  });
  return elements.get(id);
}
const context = {document: {getElementById}, window: {addEventListener() {}}, URL, URLSearchParams,
                 AbortController, setTimeout, clearTimeout,
                 location: {origin: 'https://colab.example', search: '?' + new URLSearchParams({next: process.argv[1]}),
                            replace: path => console.log(path)},
                 fetch: async path => ({ok: true, json: async () => {
                   if (!path.endsWith('/providers')) return {};
                   return {local: {enabled: true}, oidc: {enabled: false}};
                 }})};
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), context);
getElementById('login-form').submit({preventDefault() {}});
"""
    result = subprocess.run([node, "-e", script, target, str(ROOT / "app/static/js/login.js")],
                            cwd=tmp_path, env={}, capture_output=True, text=True, timeout=5, check=True)
    assert result.stdout.strip() == expected


async def test_logout_revokes_replayed_cookie(logged_in):
    cookie = logged_in.cookies[SESSION_COOKIE]
    assert (await logged_in.get(f"{API}/auth/me")).status_code == 200
    assert (await logged_in.post(f"{API}/auth/logout")).status_code == 200
    assert SESSION_COOKIE not in logged_in.cookies
    logged_in.cookies.set(SESSION_COOKIE, cookie)
    assert (await logged_in.get(f"{API}/auth/me")).status_code == 401


@pytest.mark.parametrize(("auth_method", "local_enabled"), [("client_secret_basic", True), ("client_secret_post", False)])
async def test_oidc_login_binds_callback_and_rotates_session(settings, password_hash, auth_method, local_enabled):
    issuer = "https://sso.example:444/casdoor"
    oidc_path = f"{API}/auth/oidc"
    origin = "https://console.example"
    redirect = origin + oidc_path + "/callback"
    configured = Settings.load(settings.root, env={
        "WEB_AUTH_LOCAL_ENABLED": str(local_enabled), "WEB_AUTH_PASSWORD_HASH": password_hash if local_enabled else "",
        "PUBLIC_ORIGIN": origin, "OIDC_ENABLED": "true", "OIDC_ISSUER": issuer,
        "OIDC_CLIENT_ID": "console:app", "OIDC_CLIENT_SECRET": "offline client+secret",
        "OIDC_INTERNAL_BASE_URL": "http://127.0.0.1:8000", "OIDC_ALLOWED_EMAILS": "admin@example.test",
    })
    application = create_app(configured)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_numbers()
    jwk = {"kty": "RSA", "kid": "offline-key", "alg": "RS256", "use": "sig",
           "n": encode(public_key.n.to_bytes(256, "big")), "e": "AQAB"}
    requests = []
    authorization = {}

    def provider(request):
        assert request.url.scheme == "http" and request.url.host == "127.0.0.1" and request.url.port == 8000
        assert request.headers["Host"] == "sso.example:444"
        path = request.url.path.removeprefix("/casdoor/")
        requests.append(path)
        if path == ".well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": issuer, "authorization_endpoint": issuer + "/authorize?tenant=local",
                "token_endpoint": issuer + "/token", "userinfo_endpoint": issuer + "/userinfo",
                "jwks_uri": issuer + "/jwks", "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [auth_method],
            })
        if path == "jwks":
            return httpx.Response(200, json={"keys": [jwk]}, headers={"Content-Type": "application/jwk-set+json"})
        access_token = "offline-access-token"
        if path == "userinfo":
            assert request.headers["Authorization"] == "Bearer " + access_token
            return httpx.Response(200, json={"sub": "offline-user", "email_verified": True})
        assert path == "token" and request.method == "POST"
        fields = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        if auth_method.endswith("basic"):
            assert base64.b64decode(request.headers["Authorization"].removeprefix("Basic ")) == b"console%3Aapp:offline+client%2Bsecret"
        else:
            assert "Authorization" not in request.headers
            assert fields.pop("client_id") == configured.oidc_client_id
            assert fields.pop("client_secret") == configured.oidc_client_secret
        verifier = fields.pop("code_verifier")
        assert encode(hashlib.sha256(verifier.encode()).digest()) == authorization["code_challenge"][0]
        assert fields == {"code": "offline-code", "redirect_uri": redirect, "grant_type": "authorization_code"}
        now = int(time.time())
        claims = {
            "iss": issuer, "aud": configured.oidc_client_id, "sub": "offline-user", "iat": now, "exp": now + 60,
            "nonce": authorization["nonce"][0], "at_hash": encode(hashlib.sha256(access_token.encode()).digest()[:16]),
            "email": " Admin@Example.Test ", "email_verified": True,
        }
        segments = [encode(json.dumps(item).encode()) for item in ({"alg": "RS256", "kid": "offline-key"}, claims)]
        signing_input = ".".join(segments)
        signature = private_key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return httpx.Response(200, json={"access_token": access_token, "token_type": "Bearer",
                                        "id_token": signing_input + "." + encode(signature)})

    transport = httpx.ASGITransport(app=application)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider)) as upstream,
        httpx.AsyncClient(transport=transport, base_url=origin, headers={"Origin": origin, **CSRF}) as client,
        httpx.AsyncClient(transport=transport, base_url=origin, headers={"Origin": origin, **CSRF}) as other,
    ):
        application.state.oidc._client = upstream
        methods = await client.get(f"{API}/auth/providers")
        assert methods.json() == {
            "local": {"enabled": local_enabled},
            "oidc": {"enabled": True, "display_name": "SSO", "login_url": oidc_path + "/login"}, "primary": "oidc",
        }
        local = await client.post(LOGIN, json={"password": PASSWORD})
        if local_enabled:
            assert local.json()["auth_method"] == "local"
            old_cookie = client.cookies[SESSION_COOKIE]
            assert (await other.post(LOGIN, json={"password": PASSWORD})).status_code == 200
        else:
            assert local.status_code == 403 and local.json() == {"error": "local_auth_disabled"}

        start = await client.get(oidc_path + "/login", params={"next": "/?tab=gallery"})
        assert start.status_code == 302 and start.headers["Referrer-Policy"] == "no-referrer"
        assert start.headers["Location"].startswith(issuer + "/authorize?tenant=local&")
        assert all(flag in start.headers["Set-Cookie"] for flag in ("HttpOnly", "Secure", "SameSite=lax", f"Path={oidc_path}"))
        authorization.update(parse_qs(urlsplit(start.headers["Location"]).query))
        assert authorization["code_challenge_method"] == ["S256"]
        assert (await other.get(oidc_path + "/login")).status_code == 302
        other_binding = other.cookies[OIDC_TX_COOKIE]
        callback = {"state": authorization["state"][0], "code": "offline-code"}
        rejected = await other.get(redirect, params=callback)
        assert rejected.status_code == 302 and "error=oidc_state_invalid" in rejected.headers["Location"]
        assert "Set-Cookie" not in rejected.headers and other.cookies[OIDC_TX_COOKIE] == other_binding
        assert requests == [".well-known/openid-configuration"]

        completed = await client.get(redirect, params=callback)
        assert completed.status_code == 302 and completed.headers["Location"] == "/?tab=gallery"
        assert OIDC_TX_COOKIE not in client.cookies
        assert requests == [".well-known/openid-configuration", "token", "jwks", "userinfo"]
        account = (await client.get(f"{API}/auth/me")).json()
        assert account["auth_method"] == "oidc" and account["username"] == "admin@example.test"
        replay = await client.get(redirect, params=callback)
        assert "error=oidc_state_invalid" in replay.headers["Location"] and requests.count("token") == 1
        if local_enabled:
            assert (await other.get(f"{API}/auth/me")).json()["auth_method"] == "local"
            assert (await other.get(f"{API}/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={old_cookie}"})).status_code == 401
            assert (await other.post(LOGIN, json={"password": PASSWORD})).status_code == 200
            assert (await client.get(f"{API}/auth/me")).json()["auth_method"] == "oidc"
        assert (await client.post(f"{API}/auth/logout")).status_code == 200


async def test_cookie_candidates_survive_malformed_siblings_and_duplicate_names(logged_in):
    token = logged_in.cookies[SESSION_COOKIE]
    cookie = [(b"cookie", b'garbage=unterminated" stuff; my_colab_session=invalid; my_colab_session_lookalike=ignored'),
              (b"cookie", f'{SESSION_COOKIE}="{token}"; another malformed value'.encode())]
    response = await logged_in.get(f"{API}/auth/me", headers=cookie)
    assert response.status_code == 200
    too_many = "; ".join([f"{SESSION_COOKIE}=invalid"] * 8 + [f"{SESSION_COOKIE}={token}"])
    assert (await logged_in.get(f"{API}/auth/me", headers={"Cookie": too_many})).status_code == 401


def test_trusted_proxy_combines_repeated_forward_headers(application, settings):
    scope = {"type": "http", "scheme": "http", "client": ("127.0.0.1", 1000), "headers": [
        (b"host", b"testserver"), (b"x-forwarded-for", b"198.51.100.5, 198.51.100.6"),
        (b"x-forwarded-for", b"192.0.2.7, 127.0.0.1"),
        (b"x-forwarded-proto", b"http"), (b"x-forwarded-proto", b"http, HTTPS"),
    ]}
    assert application.state.limiter.ip(Request(scope)) == "192.0.2.7"
    assert request_origin(scope, Headers(scope=scope), settings) == ("https", "testserver", 443)


@pytest.mark.parametrize("invalid", ["space in token", "line\nbreak", 'quote"', "back\\slash", "非 ASCII", "x" * 2049])
def test_download_tokens_validated_before_state_is_created(invalid, tmp_path, password_hash):
    with pytest.raises(ConfigError, match="HF_TOKEN has an invalid format"):
        Settings.load(tmp_path, env={"WEB_AUTH_PASSWORD_HASH": password_hash, "HF_TOKEN": invalid})
    assert not (tmp_path / "state").exists()


def test_lms_keys_are_stripped_and_private_key_is_redacted(settings, password_hash, monkeypatch):
    keys = {"LMS_PRIVATE_KEY": "offline-private-lms", "LMS_PUBLIC_KEY": "offline-public-lms", "LMS_KEY_ID": "offline-id"}
    for key, value in keys.items():
        monkeypatch.setenv(key, value)
    settings = Settings.load(settings.root, env={"WEB_AUTH_PASSWORD_HASH": password_hash, **keys})
    create_app(settings)
    assert keys.keys().isdisjoint(ColabAdapter(settings).environment())
    assert redact(keys["LMS_PRIVATE_KEY"]) == "[redacted]"


def test_redactor_retains_static_and_recent_secrets_with_a_size_bound():
    redactor = Redactor()
    redactor.register("static-test-secret", static=True)
    redactor.register("short", "recent-secret")
    for index in range(DYNAMIC_SECRET_LIMIT):
        redactor.register(f"dynamic-secret-{index:03d}")
        if index == 0:
            redactor.register("recent-secret")
    assert len(redactor.dynamic_secrets) == DYNAMIC_SECRET_LIMIT
    assert redactor("short static-test-secret recent-secret dynamic-secret-000 dynamic-secret-127") == (
        "short [redacted] [redacted] dynamic-secret-000 [redacted]"
    )


async def test_changing_password_invalidates_every_existing_session(logged_in, settings):
    first = logged_in.cookies[SESSION_COOKIE]
    assert (await logged_in.post(LOGIN, json={"password": PASSWORD})).status_code == 200
    second = logged_in.cookies[SESSION_COOKIE]
    assert first != second
    changed = create_app(replace(settings, password_hash=hash_password("changed-test-password")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=changed), base_url=ORIGIN,
                                headers={"Origin": ORIGIN}) as client:
        for cookie in (first, second):
            client.cookies.set(SESSION_COOKIE, cookie)
            assert (await client.get(f"{API}/auth/me")).status_code == 401
        assert (await client.post(LOGIN, json={"password": PASSWORD})).status_code == 401
        assert (await client.post(LOGIN, json={"password": "changed-test-password"})).status_code == 200


@pytest.mark.parametrize("spoof", [False, True])
async def test_ip_limit_ignores_forwarded_for_from_untrusted_peer(application, spoof):
    transport = httpx.ASGITransport(app=application, client=("192.0.2.10", 1))
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        for attempt in range(6):
            headers = {"X-Forwarded-For": f"198.51.100.{attempt + 1}"} if spoof else {}
            response = await client.post(LOGIN, json={"password": "invalid"}, headers=headers)
            assert response.status_code == (401 if attempt < 5 else 429)
        assert int(response.headers["Retry-After"]) > 0


async def test_global_login_limit_spans_trusted_proxy_clients(client):
    for attempt in range(21):
        response = await client.post(LOGIN, json={"password": "invalid"},
                                     headers={"X-Forwarded-For": f"198.51.100.{attempt + 1}"})
        assert response.status_code == (401 if attempt < 20 else 429)
    assert int(response.headers["Retry-After"]) > 0


@pytest.mark.parametrize("path", [f"{API}/session/start", "/prompt", f"{API}/slots/text/start",
                                  f"{API}/chat/conversations"])
async def test_mutations_reject_cross_origin(logged_in, path):
    response = await logged_in.post(path, json={}, headers={"Origin": "https://example.invalid"})
    assert response.status_code == 403
    assert response.json()["error"] == "origin_forbidden"


async def test_websocket_rejects_cross_origin(application, logged_in, app_server):
    cookie = {"Cookie": f"{SESSION_COOKIE}={logged_in.cookies[SESSION_COOKIE]}"}
    async with app_server(application) as port:
        with pytest.raises(InvalidStatus) as denied:
            async with connect(f"ws://127.0.0.1:{port}/ws", proxy=None, additional_headers=cookie,
                               origin="https://example.invalid"):
                pytest.fail("cross-origin WebSocket was accepted")
    assert denied.value.response.status_code == 403


@pytest.mark.parametrize("path", ["session/start", "slots/text/start", "chat/conversations",
                                  "chat/conversations/offline-id/stop"])
async def test_control_mutation_requires_csrf_header(logged_in, path):
    del logged_in.headers["X-Requested-With"]
    response = await logged_in.post(f"{API}/{path}", json={})
    assert response.status_code == 403
    assert response.json()["error"] == "csrf_header_required"


class CSPHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        assert tag != "style"
        if tag == "script":
            assert attributes.get("src", "").startswith("/_colab/js/")
            self.in_script = True
        assert all(name != "style" and not name.startswith("on") for name in attributes)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            assert not data.strip()


async def test_control_headers_and_html_are_csp_safe(logged_in):
    for path in ("/_colab/", "/_colab/login", "/_colab/js/login.js", "/_colab/css/chat.css",
                 "/_colab/js/utils/markdown.js", f"{API}/status", f"{API}/chat/status", "/"):
        response = await logged_in.get(path, headers={"Accept": "text/html"})
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
        csp = response.headers["Content-Security-Policy"]
        assert "default-src 'none'" in csp
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "base-uri 'none'" in csp
        assert "'unsafe-inline'" not in csp
        if "text/html" in response.headers["Content-Type"]:
            CSPHTMLParser().feed(response.text)
        if path == "/_colab/":
            assert 'href="/_colab/css/chat.css"' in response.text
            assert 'href="#chat"' in response.text


def test_built_in_presets_are_valid(settings):
    presets = PresetService(settings)
    assert "pure-comfyui" in presets.builtins
    assert all(preset.id == key for key, preset in presets.builtins.items())


@pytest.mark.parametrize(("overrides", "field"), [
    ({"unknown": True}, "unknown"),
    ({"models": [{"url": "https://huggingface.co/model", "path": "checkpoints/../outside"}]}, "models"),
    ({"extra_comfy_args": ["--listen"]}, "extra_comfy_args"),
])
def test_invalid_presets_are_rejected(overrides, field):
    with pytest.raises(ValidationError) as invalid:
        Preset.model_validate({"id": "offline", "name": "Offline", **overrides})
    assert invalid.value.errors()[0]["loc"][0] == field


@pytest.mark.parametrize("url", ["http://huggingface.co/model", "file:///tmp/test",
                                  "https://example.invalid/model", "https://evil.com/?huggingface.co"])
def test_download_url_rejects_invalid_scheme_or_host(url):
    with pytest.raises(ValueError, match="allowlisted"):
        validate_download_url(url)


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "10.0.0.1"])
def test_allowed_host_resolving_to_nonpublic_ip_is_rejected(monkeypatch, ip):
    monkeypatch.setattr(bootstrap_comfyui.socket, "getaddrinfo",
                        lambda *args, **kwargs: [(None, None, None, "", (ip, 443))])
    with pytest.raises(ValueError, match="non-public"):
        bootstrap_comfyui.resolve_public("huggingface.co")


def test_control_log_redacts_plaintext(capsys):
    secret_values = ("offline-hf-value", "offline-bearer", "offline-cookie", "offline-refresh", "offline-agent")
    handler = ControlLogs()
    record = logging.LogRecord(
        "offline", logging.INFO, "", 0,
        "HF_TOKEN=%s Bearer %s my_colab_session=%s refresh_token=%s X-Agent-Token: %s",
        secret_values, None,
    )
    handler.handle(record)
    for output in (capsys.readouterr().out, handler.read(0, 32768)["text"]):
        assert all(secret not in output for secret in secret_values)
        assert output.count("[redacted]") == len(secret_values)


async def test_proxy_isolates_auth_cookie_from_loopback_upstream(logged_in, manager, app_server):
    upstream = FastAPI()

    @upstream.get("/")
    async def echo_cookies(request: Request):
        response = JSONResponse({"cookies": request.cookies})
        for name in (SESSION_COOKIE, OIDC_TX_COOKIE):
            response.set_cookie(name, "upstream-value")
        response.set_cookie("upstream_pref", "light")
        return response

    async with app_server(upstream) as port:
        install_session(manager, port=port)
        original = logged_in.cookies[SESSION_COOKIE]
        logged_in.cookies.set("upstream_pref", "dark")
        logged_in.cookies.set(OIDC_TX_COOKIE, "offline-binding")
        response = await logged_in.get("/")
        assert response.status_code == 200
        assert response.json() == {"cookies": {"upstream_pref": "dark"}}
        assert response.headers.get_list("set-cookie") == ["upstream_pref=light; Path=/; SameSite=lax"]
        assert logged_in.cookies[SESSION_COOKIE] == original
        assert logged_in.cookies[OIDC_TX_COOKIE] == "offline-binding"


def test_static_frontend_assets_avoid_inline_styles_html_and_event_handlers():
    attribute = r"(?:style|on(?!ce\b)[a-z]+)"
    unsafe_property = rf"(?:{attribute}|innerHTML|outerHTML|insertAdjacentHTML)"
    inline_js = re.compile(
        rf"""\.\s*{unsafe_property}\b|\[\s*['"]{unsafe_property}['"]\s*\]"""
        r"""|\bsetAttribute\s*\(\s*['"](?i:style|on[a-z]+)['"]"""
        rf"""|(?:^|[{{,])\s*['"]?{attribute}['"]?\s*:""",
        re.MULTILINE,
    )
    inline_markup = re.compile(r"<(?:style\b|[a-z][^<>]+\s(?:style|on[a-z]+)\s*=)", re.IGNORECASE)
    for asset in sorted((ROOT / "app/static").rglob("*")):
        if asset.suffix not in {".html", ".js", ".css"}:
            continue
        source = asset.read_text(encoding="utf-8")
        if asset.suffix == ".html":
            CSPHTMLParser().feed(source)
        else:
            match = inline_markup.search(source)
            assert match is None, f"{asset.relative_to(ROOT)} embeds inline markup: {match.group()}"
        if asset.suffix == ".js":
            match = inline_js.search(source)
            assert match is None, f"{asset.relative_to(ROOT)} uses prohibited DOM mutation: {match.group()}"
