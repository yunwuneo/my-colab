"""Streaming reverse proxy for the authenticated ComfyUI tab."""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import zlib
from functools import partial
from urllib.parse import urlsplit

import httpx
from anyio import CancelScope
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.core.config import PROTECTED_COOKIES, private_dir
from app.drivers.registry import DRIVERS
from app.middleware.auth_asgi import CSP
from app.models.schemas import TunnelState
from .session_manager import RUNNING

HOP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
       b"te", b"trailer", b"transfer-encoding", b"upgrade", b"proxy-connection"}
QUIET = {"/queue", "/system_stats", "/internal/logs/raw"}
ASSET_PATH = re.compile(
    rb"/assets/[A-Za-z0-9._-]+-[A-Za-z0-9_-]{6,}\.(?:js|mjs|css|woff2|woff|ttf|svg|png|webp|jpg|jpeg|ico)"
)
ASSET_FILE = re.compile(r"([a-f0-9]{64})\.(?:bin|gz|json)")
ASSET_MAX_BYTES = 8 * 1024 * 1024
ASSET_CACHE_MAX_BYTES = 256 * 1024 * 1024
ASSET_BYPASS_HEADERS = {"authorization", "range", "if-range", "if-match", "if-unmodified-since"}
ASSET_REBUILT_HEADERS = {
    b"cache-control", b"content-encoding", b"content-length", b"content-type", b"etag", b"date", b"age", b"expires",
}
IMMUTABLE = "private, max-age=31536000, immutable"
CONTENT_DIGEST_HEADERS = ("content-md5", "digest", "content-digest", "repr-digest")
ENCODING_QUALITY = re.compile(r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)")


class BodyTooLarge(Exception):
    pass


def strip_hop(raw):
    extra = set()
    for key, value in raw:
        if key.lower() == b"connection":
            extra.update(item.strip().lower() for item in value.split(b","))
    return [(key.lower(), value) for key, value in raw if key.lower() not in HOP | extra]


def strip_protected_cookies(value):
    return b"; ".join(
        part.strip() for part in value.split(b";")
        if part.strip() and part.partition(b"=")[0].strip().lower() not in PROTECTED_COOKIES
    )


def upstream_headers(raw, local, *, websocket=False):
    outgoing = []
    for key, value in strip_hop(raw):
        if key == b"host" or key.startswith(b"x-forwarded-") or key == b"forwarded":
            continue
        if websocket and (key.startswith(b"sec-websocket-") or key == b"origin"):
            continue
        if key == b"cookie":
            value = strip_protected_cookies(value)
            if not value:
                continue
        if key == b"origin":
            value = local.encode()
        if key == b"referer":
            try:
                parsed = urlsplit(value.decode("latin-1"))
                path = parsed.path
                if not path.startswith("/"):
                    continue
                value = (local + path + ("?" + parsed.query if parsed.query else "")).encode("latin-1")
            except ValueError:
                continue
        outgoing.append((key, value))
    return outgoing


def safe_location(value, port):
    try:
        parsed = urlsplit(value.decode("latin-1"))
        if parsed.hostname in {"127.0.0.1", "localhost", "::1"} and parsed.port in {port, 8188}:
            path = parsed.path or "/"
            if path.startswith(("//", "/\\")):
                return b"/"
            target = path + ("?" + parsed.query if parsed.query else "") + ("#" + parsed.fragment if parsed.fragment else "")
            return target.encode("latin-1")
    except ValueError:
        pass
    return value


def output_headers(raw, port):
    outgoing = []
    for key, value in strip_hop(raw):
        if key == b"set-cookie" and value.partition(b"=")[0].strip().lower() in PROTECTED_COOKIES:
            continue
        if key == b"location":
            value = safe_location(value, port)
        outgoing.append((key, value))
    return outgoing


def accepts_gzip(headers):
    accepted = {}
    for item in ",".join(headers.getlist("accept-encoding")).split(","):
        coding, separator, parameters = item.strip().lower().partition(";")
        coding = coding.strip()
        if coding not in {"gzip", "*"}:
            continue
        enabled = True
        if separator:
            name, _, quality = parameters.partition("=")
            quality = quality.strip()
            enabled = name.strip() == "q" and ENCODING_QUALITY.fullmatch(quality) is not None and float(quality) > 0
        accepted[coding] = accepted.get(coding, True) and enabled
    return accepted.get("gzip", accepted.get("*", False))


