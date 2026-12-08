#!/opt/my-colab/.venv/bin/python
"""Phase 0 Spike #4: ComfyUI fast cold-start + native SSH tunnel + /ws + watchdog check.

Installs ComfyUI reusing Colab's preinstalled PyTorch/CUDA, starts it bound to
127.0.0.1:8188 inside the Colab VM, tunnels it via Google's official
`colab ssh --proxy-mode` (zero ngrok / Cloudflare Tunnel), verifies HTTP
(`/system_stats`, `/queue`) and WebSocket (`/ws`), and optionally benchmarks a
model download before guaranteed `colab stop` cleanup.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.request
import uuid

import websocket

from _common import (
    COLAB_BIN,
    DEFAULT_SSH_KEY,
    DEFAULT_STATE_PATH,
    SUPPORTED_GPUS,
    colab_env,
    ensure_auth_ready,
    ensure_ssh_key,
    load_dotenv,
    managed_session,
    print_usage,
    run_colab,
)

INSTALL_COMFYUI_PY = r"""
import os, re, shutil, subprocess, sys, time
from pathlib import Path

t_total = time.monotonic()
comfy_dir = Path("/content/ComfyUI")
if not comfy_dir.exists():
    t0 = time.monotonic()
    print("[remote] Cloning ComfyUI (shallow)...", flush=True)
    subprocess.run(
        ["git", "clone", "--depth", "1", "https://github.com/comfyanonymous/ComfyUI.git", str(comfy_dir)],
        check=True,
    )
    print(f"[remote] clone elapsed={time.monotonic()-t0:.1f}s", flush=True)
else:
    print("[remote] /content/ComfyUI already exists.", flush=True)

# Keep Colab's preinstalled torch/torchvision/torchaudio/torchaudio-cuda to avoid multi-GB reinstalls.
req_in = comfy_dir / "requirements.txt"
req_filtered = Path("/tmp/comfy_requirements_filtered.txt")
skip_re = re.compile(r"^\s*(torch|torchvision|torchaudio)\b", re.IGNORECASE)
kept = [
    line for line in req_in.read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.strip().startswith("#") and not skip_re.match(line)
]
req_filtered.write_text("\n".join(kept) + "\n", encoding="utf-8")

t0 = time.monotonic()
uv = shutil.which("uv")
if uv:
    print(f"[remote] Installing {len(kept)} ComfyUI deps via uv...", flush=True)
    cmd = [uv, "pip", "install", "--system", "--quiet", "-r", str(req_filtered)]
else:
    print(f"[remote] Installing {len(kept)} ComfyUI deps via pip...", flush=True)
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "-r", str(req_filtered)]
subprocess.run(cmd, check=True)
print(f"[remote] deps install elapsed={time.monotonic()-t0:.1f}s", flush=True)

disk = shutil.disk_usage("/content")
print(
    f"[remote] ComfyUI setup done in {time.monotonic()-t_total:.1f}s | "
    f"/content free={disk.free / (1024**3):.1f} GB / {disk.total / (1024**3):.1f} GB",
    flush=True,
)
"""

START_COMFYUI_PY = r"""
import os, subprocess, sys, time, urllib.request
from pathlib import Path

try:
    with urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2.0) as resp:
        if resp.status == 200:
            print("[remote] ComfyUI already listening on :8188.", flush=True)
            raise SystemExit(0)
except SystemExit:
    raise
except Exception:
    pass

log_path = Path("/tmp/comfyui.log")
extra_args = ["--cpu"] if os.environ.get("COMFY_CPU", "0") == "1" else []
cmd = [
    sys.executable,
    "/content/ComfyUI/main.py",
    "--listen", "127.0.0.1",
    "--port", "8188",
    "--disable-auto-launch",
    *extra_args,
]
fh = log_path.open("w", encoding="utf-8")
proc = subprocess.Popen(
    cmd,
    cwd="/content/ComfyUI",
    stdin=subprocess.DEVNULL,
    stdout=fh,
    stderr=subprocess.STDOUT,
    start_new_session=True,
)
print(f"[remote] ComfyUI launched pid={proc.pid}, waiting for :8188...", flush=True)

