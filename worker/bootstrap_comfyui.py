#!/usr/bin/env python3
"""Install a ComfyUI manifest and start its loopback service using only stdlib."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path("/content/ComfyUI")
STATUS = Path("/tmp/my_colab_bootstrap_status.json")
PHASE = Path("/tmp/my_colab_phase")
COMFY_LOG = Path("/tmp/comfyui.log")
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
    if any(ord(char) < 33 or ord(char) == 127 for char in url) or "\\" in url:
        raise ValueError("invalid URL")
    split = urlsplit(url)
    host = split.hostname
    domains = REDIRECT_DOMAINS if previous_host else DOMAINS
    allowed = host and (any(domain_matches(host, domain) for domain in domains)
                        or previous_host and domain_matches(previous_host, "civitai.com")
                        and CIVITAI_R2.fullmatch(host))
    if (
        split.scheme != "https" or not host or split.username is not None
        or split.password is not None or split.port not in (None, 443) or split.fragment
        or not allowed
    ):
        raise ValueError("HTTPS download host is not allowlisted")
    return host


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


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def transfer_size(headers, initial):
    if not headers.startswith(b"HTTP/"):
        return None, None
    lines = headers.splitlines()
    status = lines[0].split()[1].decode()
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        if key.lower() == b"content-range" and status in ("206", "416"):
            total = value.rpartition(b"/")[2].strip()
            if total.isdigit():
                return status, int(total)
        if key.lower() == b"content-length" and status in ("200", "206"):
            size = value.strip()
            if size.isdigit():
                length = int(size)
                return status, length + (initial if status == "206" else 0)
    return status, None


def run_download(url, part, tokens, update, expected):
    previous_host = None
    for _ in range(9):
        host = download_host(url, previous_host=previous_host)
        addresses = resolve_public(host)
        resolved = ",".join(f"[{value}]" if ":" in value else value for value in addresses)
        token = token_header(host, tokens)
        config = f"url = {json.dumps(url, ensure_ascii=False)}\n"
        if token:
            config += f"header = {json.dumps('Authorization: Bearer ' + token)}\n"
        initial = part.stat().st_size
        max_size = shutil.disk_usage("/content").free - 128 * 1024 * 1024
        if max_size <= 0:
            raise RuntimeError("insufficient free disk space")
        proc = subprocess.Popen([
            "curl", "-q", "--config", "-", "--silent", "--fail", "--proto", "=https",
            "--noproxy", "*", "--connect-timeout", "15", "--speed-limit", "1024",
            "--speed-time", "90", "--max-time", "1800", "--max-filesize", str(max_size),
            "--resolve", f"{host}:443:{resolved}", "--continue-at", "-", "--output", str(part),
            "--dump-header", "-", "--write-out", "\n%{response_code}\n%{redirect_url}\n",
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
        try:
            with proc.stdin as pipe:
                pipe.write(config.encode())
            start = time.monotonic()
            result = bytearray()
            headers = b""
            total = expected
            status = None
            while True:
                readable, _, _ = select.select([proc.stdout], [], [], 0.5)
                if readable:
                    chunk = os.read(proc.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    result.extend(chunk)
                    if len(result) > 65536:
                        raise RuntimeError("download response headers exceeded limit")
                    if not headers and b"\r\n\r\n" in result:
                        headers = bytes(result).split(b"\r\n\r\n", 1)[0]
                        status, inferred = transfer_size(headers, initial)
                        total = expected or inferred
                if status in ("200", "206"):
                    size = part.stat().st_size
                    update(size, max(size - initial, 0) / max(time.monotonic() - start, 1), total)
                if shutil.disk_usage("/content").free < 128 * 1024 * 1024:
                    raise RuntimeError("insufficient free disk space")
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        lines = result.decode(errors="replace").split("\n")
        status, redirect = lines[-3:-1] if len(lines) >= 3 else ("000", "")
        if status.startswith("3") and redirect:
            if part.stat().st_size != initial:
                with part.open("r+b") as stream:
                    stream.truncate(initial)
            url, previous_host = redirect, host
            continue
        if status == "416" and initial and (expected or total) == initial:
            return
        if proc.returncode or status not in ("200", "206"):
            raise RuntimeError(f"model transfer failed (HTTP {status}, curl {proc.returncode})")
        return
    raise RuntimeError("too many model redirects")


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
                run_download(url, part, self.tokens, update, expected)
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
        message = str(exc) if type(exc) is RuntimeError else type(exc).__name__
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
    raise SystemExit(main())