def header_tokens(values):
    return {token.strip().lower() for value in values for token in value.split(",")}


def cache_directives(headers):
    return {token.partition("=")[0].strip() for token in header_tokens(headers.getlist("cache-control"))}


def upstream_length(headers):
    try:
        return int(headers["content-length"])
    except (KeyError, ValueError):
        return None


def media_type(headers):
    return headers.get("content-type", "").partition(";")[0].strip().lower()


def cacheable_asset(response, headers, length):
    upstream = response.headers
    return (response.status_code == 200 and "set-cookie" not in upstream and "content-range" not in upstream
            and upstream.get("content-encoding", "identity").strip().lower() == "identity"
            and not header_tokens(headers.getlist("vary")) - {"accept-encoding", ""}
            and not cache_directives(headers) & {"no-store", "private", "no-transform"}
            and media_type(headers) != "text/event-stream"
            and (length is None or length <= ASSET_MAX_BYTES))


def compressible(media):
    return media != "text/event-stream" and (
        media.startswith("text/") or media.endswith(("+json", "+xml"))
        or media in {"application/javascript", "application/json", "image/svg+xml", "application/wasm"}
    )


def vary_accept_encoding(headers):
    if not header_tokens(headers.getlist("vary")) & {"accept-encoding", "*"}:
        headers.append("Vary", "Accept-Encoding")


def gzip_headers(headers):
    del headers["content-length"]
    for name in CONTENT_DIGEST_HEADERS:
        del headers[name]
    headers["Content-Encoding"] = "gzip"
    etag = headers.get("etag", "")
    if etag.startswith('"'):
        headers["ETag"] = f"W/{etag}"