t0 = time.monotonic()
deadline = t0 + 180.0
log_pos = 0
last_beat = t0
while time.monotonic() < deadline:
    if log_path.exists():
        data = log_path.read_text(encoding="utf-8", errors="replace")
        if len(data) > log_pos:
            print(data[log_pos:], end="", flush=True)
            log_pos = len(data)
            last_beat = time.monotonic()
    if proc.poll() is not None:
        print(f"[remote] ComfyUI exited prematurely rc={proc.returncode}", flush=True)
        raise SystemExit(1)
    try:
        with urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2.0) as resp:
            if resp.status == 200:
                print(f"[remote] ComfyUI ready in {time.monotonic()-t0:.1f}s!", flush=True)
                break
    except Exception:
        if time.monotonic() - last_beat >= 10.0:
            print(f"[remote] still waiting for ComfyUI :8188 ({time.monotonic()-t0:.0f}s)...", flush=True)
            last_beat = time.monotonic()
        time.sleep(1.0)
else:
    print("[remote] Timed out waiting for ComfyUI :8188", flush=True)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:], flush=True)
    raise SystemExit(1)
"""

DOWNLOAD_BENCH_PY = r"""
import os, shutil, subprocess, time
from pathlib import Path

url = os.environ["BENCH_URL"].strip()
dest = Path(os.environ.get("BENCH_DEST", "/tmp/model_bench.bin"))
hf_token = os.environ.get("HF_TOKEN", "").strip()
civitai_token = os.environ.get("CIVITAI_TOKEN", "").strip()

headers = []
if hf_token and "huggingface.co" in url:
    headers.extend(["-H", f"Authorization: Bearer {hf_token}"])
elif civitai_token and "civitai.com" in url:
    headers.extend(["-H", f"Authorization: Bearer {civitai_token}"])

dest.parent.mkdir(parents=True, exist_ok=True)
t0 = time.monotonic()
res = subprocess.run(
    [
        "curl", "-fsSL", *headers,
        "-o", str(dest),
        "-w", "%{size_download} %{speed_download} %{http_code}",
        url,
    ],
    capture_output=True,
    text=True,
)
elapsed = time.monotonic() - t0
if res.returncode != 0:
    print(f"[remote] download FAILED rc={res.returncode}: {res.stderr.strip()}", flush=True)
    raise SystemExit(res.returncode)
