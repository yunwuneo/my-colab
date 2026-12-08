"""Password, cookie, request-origin and artifact validation."""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import ipaddress
import re
import secrets
import time
import unicodedata
from urllib.parse import unquote, urlsplit

from worker.bootstrap_comfyui import (
    download_host as validate_download_url,
    public_address as validate_public_ip,
    resolve_public as resolve_public_ips,
)

INLINE = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
          "gif": "image/gif", "mp4": "video/mp4", "webm": "video/webm"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode(value: str) -> bytes:
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${encode(salt)}${encode(key)}"


@functools.lru_cache(maxsize=4)
def parse_password_hash(value: str) -> tuple[bytes, bytes]:
    algorithm, n, r, p, salt, key = value.split("$")
    if (algorithm, n, r, p) != ("scrypt", "16384", "8", "1"):
        raise ValueError("invalid scrypt parameters")
    salt_bytes, key_bytes = decode(salt), decode(key)
    if not 16 <= len(salt_bytes) <= 64 or len(key_bytes) != 32:
        raise ValueError("invalid scrypt data")
    return salt_bytes, key_bytes


def verify_password(password: str, value: str) -> bool:
    try:
        salt, key = parse_password_hash(value)
    except ValueError:
        return False
    derived = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=len(key))
    return hmac.compare_digest(derived, key)


def sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def sign_cookie(secret: bytes, sid: str, expires: int) -> str:
    data = f"v1.{sid}.{expires}"
    signature = encode(hmac.digest(secret, data.encode(), "sha256"))
    return f"{data}.{signature}"


def verify_cookie(secret: bytes, value: str) -> tuple[str, int] | None:
    if len(value) > 200:
        return None
    try:
        version, sid, expires, _signature = value.split(".")
        exp = int(expires)
        if version != "v1" or exp <= time.time() or not re.fullmatch(r"[A-Za-z0-9_-]{43}", sid):
            return None
        if hmac.compare_digest(sign_cookie(secret, sid, exp).encode(), value.encode()):
            return sid_hash(sid), exp
    except ValueError:
        pass
    return None


def validate_next_url(value: str | None, default="/_colab/") -> str:
    if not value or len(value) > 4096:
        return default
    decoded = value
    for _ in range(5):
        if not decoded.startswith("/") or decoded.startswith("//") or "\\" in decoded:
            return default
        if any(ord(char) <= 32 or ord(char) == 127 for char in decoded):
            return default
        next_value = unquote(decoded)
        if next_value == decoded:
            return value
        decoded = next_value
    return default


def origin_tuple(value: str, *, referer=False):
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return None
        if not referer and (parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            return None
        return parsed.scheme, parsed.hostname.rstrip(".").lower(), parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


def trusted_peer(scope, settings) -> bool:
    try:
        address = ipaddress.ip_address((scope.get("client") or ("", 0))[0])
        return any(address in ipaddress.ip_network(value, strict=False) for value in settings.trusted_proxies)
    except ValueError:
        return False


def request_origin(scope, headers, settings):
    if settings.public_origin:
        return origin_tuple(settings.public_origin)
    scheme = scope.get("scheme", "http")
    if scheme in {"ws", "wss"}:
        scheme = {"ws": "http", "wss": "https"}[scheme]
    if trusted_peer(scope, settings):
        forwarded = ",".join(headers.getlist("x-forwarded-proto")).split(",")[-1].strip().lower()
        if forwarded in {"http", "https"}:
            scheme = forwarded
    return origin_tuple(f"{scheme}://{headers.get('host', '')}")


def same_origin(scope, headers, settings, *, websocket=False) -> bool:
    target = request_origin(scope, headers, settings)
    origin = headers.get("origin")
    referer = headers.get("referer")
    site = headers.get("sec-fetch-site")
    if not target or (site is not None and site != "same-origin"):
        return False
    if origin is not None:
        return origin_tuple(origin) == target
    if websocket:
        return False
    if referer is not None:
        return origin_tuple(referer, referer=True) == target
    return site == "same-origin"


def safe_filename(value: str, fallback="output") -> str:
    normalized = unicodedata.normalize("NFKC", value)
    cleaned = re.sub(r"[^\w .()+-]", "_", normalized).strip(" .")
    if len(cleaned.encode()) > 180:
        stem, sep, suffix = cleaned.rpartition(".")
        extension = sep + suffix if sep and len(suffix) <= 12 else ""
        cleaned = (stem if extension else cleaned).encode()[:160].decode(errors="ignore") + extension
    return cleaned or fallback


def remote_path_parts(subfolder: str, filename: str):
    parts = subfolder.split("/") if subfolder else []
    if any(not item or item in (".", "..") or "\\" in item or "/" in item or
           any(ord(char) < 32 for char in item) for item in [*parts, filename]):
        raise ValueError("invalid output path")
    return parts, filename