async def gzip_stream(body):
    compressor = zlib.compressobj(5, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    async for chunk in body:
        compressed = compressor.compress(chunk)
        if compressed:
            yield compressed
    yield compressor.flush()


class ProxyStream(StreamingResponse):
    def __init__(self, body, headers, close, status_code=200):
        super().__init__(body, status_code=status_code)
        self.raw_headers = headers.raw
        self.close_stream = close

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await self.close_stream()


def atomic_asset_write(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


class AssetCache:
    def __init__(self, directory):
        self.directory = directory
        self.max_bytes = ASSET_CACHE_MAX_BYTES
        self.lock = threading.Lock()
        self.entries = None

    def open(self, key, path, gzip_ok):
        with self.lock:
            try:
                metadata = json.loads((self.directory / f"{key}.json").read_bytes())
                if metadata["path"] != path:
                    return None
                if gzip_ok and metadata["gz_size"]:
                    try:
                        return metadata, self._open_body(key, "gz", metadata["gz_size"]), True
                    except OSError:
                        pass
                return metadata, self._open_body(key, "bin", metadata["size"]), False
            except (OSError, ValueError, KeyError, TypeError):
                return None

    def _open_body(self, key, suffix, size):
        stream = (self.directory / f"{key}.{suffix}").open("rb")
        try:
            if os.fstat(stream.fileno()).st_size != size:
                raise OSError("Asset cache size mismatch")
            return stream
        except OSError:
            stream.close()
            raise

    def _scan(self):
        private_dir(self.directory)
        entries = {}
        with os.scandir(self.directory) as files:
            for file in files:
                match = ASSET_FILE.fullmatch(file.name)
                if not file.is_file(follow_symlinks=False):
                    continue
                if match:
                    key = match[1]
                    stat = file.stat(follow_symlinks=False)
                    mtime, size = entries.get(key, (0, 0))
                    entries[key] = (max(mtime, stat.st_mtime_ns), size + stat.st_size)
                elif file.name.startswith(".") and ASSET_FILE.fullmatch(file.name[1:].rsplit(".", 1)[0]):
                    os.unlink(file.path)
        return entries

    def _remove(self, key):
        for suffix in ("json", "bin", "gz"):
            (self.directory / f"{key}.{suffix}").unlink(missing_ok=True)
        self.entries.pop(key, None)

    def store(self, key, path, data, headers):
        content_type = headers.get("content-type", "application/octet-stream")
        compressed = gzip.compress(data, compresslevel=5, mtime=0) if compressible(media_type(headers)) else b""
        if len(compressed) >= len(data):
            compressed = b""
        metadata = {
            "path": path, "content_type": content_type, "etag": f'"{hashlib.sha256(data).hexdigest()}"',
            "size": len(data), "gz_size": len(compressed),
            # Preserve upstream security policies and repeated header fields on cache hits.
            "headers": [(name.decode("latin-1"), value.decode("latin-1"))
                        for name, value in headers.raw if name not in ASSET_REBUILT_HEADERS],
        }
        encoded = json.dumps(metadata).encode()
        size = len(data) + len(compressed) + len(encoded)
        if size > self.max_bytes:
            return None
        with self.lock:
            writing = False
            try:
                if self.entries is None:
                    self.entries = self._scan()
                if key in self.entries:
                    self._remove(key)
                total = size + sum(entry[1] for entry in self.entries.values())
                if total > self.max_bytes:
                    for old_key in sorted(self.entries, key=lambda item: self.entries[item][0]):
                        total -= self.entries[old_key][1]
                        self._remove(old_key)
                        if total <= self.max_bytes:
                            break
                writing = True
                atomic_asset_write(self.directory / f"{key}.bin", data)
                if compressed:
                    atomic_asset_write(self.directory / f"{key}.gz", compressed)
                manifest = self.directory / f"{key}.json"
                atomic_asset_write(manifest, encoded)
                self.entries[key] = (manifest.stat().st_mtime_ns, size)
            except OSError:
                if writing:
                    with contextlib.suppress(OSError):
                        self._remove(key)
                self.entries = None
                return None
        return metadata, compressed


def file_chunks(stream):
    while chunk := stream.read(64 * 1024):
        yield chunk


def asset_response(request, metadata, body, use_gzip):
    headers = MutableHeaders(raw=[(name.encode("latin-1"), value.encode("latin-1"))
                                  for name, value in metadata["headers"]])
    headers["Cache-Control"] = IMMUTABLE
    headers["ETag"] = metadata["etag"]
    headers["Content-Type"] = metadata["content_type"]
    vary_accept_encoding(headers)
    if use_gzip:
        gzip_headers(headers)
    headers["Content-Length"] = str(metadata["gz_size"] if use_gzip else metadata["size"])
    if_none_match = ",".join(request.headers.getlist("if-none-match"))
    tags = re.findall(r'(?:^|,)[ \t]*(?:W/)?("[^"]*")[ \t]*(?=,|$)', if_none_match)
    not_modified = if_none_match.strip() == "*" or metadata["etag"] in tags
    if not_modified:
        del headers["Content-Length"]
        del headers["Content-Encoding"]
    if not_modified or request.method == "HEAD":
        if not isinstance(body, bytes):
            body.close()
        response = Response(status_code=304 if not_modified else 200)
    elif isinstance(body, bytes):
        response = Response(body)
    else:
        return ProxyStream(file_chunks(body), headers, partial(run_in_threadpool, body.close))
    response.raw_headers = headers.raw
    return response


async def replay_body(data, first=b"", remaining=None):
    if data:
        yield data
    if first:
        yield first
    if remaining is not None:
        async for chunk in remaining:
            yield chunk


async def buffer_asset(body):
    data = bytearray()
    async for chunk in body:
        if len(data) + len(chunk) > ASSET_MAX_BYTES:
            return None, replay_body(bytes(data), chunk, body)
        data.extend(chunk)
    data = bytes(data)
    return data, replay_body(data)


def counts_activity(method, path):
    normalized = path.rstrip("/")
    if normalized.startswith("/api/"):
        normalized = normalized[4:]
    return normalized not in QUIET and method in {"POST", "PUT", "PATCH", "DELETE"}


def websocket_activity(data):
    if isinstance(data, bytes):
        return data not in (b"ping", b"pong", b"")
    text = data.strip()
    if text.lower() in {"", "ping", "pong"}:
        return False
    if len(text) <= 1024 and text.startswith("{"):
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            return True
        if isinstance(message, dict) and message.get("type") in ("ping", "pong"):
            return False
    return True


class ProxyService:
    def __init__(self, settings, manager):
        self.settings = settings
        self.manager = manager
        self.max_body = settings.proxy_max_upload_mb * 1024 * 1024
        self.client = httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(120, connect=5),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=64, keepalive_expiry=60.0),
        )
        self.assets = AssetCache(settings.state_dir / "asset_cache")
        self.asset_fills = asyncio.Semaphore(8)
        self.activity_task = None

    async def close(self):
        if self.activity_task:
            self.activity_task.cancel()
            await asyncio.gather(self.activity_task, return_exceptions=True)
        await self.client.aclose()

    def target(self):
        if self.manager.state in RUNNING and self.manager.tunnel.state == TunnelState.CONNECTED:
            port = self.manager.tunnel.service_port
            driver = DRIVERS.get(self.manager.session["driver"]) if self.manager.session else None
            if port and driver and driver.proxy_enabled is True:
                return port
        return None

    def activity(self):
        self.manager.last_activity = time.monotonic()
        if self.activity_task is None or self.activity_task.done():
            self.activity_task = asyncio.create_task(self._keepalive())

    async def _keepalive(self):
        with contextlib.suppress(HTTPException):
            await self.manager.keepalive()

    def gate(self, request):
        if request.method == "GET" and request.url.path == "/" and "text/html" in request.headers.get("accept", ""):
            path = self.settings.root / "app" / "static" / "gate.html"
            if path.is_file():
                return FileResponse(path, headers={"Cache-Control": "no-store", "Content-Security-Policy": CSP})
            return HTMLResponse(
                '<!doctype html><html lang="en"><title>Runtime unavailable</title>'
                '<body><p>ComfyUI is unavailable.</p><a href="/_colab/">Control panel</a></body></html>',
                503, headers={"Retry-After": "5", "Cache-Control": "no-store"},
            )
        return JSONResponse({"error": "runtime_not_ready", "state": self.manager.state,
                             "tunnel_state": self.manager.tunnel.state}, 503, headers={"Retry-After": "5"})

    @staticmethod
    def raw_target(scope):
        path = scope.get("raw_path") or scope["path"].encode()
        query = scope.get("query_string")
        return path + (b"?" + query if query else b"")

    async def http(self, request):
        port = self.target()
        if port is None:
            return self.gate(request)
        length = request.headers.get("content-length")
        if length is not None:
            if not length.isascii() or not length.isdecimal():
                return JSONResponse({"error": "invalid_content_length"}, 400)
            if int(length) > self.max_body:
                return JSONResponse({"error": "upload_too_large"}, 413)
        local = f"http://127.0.0.1:{port}"
        headers = upstream_headers(request.headers.raw, local)
        cookies = [value for key, value in headers if key == b"cookie"]
        has_body = (length not in (None, "0") or "transfer-encoding" in request.headers
                    or request.method not in {"GET", "HEAD"})
        raw_target = self.raw_target(request.scope)
        gzip_ok = request.method in {"GET", "HEAD"} and accepts_gzip(request.headers)
        asset_key = None
        modified_since_only = "if-modified-since" in request.headers and "if-none-match" not in request.headers
        bypass_cache = bool(cache_directives(request.headers) & {"no-cache", "no-store"})
        if (not has_body and not cookies and not bypass_cache and len(raw_target) <= 512
                and b".." not in raw_target and ASSET_PATH.fullmatch(raw_target)
                and not ASSET_BYPASS_HEADERS.intersection(request.headers) and not modified_since_only):
            path = raw_target.decode("ascii")
            asset_key = hashlib.sha256(path.encode()).hexdigest()
            cached = await run_in_threadpool(self.assets.open, asset_key, path, gzip_ok)
            current_port = self.target()
            if current_port is None:
                if cached is not None:
                    cached[1].close()
                return self.gate(request)
            if cached is not None:
                try:
                    return asset_response(request, *cached)
                except (AttributeError, KeyError, TypeError, ValueError):
                    cached[1].close()
            if current_port != port:
                port = current_port
                local = f"http://127.0.0.1:{port}"
                headers = upstream_headers(request.headers.raw, local)
        overflow = False

        async def upload():
            nonlocal overflow
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > self.max_body:
                    overflow = True
                    raise BodyTooLarge
                if chunk:
                    yield chunk

        if counts_activity(request.method, request.url.path):
            self.activity()
        try:
            target = httpx.URL(local).copy_with(raw_path=raw_target)
            outgoing = self.client.build_request(request.method, target, headers=headers,
                                                 content=upload() if has_body else None)
            # Shared httpx client state must never insert an upstream response cookie.
            outgoing.headers.pop("cookie", None)
            if cookies:
                outgoing.headers["cookie"] = b"; ".join(cookies).decode("latin-1")
            if asset_key is not None and request.method == "GET":
                outgoing.headers["Accept-Encoding"] = "identity"
            response = await self.client.send(outgoing, stream=True)
            self.client.cookies.clear()
        except (BodyTooLarge, httpx.HTTPError, httpx.InvalidURL, ValueError):
            if overflow:
                return JSONResponse({"error": "upload_too_large"}, 413)
            return JSONResponse({"error": "upstream_unavailable"}, 502)

        body = response.aiter_raw()
        headers = MutableHeaders(raw=output_headers(response.headers.raw, port))
        length = upstream_length(response.headers)
        if (asset_key is not None and request.method == "GET" and not self.asset_fills.locked()
                and cacheable_asset(response, headers, length)):
            try:
                async with self.asset_fills:
                    data, body = await buffer_asset(body)
                    if data is not None:
                        stored = await asyncio.to_thread(self.assets.store, asset_key, path, data, headers)
                        if stored is not None:
                            if self.target() is None:
                                return self.gate(request)
                            metadata, compressed = stored
                            use_gzip = gzip_ok and bool(compressed)
                            return asset_response(request, metadata, compressed if use_gzip else data, use_gzip)
            except httpx.HTTPError:
                with CancelScope(shield=True):
                    await response.aclose()
                return JSONResponse({"error": "upstream_unavailable"}, 502)
            except BaseException:
                with CancelScope(shield=True):
                    await response.aclose()
                raise

        if (request.method == "GET" and response.status_code == 200
                and "content-encoding" not in response.headers and "content-range" not in response.headers
                and compressible(media_type(headers)) and (length is None or length >= 1024)
                and "no-transform" not in cache_directives(headers)):
            vary_accept_encoding(headers)
            if gzip_ok:
                gzip_headers(headers)
                body = gzip_stream(body)
        return ProxyStream(body, headers, response.aclose, status_code=response.status_code)

    async def websocket(self, websocket):
        port = self.target()
        if not port:
            await websocket.accept()
            await websocket.close(code=1013)
            return
        accepted = False
        close_code = 1000
        try:
            request_target = self.raw_target(websocket.scope).decode("ascii")
            local = f"http://127.0.0.1:{port}"
            headers = [(key.decode("ascii"), value.decode("latin-1")) for key, value in
                       upstream_headers(websocket.headers.raw, local, websocket=True)]
            async with connect(
                f"ws://127.0.0.1:{port}{request_target}", origin=local,
                proxy=None, max_size=32 * 1024 * 1024, additional_headers=headers,
                subprotocols=websocket.scope.get("subprotocols") or None,
            ) as upstream:
                await websocket.accept(subprotocol=upstream.subprotocol)
                accepted = True

                async def receive_client():
                    while True:
                        message = await websocket.receive()
                        if message["type"] == "websocket.disconnect":
                            return
                        data = message.get("text")
                        if data is None:
                            data = message.get("bytes")
                        if data is not None:
                            if websocket_activity(data):
                                self.activity()
                            await upstream.send(data)

                async def receive_upstream():
                    async for data in upstream:
                        if isinstance(data, str):
                            await websocket.send_text(data)
                        else:
                            await websocket.send_bytes(data)

                tasks = (asyncio.create_task(receive_client()), asyncio.create_task(receive_upstream()))
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, TimeoutError, ValueError, WebSocketException):
            close_code = 1013
        except WebSocketDisconnect:
            return
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            if not accepted:
                await websocket.accept()
            await websocket.close(code=close_code)