size_b, speed_bps, code = res.stdout.strip().split()[:3]
print(
    f"[remote] downloaded {float(size_b)/(1024**2):.1f} MB in {elapsed:.1f}s "
    f"({float(speed_bps)/(1024**2):.1f} MB/s, HTTP {code}) -> {dest}",
    flush=True,
)
"""


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _open_ssh_tunnel(
    session_name: str,
    local_port: int,
    remote_port: int,
    *,
    public_api: bool | None,
) -> subprocess.Popen[str]:
    key_path = ensure_ssh_key(DEFAULT_SSH_KEY)
    proxy_argv = [
        str(COLAB_BIN),
        "--auth",
        "adc",
        "--config",
        str(DEFAULT_STATE_PATH),
    ]
    if public_api is True:
        proxy_argv.append("--public-api")
    elif public_api is False:
        proxy_argv.append("--no-public-api")
    proxy_argv.extend(["ssh", "--proxy-mode", "-i", str(key_path), "-s", session_name])

    return subprocess.Popen(
        [
            "ssh",
            "-N",
            "-T",
            "-o",
            f"ProxyCommand={shlex.join(proxy_argv)}",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "LogLevel=ERROR",
            "-i",
            str(key_path),
            "-L",
            f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            "root@colab-runtime",
        ],
        env=colab_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _verify_local_comfyui(local_port: int, ssh_proc: subprocess.Popen[str]) -> bool:
    deadline = time.monotonic() + 45.0
    stats = None
    last_err = None
    while time.monotonic() < deadline:
        if ssh_proc.poll() is not None:
            err = (ssh_proc.stderr.read() if ssh_proc.stderr else "").strip()
            print(f"[fail] ssh tunnel exited ({ssh_proc.returncode}): {err}", file=sys.stderr)
            return False
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{local_port}/system_stats", timeout=3.0
            ) as resp:
                stats = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as exc:
            last_err = exc
            time.sleep(0.5)

    if stats is None:
        ssh_proc.terminate()
        try:
            _, err = ssh_proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            ssh_proc.kill()
            _, err = ssh_proc.communicate()
        print(
            f"[fail] HTTP /system_stats timed out: {last_err}\n"
            f"[ssh stderr]: {(err or '').strip()}",
            file=sys.stderr,
        )
        return False

    print("[ok] HTTP /system_stats:", json.dumps(stats, ensure_ascii=False))

    with urllib.request.urlopen(
        f"http://127.0.0.1:{local_port}/queue", timeout=3.0
    ) as resp:
        queue = json.loads(resp.read().decode("utf-8"))
    print("[ok] HTTP /queue:", json.dumps(queue, ensure_ascii=False))

    ws = websocket.create_connection(
        f"ws://127.0.0.1:{local_port}/ws?clientId=my-colab-spike",
        timeout=5.0,
    )
    try:
        first_msg = ws.recv()
        print("[ok] WebSocket /ws first frame:", str(first_msg)[:240])
    finally:
        ws.close()
    return True


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpu", default="T4", choices=SUPPORTED_GPUS)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--high-mem", action="store_true")
    parser.add_argument("--session", default=f"spike-comfy-{uuid.uuid4().hex[:6]}")
    parser.add_argument("--reuse", action="store_true")
    parser.add_argument(
        "--local-port",
        type=int,
        default=0,
        help="Local 127.0.0.1 port to forward ComfyUI 8188 to (default: auto free port).",
    )
    parser.add_argument(
        "--download-url",
        default="",
        help="Optional model checkpoint URL to benchmark download speed into Colab.",
    )
    parser.add_argument(
        "--download-dest",
        default="/content/ComfyUI/models/checkpoints/bench_model.safetensors",
        help="Destination path inside Colab for --download-url.",
    )
    parser.add_argument(
        "--hold-seconds",
        type=int,
        default=0,
        help="Keep SSH tunnel & ComfyUI alive N seconds so you can open http://127.0.0.1:<port>.",
    )
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--public-api", action="store_true", default=None)
    args = parser.parse_args()
    ensure_auth_ready()

    gpu = None if args.cpu else args.gpu
    local_port = args.local_port or _free_local_port()
    print_usage("before", public_api=args.public_api)

    ok = False
    with managed_session(
        args.session,
        gpu=gpu,
        high_mem=args.high_mem,
        reuse_existing=args.reuse,
        keep=args.keep,
        public_api=args.public_api,
    ):
        print("\n=== [1/3] Installing ComfyUI (keeping Colab PyTorch) ===", flush=True)
        run_colab(
            ["exec", "-s", args.session, "--timeout", "180"],
            input_text=INSTALL_COMFYUI_PY,
            check=True,
            timeout=180,
            retries=3,
            public_api=args.public_api,
        )

        if args.download_url:
            print("\n=== [Optional] Benchmarking model download ===", flush=True)
            env_flags = [
                "--env", f"BENCH_URL={args.download_url}",
                "--env", f"BENCH_DEST={args.download_dest}",
            ]
            for key in ("HF_TOKEN", "CIVITAI_TOKEN"):
                val = os.environ.get(key, "").strip()
                if val:
                    env_flags.extend(["--env", f"{key}={val}"])
            run_colab(
                ["exec", "-s", args.session, "--timeout", "600", *env_flags],
                input_text=DOWNLOAD_BENCH_PY,
                check=True,
                timeout=600,
                retries=2,
                public_api=args.public_api,
            )

        print("\n=== [2/3] Launching ComfyUI on Colab 127.0.0.1:8188 ===", flush=True)
        run_colab(
            ["exec", "-s", args.session, "--timeout", "180", "--env", f"COMFY_CPU={'1' if args.cpu else '0'}"],
            input_text=START_COMFYUI_PY,
            check=True,
            timeout=200,
            retries=3,
            public_api=args.public_api,
        )

        print(f"\n=== [3/3] Tunneling to http://127.0.0.1:{local_port} via colab ssh ===", flush=True)
        ssh_proc = _open_ssh_tunnel(args.session, local_port, 8188, public_api=args.public_api)
        try:
            ok = _verify_local_comfyui(local_port, ssh_proc)
            print_usage("during active ComfyUI runtime", public_api=args.public_api)
            if ok and args.hold_seconds > 0:
                print(
                    f"\n[hold] ComfyUI accessible at http://127.0.0.1:{local_port} "
                    f"for {args.hold_seconds}s (Ctrl+C to tear down immediately)...",
                    flush=True,
                )
                time.sleep(args.hold_seconds)
        finally:
            ssh_proc.terminate()
            try:
                ssh_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                ssh_proc.kill()

    if not args.keep:
        print_usage("after teardown", public_api=args.public_api)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
