#!/usr/bin/env python3
"""Install a ComfyUI manifest and start its loopback service using only stdlib."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path("/content/ComfyUI")
STATUS = Path("/tmp/my_colab_bootstrap_status.json")
PHASE = Path("/tmp/my_colab_phase")
COMFY_LOG = Path("/tmp/comfyui.log")
KEEPALIVE = Path("/tmp/my_colab_keepalive")
SECRET_QUERY_KEYS = frozenset({
    "token", "access_token", "refresh_token", "api_key", "apikey", "key", "secret",
    "password", "auth", "authorization", "sig", "signature", "jwt", "code",
    "x-amz-signature", "x-amz-credential", "x-amz-security-token", "x-goog-signature",
    "x-goog-credential", "colab-runtime-proxy-token",
})
HF_QUERY_TOKEN = re.compile(r"hf_[A-Za-z0-9_-]{8,}", re.I | re.ASCII)
DOMAINS = frozenset({
    "huggingface.co", "hf.co", "civitai.com", "github.com",
    "raw.githubusercontent.com", "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
# Download-only CDN destinations used by allowlisted stores.
REDIRECT_DOMAINS = DOMAINS | {"cdn.hf.co", "xethub.hf.co"}
CIVITAI_R2 = re.compile(r"civitai-delivery-worker-prod\.[a-f0-9]+\.r2\.cloudflarestorage\.com")
NONPUBLIC_V4 = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("169.254.0.0/16"))
IETF_PROTOCOL_V4 = ipaddress.ip_network("192.0.0.0/24")
PUBLIC_IETF_V4 = {ipaddress.ip_address("192.0.0.9"), ipaddress.ip_address("192.0.0.10")}
LOCAL_TRANSLATION_V6 = ipaddress.ip_network("64:ff9b:1::/48")
SUBDIRS = frozenset({
    "checkpoints", "loras", "vae", "vae_approx", "clip", "clip_vision", "text_encoders",
    "unet", "diffusion_models", "controlnet", "embeddings", "upscale_models",
    "style_models", "gligen", "hypernetworks", "ipadapter", "configs", "model_patches",
    "audio_encoders", "latent_upscale_models",
})
COMFY_ARGS = frozenset({
    "--cpu", "--lowvram", "--novram", "--normalvram", "--highvram", "--gpu-only",
    "--force-fp16", "--force-fp32", "--fp16-vae", "--fp32-vae", "--cpu-vae",
    "--disable-xformers", "--use-pytorch-cross-attention", "--preview-method=none",
    "--disable-metadata", "--dont-upcast-attention", "--fp8_e4m3fn-unet",
})
TOKENS = frozenset({"HF_TOKEN", "CIVITAI_TOKEN"})
GITHUB_REPO = re.compile(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*(?:\.git)?\Z")
GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]{0,127}\Z")
PART = re.compile(r"[\w][\w .()+-]{0,199}\Z")
UNSAFE_REQ = re.compile(r"^\s*(?:torch|torchvision|torchaudio)(?![\w.-])", re.I)
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def atomic_write(path: Path, data: str) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def download_host(url: str, *, previous_host: str | None = None) -> str:
    if any(char.isspace() or ord(char) < 33 or 127 <= ord(char) <= 159 for char in url) or "\\" in url:
        raise ValueError("invalid URL")
    split = urlsplit(url)
    host = split.hostname
    domains = REDIRECT_DOMAINS if previous_host else DOMAINS
    allowed = host and (any(domain_matches(host, domain) for domain in domains)
                        or previous_host and domain_matches(previous_host, "civitai.com")
                        and CIVITAI_R2.fullmatch(host))
    if (
        split.scheme != "https" or not host or split.username is not None
        or split.password is not None or split.port not in (None, 443) or "#" in url
        or not allowed
    ):
        raise ValueError("HTTPS download host is not allowlisted")
    return host


def reject_secret_query(url: str) -> None:
    raw_query = urlsplit(url).query
    for segment in re.split(r"[&;]", raw_query):
        if not segment:
            continue
        for key, value in parse_qsl(segment, keep_blank_values=True):
            cleaned_key = "".join(ch for ch in key if ord(ch) >= 33 and not (127 <= ord(ch) <= 159)).lower()
            if cleaned_key in SECRET_QUERY_KEYS or HF_QUERY_TOKEN.search(key) or HF_QUERY_TOKEN.search(value):
                raise ValueError("url_secret_query_forbidden")


def sanitize_display_url(url: str) -> str:
    split = urlsplit(url)
    return f"https://{split.hostname}{split.path}"


def public_address(value: str) -> str:
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return public_address(str(address.ipv4_mapped))
        if address.sixtofour is not None:
            public_address(str(address.sixtofour))
        if address.teredo is not None:
            for embedded in address.teredo:
                public_address(str(embedded))
    if (not address.is_global or address.is_private or address.is_loopback or address.is_link_local
            or address.is_unspecified or address.is_multicast or address.is_reserved
            or any(address in network for network in NONPUBLIC_V4)
            or address in IETF_PROTOCOL_V4 and address not in PUBLIC_IETF_V4
            or address in LOCAL_TRANSLATION_V6):
        raise ValueError("non-public download address")
    return str(address)


def resolve_public(host: str) -> list[str]:
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(public_address(answer[4][0]) for answer in answers))
    if not addresses:
        raise ValueError("download host has no address")
    return addresses


def model_path(value: str) -> tuple[str, ...]:
    parts = tuple(value.split("/"))
    if (
        len(parts) < 2 or parts[0] not in SUBDIRS or len(value) > 512
        or any(not PART.fullmatch(part) or part.endswith((".", " ")) for part in parts)
    ):
        raise ValueError("invalid model path")
    return parts


def validate_model_path_bytes(value: str) -> str:
    parts = model_path(value)
    if any(len(part.encode("utf-8")) > 255 for part in parts) or len(f".{parts[-1]}.part".encode("utf-8")) > 255:
        raise ValueError("invalid model path")
    return value


def validate_tokens(tokens) -> None:
    if not isinstance(tokens, dict) or set(tokens) - TOKENS or any(
        not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,2048}", value)
        or '"' in value or "\\" in value for value in tokens.values()
    ):
        raise ValueError("invalid_tokens")


def validate_download_payload(payload) -> None:
    checksum = payload.get("sha256")
    size = payload.get("size_bytes")
    if (
        set(payload) - {"id", "url", "path", "sha256", "size_bytes", "overwrite", "tokens"}
        or not isinstance(payload.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", payload["id"])
        or type(payload.get("overwrite", False)) is not bool
        or checksum is not None and (not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum))
        or size is not None and (type(size) is not int or not 0 < size <= 2**50)
    ):
        raise ValueError("invalid_request")
    url = payload.get("url")
    try:
        if not isinstance(url, str) or not 1 <= len(url) <= 4096:
            raise ValueError
        url.encode("utf-8")
        host = download_host(url)
    except ValueError:
        raise ValueError("invalid_download_url") from None
    reject_secret_query(url)
    try:
        if not isinstance(payload.get("path"), str):
            raise ValueError
        validate_model_path_bytes(payload["path"])
    except ValueError:
        raise ValueError("invalid_model_path") from None
    tokens = payload.get("tokens", {})
    validate_tokens(tokens)
    if set(tokens) - {token_name(host)}:
        raise ValueError("invalid_tokens")


def github_repo(url: str) -> str:
    if not GITHUB_REPO.fullmatch(url) or url.rsplit("/", 1)[1].rstrip(".") != url.rsplit("/", 1)[1]:
        raise ValueError("invalid GitHub repository")
    return url


def git_ref(ref: str) -> str:
    if not GIT_REF.fullmatch(ref) or ".." in ref or "//" in ref or ref.endswith((".", "/")):
        raise ValueError("invalid Git ref")
    return ref


def token_name(host: str) -> str | None:
    if domain_matches(host, "huggingface.co") or host == "hf.co":
        return "HF_TOKEN"
    if domain_matches(host, "civitai.com"):
        return "CIVITAI_TOKEN"
    return None


def token_header(host: str, tokens: dict[str, str]) -> str | None:
    name = token_name(host)
    return tokens.get(name) if name else None


def clean_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in TOKENS}


def install_requirements(path: Path) -> None:
    if not path.is_file():
        return
    kept = [line for line in path.read_text().splitlines() if not UNSAFE_REQ.match(line)]
    # Keep the filtered file beside the source so relative requirement paths work.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, suffix=".txt") as req:
        req.write("\n".join(kept) + "\n")
        req.flush()
        uv = shutil.which("uv")
        pip = [sys.executable, "-m", "pip", "install", "-r", req.name]
        if not uv or subprocess.run(
            [uv, "pip", "install", "--system", "--python", sys.executable, "-r", req.name],
            cwd=path.parent, env=clean_env()
        ).returncode:
            subprocess.run(pip, cwd=path.parent, env=clean_env(), check=True)


def safe_destination(value: str) -> Path:
    parts = model_path(value)
    current = ROOT
    if current.is_symlink():
        raise ValueError("ComfyUI root is a symlink")
    for component in ("models", *parts[:-1]):
        current /= component
        current.mkdir(exist_ok=True)
        if current.is_symlink() or not current.is_dir():
            raise ValueError("invalid model directory")
    dest = current / parts[-1]
    for path in (dest, dest.with_name(dest.name + ".part")):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError("invalid model destination")
    return dest


def download_destination(value: str, *, create: bool = False, check_dest: bool = True) -> tuple[Path, Path]:
    parts = model_path(validate_model_path_bytes(value))
    current = ROOT
    if not stat.S_ISDIR(current.lstat().st_mode):
        raise ValueError("invalid model root")
    for component in ("models", *parts[:-1]):
        current /= component
        if create:
            current.mkdir(exist_ok=True)
        try:
            if not stat.S_ISDIR(current.lstat().st_mode):
                raise ValueError("invalid model directory")
        except FileNotFoundError:
            if create:
                raise
    dest = current / parts[-1]
    part = dest.with_name(f".{dest.name}.part")
    for path in ((dest, part) if check_dest else (part,)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid model destination")
    return dest, part


def file_hash(path: Path, progress=None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            if progress:
                progress()
    return digest.hexdigest()


def transfer_size(headers, initial):
    lines = headers.splitlines()
    status_line = lines[0].split() if lines else []
    if len(status_line) < 2 or not headers.startswith(b"HTTP/") or not status_line[1].isdigit():
        return None, None, None
    status = status_line[1].decode()
    length = total = media_type = None
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        if key.lower() == b"content-range" and status in ("206", "416"):
            size = value.rpartition(b"/")[2].strip()
            if size.isdigit():
                total = int(size)
        if key.lower() == b"content-length" and status in ("200", "206"):
            size = value.strip()
            if size.isdigit():
                length = int(size) + (initial if status == "206" else 0)
        if key.lower() == b"content-type":
            media_type = value.split(b";", 1)[0].strip().lower().decode("ascii", errors="replace")
    return status, total if total is not None else length, media_type


DOWNLOAD_ERRORS = {
    "runtime_not_ready": "ComfyUI is not ready",
    "file_exists": "destination file already exists",
    "insufficient_disk_space": "insufficient free disk space",
    "http_auth_failed": "download host denied access",
    "http_not_found": "download file not found",
    "http_rate_limited": "download host rate limit exceeded",
    "download_timeout": "download timed out",
    "too_many_redirects": "too many model redirects",
    "redirect_host_blocked": "redirect host is not allowlisted",
    "non_public_address": "non-public download address",
    "dns_resolution_failed": "download host DNS resolution failed",
    "unexpected_html_response": "download returned HTML",
    "empty_file": "downloaded file is empty",
    "size_mismatch": "downloaded size does not match",
    "sha256_mismatch": "downloaded SHA-256 does not match",
    "invalid_destination": "invalid model destination",
    "transfer_failed": "model transfer failed",
    "worker_stopped": "download worker stopped",
}


class DownloadError(RuntimeError, ValueError):
    def __init__(self, code, message=None):
        super().__init__(message or DOWNLOAD_ERRORS[code])
        self.code = code


def run_download(url, part, tokens, update, expected, *, resume: bool = True, max_time: int = 1800,
                 speed_limit: int = 10240, min_free_bytes: int = 128 * 1024 * 1024,
                 reject_html: bool = False):
    previous_host = None
    deadline = time.monotonic() + max_time
    for _ in range(9):
        if time.monotonic() >= deadline:
            raise DownloadError("download_timeout")
        try:
            host = download_host(url, previous_host=previous_host)
        except ValueError:
            if previous_host is None:
                raise
            raise DownloadError("redirect_host_blocked") from None
        try:
            addresses = resolve_public(host)
        except OSError:
            raise DownloadError("dns_resolution_failed") from None
        except ValueError as exc:
            if str(exc) == "non-public download address":
                raise DownloadError("non_public_address") from None
            raise DownloadError("dns_resolution_failed") from None
        resolved = ",".join(f"[{value}]" if ":" in value else value for value in addresses)
        token = token_header(host, tokens)
        config = f"url = {json.dumps(url, ensure_ascii=False)}\n"
        if token:
            config += f"header = {json.dumps('Authorization: Bearer ' + token)}\n"
        initial = part.stat().st_size
        max_size = shutil.disk_usage(part.parent).free - min_free_bytes
        if max_size <= 0:
            raise DownloadError("insufficient_disk_space")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DownloadError("download_timeout")
        proc = subprocess.Popen([
            "curl", "-q", "--config", "-", "--silent", "--fail", "--proto", "=https", "--globoff", "--no-buffer",
            "--noproxy", "*", "--connect-timeout", "15", "--speed-limit", str(speed_limit),
            "--speed-time", "90", "--max-time", str(max(1, int(remaining))), "--max-filesize", str(max_size),
            "--resolve", f"{host}:443:{resolved}", *(["--continue-at", "-"] if resume else []), "--output", str(part),
            "--dump-header", "-", "--write-out", "\n%{response_code}\n%{redirect_url}\n",
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
        try:
            with proc.stdin as pipe:
                pipe.write(config.encode())
            start = time.monotonic()
            result = bytearray()
            header_end = 0
            total = expected
            status = None
            while True:
                if time.monotonic() >= deadline:
                    raise DownloadError("download_timeout")
                readable, _, _ = select.select([proc.stdout], [], [], 0.5)
                if readable:
                    chunk = os.read(proc.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    result.extend(chunk)
                    if len(result) > 65536:
                        raise DownloadError("transfer_failed", "download response headers exceeded limit")
                    while status is None:
                        end = result.find(b"\r\n\r\n", header_end)
                        if end == -1:
                            break
                        status, inferred, media_type = transfer_size(result[header_end:end], initial)
                        header_end = end + 4
                        if status and status.startswith("1"):
                            status = None
                            continue
                        total = expected or inferred
                        if reject_html and status in ("200", "206") and media_type in ("text/html", "application/xhtml+xml"):
                            raise DownloadError("unexpected_html_response")
                        break
                if status in ("200", "206"):
                    size = part.stat().st_size
                    update(size, max(size - initial, 0) / max(time.monotonic() - start, 1), total)
                if shutil.disk_usage(part.parent).free < min_free_bytes:
                    raise DownloadError("insufficient_disk_space")
            try:
                proc.wait(timeout=max(0, min(5, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                code = "download_timeout" if time.monotonic() >= deadline else "transfer_failed"
                raise DownloadError(code) from None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        lines = result.decode(errors="replace").split("\n")
        status, redirect = lines[-3:-1] if len(lines) >= 3 else ("000", "")
        if proc.returncode == 63:
            raise DownloadError("insufficient_disk_space")
        if proc.returncode == 28 or time.monotonic() >= deadline:
            raise DownloadError("download_timeout")
        if status in ("401", "403", "404", "429"):
            raise DownloadError({"401": "http_auth_failed", "403": "http_auth_failed",
                                 "404": "http_not_found", "429": "http_rate_limited"}[status])
        if proc.returncode == 0 and status.startswith("3") and redirect:
            if part.stat().st_size != initial:
                with part.open("r+b") as stream:
                    stream.truncate(initial)
            url, previous_host = redirect, host
            continue
        if resume and status == "416" and initial and (expected or total) == initial:
            return
        if proc.returncode or status not in ("200", "206"):
            raise DownloadError("transfer_failed")
        return
    raise DownloadError("too_many_redirects")


class DownloadCancelled(Exception):
    pass


def download_event(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def publish_model(part, dest, overwrite):
    if overwrite:
        os.replace(part, dest)
        return
    try:
        os.link(part, dest, follow_symlinks=False)
    except FileExistsError:
        raise DownloadError("file_exists") from None
    part.unlink()


def download_one(*, restore_signal=True) -> int:
    tokens = {}
    path = None
    owns_part = cancelled = committing = False
    last_emit = float("-inf")
    last_touch_at = time.monotonic()
    last_touch_bytes = 0
    min_free = 512 * 1024 * 1024

    def cancel(_signum, _frame):
        nonlocal cancelled
        if not cancelled and not committing:
            cancelled = True
            raise DownloadCancelled

    def touch(now):
        nonlocal last_touch_at
        last_touch_at = now
        with contextlib.suppress(OSError):
            KEEPALIVE.touch()

    verify_started = None

    def verify_progress():
        now = time.monotonic()
        if verify_started is not None and now - verify_started <= 300 and now - last_touch_at >= 30:
            touch(now)

    def update(size, speed, total):
        nonlocal last_emit, last_touch_bytes
        now = time.monotonic()
        if now - last_emit >= 0.5:
            last_emit = now
            download_event("progress", bytes_downloaded=size, total_bytes=total, speed_bps=round(speed),
                           percent=round(min(100, size * 100 / total), 1) if total else None)
        if size - last_touch_bytes >= 64 * 1024 and now - last_touch_at >= 30:
            last_touch_bytes = size
            touch(now)

    previous = signal.signal(signal.SIGTERM, cancel)
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise DownloadError("transfer_failed")
        tokens = payload.get("tokens", {})
        if not ROOT.is_dir() or ROOT.is_symlink():
            raise DownloadError("runtime_not_ready")
        try:
            validate_download_payload(payload)
        except ValueError as exc:
            code = "invalid_destination" if str(exc) == "invalid_model_path" else "transfer_failed"
            raise DownloadError(code) from None
        path = payload["path"]
        overwrite = payload.get("overwrite", False)
        expected = payload.get("size_bytes")
        try:
            dest, part = download_destination(path, create=True)
        except ValueError:
            raise DownloadError("invalid_destination") from None
        if not overwrite and dest.exists():
            raise DownloadError("file_exists")
        if expected and shutil.disk_usage(dest.parent).free < expected + min_free:
            raise DownloadError("insufficient_disk_space")
        part.unlink(missing_ok=True)
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        os.close(fd)
        owns_part = True
        try:
            run_download(payload["url"], part, tokens, update, expected, resume=False,
                         max_time=1800, speed_limit=10240, min_free_bytes=min_free, reject_html=True)
        finally:
            tokens.clear()
        dest, part = download_destination(path)
        size = part.stat().st_size
        if not size:
            raise DownloadError("empty_file")
        if expected and size != expected:
            raise DownloadError("size_mismatch")
        checksum = payload.get("sha256")
        if checksum:
            verify_started = time.monotonic()
            download_event("verifying", bytes_downloaded=size, total_bytes=size, speed_bps=0, percent=100.0)
            if file_hash(part, verify_progress) != checksum.lower():
                raise DownloadError("sha256_mismatch")
        dest, part = download_destination(path)
        committing = True
        publish_model(part, dest, overwrite)
        owns_part = False
        download_event("done", bytes_downloaded=size, total_bytes=size, speed_bps=0, percent=100.0)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        committing = True
        if owns_part:
            with contextlib.suppress(OSError, ValueError):
                download_destination(path, check_dest=False)[1].unlink(missing_ok=True)
        if cancelled or isinstance(exc, KeyboardInterrupt):
            download_event("cancelled")
        else:
            code = "transfer_failed"
            if isinstance(exc, DownloadError):
                code = exc.code
            elif isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                code = "insufficient_disk_space"
            elif isinstance(exc, (ValueError, OSError)) and (
                isinstance(exc, OSError) and exc.errno in (errno.ELOOP, errno.ENOTDIR)
                or isinstance(exc, ValueError) and str(exc).startswith("invalid model")
            ):
                code = "invalid_destination"
            download_event("error", error_code=code, error=DOWNLOAD_ERRORS[code])
        return 1
    finally:
        if isinstance(tokens, dict):
            tokens.clear()
        if restore_signal:
            signal.signal(signal.SIGTERM, previous)


class Bootstrap:
    def __init__(self, job_id, manifest, tokens):
        self.manifest = manifest
        self.tokens = tokens
        self.process = None
        self.status = {
            "job_id": job_id, "state": "running", "step": "install_comfyui",
            "step_index": 0, "steps_total": 3 + len(manifest["custom_nodes"]) + len(manifest["models"]),
            "downloads": [], "exit_code": None, "error": None,
        }

    def write(self):
        atomic_write(STATUS, json.dumps(self.status))

    def step(self, step, phase=None):
        if phase:
            atomic_write(PHASE, phase)
        self.status.update(step=step, step_index=self.status["step_index"] + 1)
        self.write()
        print(step, flush=True)

    def clone(self, url: str, path: Path, ref: str | None = None) -> None:
        if path.is_symlink():
            raise ValueError("repository destination is a symlink")
        env = clean_env() | {"GIT_TERMINAL_PROMPT": "0"}
        if not path.exists():
            subprocess.run(["git", "clone", "--depth", "1", url, str(path)], check=True, env=env)
        if ref:
            subprocess.run(["git", "fetch", "--depth", "1", url, ref], cwd=path, check=True, env=env)
            subprocess.run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=path, check=True, env=env)
        install_requirements(path / "requirements.txt")

    def download(self, model):
        url = model["url"]
        download_host(url)
        dest = safe_destination(model["path"])
        part = dest.with_name(dest.name + ".part")
        expected = model.get("size_bytes")
        checksum = model.get("sha256")
        entry = {"path": model["path"], "bytes_downloaded": 0, "total_bytes": expected,
                 "speed_bps": 0, "percent": None, "state": "downloading"}
        self.status["downloads"].append(entry)

        def update(size, speed, total):
            entry.update(bytes_downloaded=size, speed_bps=round(speed), total_bytes=total,
                         percent=round(min(100, size * 100 / total), 1) if total else None)
            self.write()

        if (
            not dest.exists() or dest.stat().st_size == 0
            or (expected and dest.stat().st_size != expected)
            or (checksum and file_hash(dest) != checksum.lower())
        ):
            partial_size = part.stat().st_size if part.exists() else 0
            if shutil.disk_usage("/content").free < max(0, (expected or 0) - partial_size) + 128 * 1024 * 1024:
                raise RuntimeError("insufficient free disk space")
            part.touch(exist_ok=True)
            try:
                run_download(url, part, self.tokens, update, expected, speed_limit=1024)
                if (
                    part.stat().st_size == 0 or (expected and part.stat().st_size != expected)
                    or (checksum and file_hash(part) != checksum.lower())
                ):
                    part.unlink()
                    raise RuntimeError("model size or SHA256 mismatch")
                os.replace(part, dest)
            except Exception:
                entry["state"] = "error"
                raise
        entry["state"] = "done"
        update(dest.stat().st_size, 0, expected or dest.stat().st_size)

    def run(self):
        self.step("install_comfyui", "BOOTSTRAPPING")
        self.clone("https://github.com/comfyanonymous/ComfyUI", ROOT)
        custom_root = ROOT / "custom_nodes"
        if custom_root.is_symlink():
            raise ValueError("custom nodes directory is a symlink")
        custom_root.mkdir(exist_ok=True)
        for node in self.manifest["custom_nodes"]:
            repo = github_repo(node["repo"])
            name = repo.rsplit("/", 1)[1].removesuffix(".git")
            self.step(f"install_node:{name}")
            self.clone(repo, custom_root / name, git_ref(node["ref"]) if node.get("ref") else None)
        atomic_write(PHASE, "DOWNLOADING")
        for model in self.manifest["models"]:
            self.step(f"download:{model['path']}")
            self.download(model)
        self.tokens.clear()
        self.step("start_comfyui", "STARTING")
        args = self.manifest["extra_comfy_args"]
        if any(arg not in COMFY_ARGS for arg in args):
            raise ValueError("invalid ComfyUI argument")
        with COMFY_LOG.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, str(ROOT / "main.py"), "--listen", "127.0.0.1", "--port", "8188",
                 "--disable-auto-launch", *args],
                cwd=ROOT, env=clean_env(), stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("ComfyUI exited during startup")
            try:
                with DIRECT.open("http://127.0.0.1:8188/system_stats", timeout=2) as response:
                    if response.status == 200:
                        self.step("ready", "READY")
                        return
            except OSError:
                pass
            time.sleep(1)
        raise RuntimeError("ComfyUI startup timed out")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            except ProcessLookupError:
                pass


def main() -> int:
    with sys.stdin as pipe:
        payload = json.load(pipe)
    bootstrap = Bootstrap(payload["job_id"], payload["manifest"], payload["tokens"])

    def cancel(_signum, _frame):
        raise InterruptedError("bootstrap cancelled")

    signal.signal(signal.SIGTERM, cancel)
    try:
        bootstrap.run()
    except (Exception, KeyboardInterrupt) as exc:
        bootstrap.stop()
        # Command/library exceptions may contain URLs or request headers.
        message = str(exc) if type(exc) in (RuntimeError, DownloadError) else type(exc).__name__
        cancelled = isinstance(exc, (InterruptedError, KeyboardInterrupt))
        bootstrap.status.update(state="cancelled" if cancelled else "error", exit_code=1, error=message)
        atomic_write(PHASE, "ERROR")
        bootstrap.write()
        print(message, flush=True)
        return 1
    bootstrap.status.update(state="succeeded", exit_code=0)
    bootstrap.write()
    return 0


if __name__ == "__main__":
    raise SystemExit(download_one(restore_signal=False) if sys.argv[1:] == ["--download-one"] else main())
