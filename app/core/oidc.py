"""OIDC discovery, authorization-code exchange, and identity validation."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import re
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import parse_qsl, quote_plus, urlencode, urlunsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.core.config import Settings
from app.core.logging import redact
from app.core.security import decode, encode, oidc_origin, split_oidc_url

MAX_OIDC_RESPONSE_BYTES = 262_144
CACHE_TTL = 3600
JWKS_REFRESH_COOLDOWN = 30.0
RESERVED_AUTH_PARAMETERS = frozenset({
    "access_token", "acr_values", "audience", "authorization_details", "claims", "claims_locales",
    "client_id", "client_secret", "code", "code_challenge", "code_challenge_method", "code_verifier",
    "display", "error", "error_description", "grant_type", "id_token", "id_token_hint", "iss",
    "login_hint", "max_age", "nonce", "prompt", "redirect_uri", "registration", "request",
    "request_uri", "resource", "response_mode", "response_type", "scope", "session_state", "state",
    "ui_locales",
})


class OIDCError(Exception):
    def __init__(self, error_code: str, reason: str):
        super().__init__(error_code)
        self.error_code = error_code
        self.reason = reason


@dataclass(frozen=True)
class _Discovery:
    authorization_endpoint: str
    token_endpoint: str
    userinfo_endpoint: str
    jwks_uri: str
    auth_method: str


@dataclass(frozen=True)
class OIDCIdentity:
    username: str
    grant: str


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("invalid JSON constant")


def _json_object(raw: bytes) -> dict:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _base64url(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid base64url")
    data = decode(value)
    if encode(data) != value:
        raise ValueError("noncanonical base64url")
    return data


def _supports(values, expected: str) -> bool:
    return isinstance(values, list) and all(isinstance(item, str) for item in values) and expected in values


def _parse_signing_key(document):
    if not isinstance(document, dict) or document.get("kty") != "RSA":
        return None
    if document.get("use") not in (None, "sig") or document.get("alg") not in (None, "RS256"):
        return None
    if "key_ops" in document and not _supports(document["key_ops"], "verify"):
        return None
    modulus, exponent = document.get("n"), document.get("e")
    if any(not isinstance(part, str) or len(part) > 1366 for part in (modulus, exponent)):
        return None
    try:
        n = int.from_bytes(_base64url(modulus), "big")
        e = int.from_bytes(_base64url(exponent), "big")
        if 2048 <= n.bit_length() <= 8192 and 3 <= e < n and e % 2:
            return document.get("kid"), rsa.RSAPublicNumbers(e, n).public_key()
    except ValueError:
        pass
    return None


def _numeric_date(value) -> bool:
    if type(value) not in (int, float) or value <= 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _same_claim(value, expected: str) -> bool:
    return isinstance(value, str) and value.isascii() and hmac.compare_digest(value, expected)


def _claim(source: dict, key: str, expected_type: type):
    value = source.get(key)
    if key in source and type(value) is not expected_type:
        raise OIDCError("oidc_invalid_token", f"invalid_{key}")
    return value


def _both_sources(id_token, userinfo, key):
    values = [_claim(source, key, bool) for source in (id_token, userinfo)]
    supplied = [value for value in values if value is not None]
    return bool(supplied) and all(supplied)


class OIDCClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._issuer = split_oidc_url(settings.oidc_issuer)
        self._origin = oidc_origin(self._issuer)
        self._internal = (split_oidc_url(settings.oidc_internal_base_url)
                          if settings.oidc_internal_base_url else None)
        self._client: httpx.AsyncClient | None = None
        self._discovery_lock = asyncio.Lock()
        self._metadata: _Discovery | None = None
        self._discovery_until = 0.0
        self._jwks_lock = asyncio.Lock()
        self._jwks_uri: str | None = None
        self._jwks_until = 0.0
        self._jwks_attempt = 0.0
        self._keys: list[tuple[str | None, rsa.RSAPublicKey]] = []

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=self.settings.oidc_use_proxy,
                follow_redirects=False,
                timeout=httpx.Timeout(self.settings.oidc_http_timeout),
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            )
        return self._client

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _endpoint(self, value, *, authorization=False):
        if not isinstance(value, str):
            raise ValueError("missing endpoint URL")
        parsed = split_oidc_url(value, allow_query=authorization)
        if oidc_origin(parsed) != self._origin:
            raise ValueError("endpoint origin differs from the issuer")
        return parsed

    async def _request(self, method, url, error_code, *, jwks=False, headers=None, **kwargs):
        request_headers = {"Accept": "application/json", "Accept-Encoding": "identity", **(headers or {})}
        media_types = {"application/json"}
        if jwks:
            media_types.add("application/jwk-set+json")
            request_headers["Accept"] += ", application/jwk-set+json"
        try:
            parsed = self._endpoint(url)
            if self._internal is not None:
                url = urlunsplit((self._internal.scheme, self._internal.netloc, parsed.path, "", ""))
                request_headers["Host"] = self._issuer.netloc
            async with asyncio.timeout(self.settings.oidc_http_timeout):
                async with self._http().stream(method, url, headers=request_headers, **kwargs) as response:
                    if response.status_code != 200:
                        raise OIDCError(error_code, f"http_{response.status_code}")
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if content_type not in media_types:
                        raise OIDCError(error_code, "invalid_content_type")
                    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                        raise OIDCError(error_code, "unexpected_content_encoding")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > MAX_OIDC_RESPONSE_BYTES:
                            raise OIDCError(error_code, "response_too_large")
                        body.extend(chunk)
                    return _json_object(body)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RecursionError):
            raise OIDCError(error_code, "invalid_upstream_response") from None

    async def discover(self) -> _Discovery:
        async with self._discovery_lock:
            if self._metadata is not None and time.monotonic() < self._discovery_until:
                return self._metadata
            error_code = "oidc_discovery_failed"
            document = await self._request(
                "GET", f"{self.settings.oidc_issuer}/.well-known/openid-configuration", error_code,
            )
            try:
                if document.get("issuer") != self.settings.oidc_issuer:
                    raise ValueError("issuer mismatch")
                authorization_url = document.get("authorization_endpoint")
                authorization = self._endpoint(authorization_url, authorization=True)
                if ";" in authorization.query or any(
                    name.lower() in RESERVED_AUTH_PARAMETERS
                    for name, _ in parse_qsl(authorization.query, keep_blank_values=True, errors="strict")
                ):
                    raise ValueError("reserved authorization parameter")
                for endpoint in ("token_endpoint", "userinfo_endpoint", "jwks_uri"):
                    self._endpoint(document.get(endpoint))
                if not _supports(document.get("code_challenge_methods_supported"), "S256"):
                    raise ValueError("S256 unsupported")
                if ("id_token_signing_alg_values_supported" in document
                        and not _supports(document["id_token_signing_alg_values_supported"], "RS256")):
                    raise ValueError("RS256 unsupported")
                methods = document.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
                method = next((item for item in ("client_secret_basic", "client_secret_post")
                               if _supports(methods, item)), None)
                if method is None:
                    raise ValueError("token authentication unsupported")
            except ValueError as exc:
                raise OIDCError(error_code, str(exc)) from None
            self._metadata = _Discovery(
                authorization_url, document["token_endpoint"], document["userinfo_endpoint"], document["jwks_uri"], method,
            )
            self._discovery_until = time.monotonic() + CACHE_TTL
            return self._metadata

    async def authorization_url(self, state: str, nonce: str, code_verifier: str) -> str:
        discovery = await self.discover()
        query = urlencode({
            "response_type": "code", "client_id": self.settings.oidc_client_id,
            "redirect_uri": self.settings.oidc_redirect_uri, "scope": " ".join(self.settings.oidc_scopes),
            "state": state, "nonce": nonce, "code_challenge_method": "S256",
            "code_challenge": encode(hashlib.sha256(code_verifier.encode("ascii")).digest()),
        })
        url = discovery.authorization_endpoint
        separator = "?" if "?" not in url else "" if url.endswith(("?", "&")) else "&"
        return f"{url}{separator}{query}"

    async def _refresh_jwks(self, uri):
        self._jwks_attempt = time.monotonic()
        code = "oidc_jwks_failed"
        document = await self._request("GET", uri, code, jwks=True)
        keys = document.get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 64:
            raise OIDCError(code, "invalid_key_set")
        parsed = [key for item in keys if (key := _parse_signing_key(item)) is not None]
        if not parsed:
            raise OIDCError(code, "no_signing_keys")
        self._keys, self._jwks_uri = parsed, uri
        self._jwks_until = time.monotonic() + CACHE_TTL
        self._jwks_attempt = time.monotonic()

    async def _signing_key(self, uri, kid):
        async with self._jwks_lock:
            if self._jwks_uri != uri or time.monotonic() >= self._jwks_until:
                await self._refresh_jwks(uri)
            if kid is None:
                matching = self._keys
            else:
                matching = [key for key in self._keys if key[0] == kid]
                if not matching and time.monotonic() - self._jwks_attempt >= JWKS_REFRESH_COOLDOWN:
                    await self._refresh_jwks(uri)
                    matching = [key for key in self._keys if key[0] == kid]
            if len(matching) != 1:
                raise OIDCError("oidc_invalid_token", "signing_key_not_unique")
            return matching[0][1]

    async def _exchange(self, discovery, code, code_verifier):
        error_code = "oidc_token_exchange_failed"
        fields = {
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.settings.oidc_redirect_uri,
            "code_verifier": code_verifier,
        }
        headers = {}
        client_id, secret = self.settings.oidc_client_id, self.settings.oidc_client_secret
        if discovery.auth_method == "client_secret_basic":
            encoded = base64.b64encode(f"{quote_plus(client_id)}:{quote_plus(secret)}".encode("ascii")).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"
        else:
            fields.update(client_id=client_id, client_secret=secret)
        document = await self._request("POST", discovery.token_endpoint, error_code, data=fields, headers=headers)
        access, identity = document.get("access_token"), document.get("id_token")
        redact.register(access, identity, document.get("refresh_token"))
        token_type = document.get("token_type")
        if document.get("error") or document.get("status") == "error":
            raise OIDCError(error_code, "provider_error")
        if not isinstance(token_type, str) or token_type.lower() != "bearer":
            raise OIDCError(error_code, "invalid_token_type")
        if not isinstance(access, str) or not re.fullmatch(r"[!-~]{1,8192}", access):
            raise OIDCError(error_code, "invalid_access_token")
        if not isinstance(identity, str) or not 1 <= len(identity) <= 16384 or not identity.isascii():
            raise OIDCError(error_code, "invalid_id_token")
        return access, identity

    async def _verify_id_token(self, uri, token, access_token, nonce):
        error_code = "oidc_invalid_token"
        try:
            header_segment, payload_segment, signature_segment = token.split(".")
            header = _json_object(_base64url(header_segment))
            signature = _base64url(signature_segment)
            typ = header.get("typ")
            kid = header.get("kid")
            if (header.get("alg") != "RS256"
                    or "typ" in header and (not isinstance(typ, str) or typ.lower() != "jwt")
                    or "kid" in header and (not isinstance(kid, str) or not 1 <= len(kid) <= 256)
                    or {"jku", "jwk", "x5u", "x5c", "crit"} & header.keys()):
                raise OIDCError(error_code, "invalid_jwt_header")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", payload_segment):
                raise OIDCError(error_code, "invalid_jwt_payload")
            key = await self._signing_key(uri, kid)
            key.verify(signature, f"{header_segment}.{payload_segment}".encode("ascii"),
                       padding.PKCS1v15(), hashes.SHA256())
            claims = _json_object(_base64url(payload_segment))
        except (InvalidSignature, ValueError, RecursionError):
            raise OIDCError(error_code, "invalid_jwt") from None
        self._validate_claims(claims, access_token, nonce)
        return claims

    def _validate_claims(self, claims, access_token, nonce):
        error_code = "oidc_invalid_token"
        subject = claims.get("sub")
        if (claims.get("iss") != self.settings.oidc_issuer or not isinstance(subject, str)
                or not re.fullmatch(r"[!-~]{1,255}", subject)):
            raise OIDCError(error_code, "invalid_issuer_or_subject")
        audiences = claims.get("aud")
        if isinstance(audiences, str):
            audiences = [audiences]
        client_id = self.settings.oidc_client_id
        if (not isinstance(audiences, list) or not audiences
                or not all(isinstance(item, str) and item for item in audiences) or client_id not in audiences
                or (len(audiences) > 1 or "azp" in claims) and claims.get("azp") != client_id):
            raise OIDCError(error_code, "invalid_audience")

        now, skew = time.time(), self.settings.oidc_clock_skew
        exp, iat, nbf = claims.get("exp"), claims.get("iat"), claims.get("nbf")
        if (not _numeric_date(exp) or not now - skew < exp
                or not _numeric_date(iat) or not now - 600 - skew <= iat <= now + skew
                or "nbf" in claims and (not _numeric_date(nbf) or now + skew < nbf)):
            raise OIDCError(error_code, "invalid_token_time")
        if not _same_claim(claims.get("nonce"), nonce):
            raise OIDCError(error_code, "nonce_mismatch")
        if "at_hash" in claims:
            expected = encode(hashlib.sha256(access_token.encode("ascii")).digest()[:16])
            if not _same_claim(claims["at_hash"], expected):
                raise OIDCError(error_code, "access_token_hash_mismatch")

    def _identity(self, claims, userinfo) -> OIDCIdentity:
        subject = claims["sub"]
        if userinfo.get("sub") != subject:
            raise OIDCError("oidc_invalid_token", "userinfo_subject_mismatch")
        sources = (claims, userinfo)
        for flag in ("isForbidden", "isDeleted"):
            for source in sources:
                if _claim(source, flag, bool) is True:
                    raise OIDCError("oidc_forbidden", flag)
        is_admin = _both_sources(claims, userinfo, "isAdmin")
        email_verified = _both_sources(claims, userinfo, "email_verified")
        token_email, userinfo_email = [
            (_claim(source, "email", str) or "").strip().lower() for source in sources
        ]
        if token_email and userinfo_email and token_email != userinfo_email:
            raise OIDCError("oidc_invalid_token", "email_mismatch")
        email = userinfo_email or token_email
        settings = self.settings
        if settings.oidc_allowed_subjects or settings.oidc_allowed_emails:
            if subject in settings.oidc_allowed_subjects:
                grant = "subject_allowlist"
            elif email in settings.oidc_allowed_emails:
                if settings.oidc_require_email_verified and not email_verified:
                    raise OIDCError("oidc_forbidden", "email_unverified")
                grant = "email_allowlist"
            else:
                raise OIDCError("oidc_forbidden", "not_in_allowlist")
        elif is_admin:
            grant = "casdoor_admin"
        else:
            raise OIDCError("oidc_forbidden", "not_admin")

        display_names = [email]
        for key in ("preferred_username", "name", "displayName"):
            display_names.extend(source.get(key) for source in (userinfo, claims))
        for name in display_names:
            if isinstance(name, str):
                cleaned = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]", "", name).strip()[:128]
                if cleaned:
                    return OIDCIdentity(cleaned, grant)
        return OIDCIdentity(f"oidc:{subject}"[:128], grant)

    async def authenticate(self, code: str, code_verifier: str, nonce: str) -> OIDCIdentity:
        discovery = await self.discover()
        access, token = await self._exchange(discovery, code, code_verifier)
        claims = await self._verify_id_token(discovery.jwks_uri, token, access, nonce)
        error_code = "oidc_userinfo_failed"
        userinfo = await self._request("GET", discovery.userinfo_endpoint, error_code,
                                       headers={"Authorization": f"Bearer {access}"})
        if userinfo.get("error") or userinfo.get("status") == "error":
            raise OIDCError(error_code, "provider_error")
        return self._identity(claims, userinfo)
