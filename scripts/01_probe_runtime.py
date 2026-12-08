#!/opt/my-colab/.venv/bin/python
"""Phase 0 Spike #1: Colab GPU lifecycle, hardware info, CU rate, HF speed & SSH tunnel.

Defaults to `--gpu T4` (~1.2 CU/h) to avoid accidental high burn. Pass `--gpu A100`,
`--gpu G4`, `--gpu H100`, or `--cpu` to test other runtimes.
Always tears down the session on exit unless `--keep` is set.
"""

from __future__ import annotations

import argparse
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.request
import uuid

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

REMOTE_PROBE_PY = r"""
import json, os, platform, shutil, subprocess, time, urllib.request

def run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return {"rc": r.returncode, "out": r.stdout.strip(), "err": r.stderr.strip()}
    except Exception as e:
        return {"rc": -1, "out": "", "err": str(e)}

disk = shutil.disk_usage("/content")
info = {
    "hostname": platform.node(),
    "kernel": platform.release(),
    "python": platform.python_version(),
    "cpu_count": os.cpu_count(),
    "dev_net_tun_exists": os.path.exists("/dev/net/tun"),
    "content_free_gb": round(disk.free / (1024**3), 2),
    "content_total_gb": round(disk.total / (1024**3), 2),
    "colab_env_keys": sorted(k for k in os.environ if "COLAB" in k or "TBE" in k),
    "mem": run(["bash", "-lc", "free -h | sed -n '1,2p'"])["out"],
    "nvidia_smi": run([
        "nvidia-smi",
        "--query-gpu=name,memory.total,driver_version,utilization.gpu,power.draw,power.limit",
        "--format=csv,noheader",
    ]),
}

try:
    import torch
    info["torch"] = {
        "version": torch.__version__,
        "cuda_available": torch.cuda.is_available(),
        "cuda_version": torch.version.cuda,
        "device_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
    }
except Exception as e:
    info["torch"] = {"error": str(e)}

# Quick outbound bandwidth probe against Hugging Face (range read to /dev/null).
probe_mb = int(os.environ.get("PROBE_MB", "64"))
if probe_mb > 0:
    byte_end = probe_mb * 1024 * 1024 - 1
    url = "https://huggingface.co/gpt2/resolve/main/model.safetensors"
    t0 = time.monotonic()
    res = run([
        "curl", "-fsSL",
        "-r", f"0-{byte_end}",
        "-o", "/dev/null",
        "-w", "%{size_download} %{speed_download} %{http_code}",
        url,
    ])
    elapsed = time.monotonic() - t0
    if res["rc"] == 0:
        parts = res["out"].split()
        size_b = float(parts[0]) if len(parts) > 0 else 0
        speed_bps = float(parts[1]) if len(parts) > 1 else 0
        info["hf_download_probe"] = {
            "downloaded_mb": round(size_b / (1024**2), 2),
            "elapsed_s": round(elapsed, 2),
            "speed_mb_s": round(speed_bps / (1024**2), 2),
            "http_code": parts[2] if len(parts) > 2 else None,
        }
    else:
        info["hf_download_probe"] = res

print(json.dumps(info, indent=2))
"""


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _test_ssh_and_tunnel(session_name: str, *, public_api: bool | None) -> bool:
    key_path = ensure_ssh_key(DEFAULT_SSH_KEY)
    print("\n=== Testing native colab ssh command ===", flush=True)
    cmd_res = run_colab(
        ["ssh", "-i", str(key_path), "-s", session_name, "--", "uname -sr && whoami && pwd"],
        capture=True,
        check=False,
        timeout=30,
        public_api=public_api,
    )
    print("ssh rc:", cmd_res.returncode, "out:", repr(cmd_res.stdout.strip()))
    if cmd_res.returncode != 0:
        print("ssh err:", cmd_res.stderr.strip(), file=sys.stderr)
        return False

    print("\n=== Testing OpenSSH port-forward over colab ssh --proxy-mode ===", flush=True)
    remote_port = 18188
    local_port = _free_local_port()
    token = uuid.uuid4().hex[:12]

    # Start a short-lived local HTTP server inside the Colab VM.
    start_srv = (
        "import subprocess, sys\n"
        f"open('/tmp/probe_token.txt', 'w').write({token!r})\n"
        "p = subprocess.Popen([sys.executable, '-m', 'http.server', "
        f"'{remote_port}', '--bind', '127.0.0.1', '--directory', '/tmp'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print('http_server_pid=', p.pid)\n"
    )
    run_colab(["exec", "-s", session_name], input_text=start_srv, check=True, public_api=public_api)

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

    ssh_proc = subprocess.Popen(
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
    try:
        deadline = time.monotonic() + 20.0
        last_err = None
        while time.monotonic() < deadline:
            if ssh_proc.poll() is not None:
                err = (ssh_proc.stderr.read() if ssh_proc.stderr else "").strip()
                print(f"[fail] ssh tunnel exited early ({ssh_proc.returncode}): {err}", file=sys.stderr)
                return False
            try:
                url = f"http://127.0.0.1:{local_port}/probe_token.txt"
                with urllib.request.urlopen(url, timeout=2.0) as resp:
                    body = resp.read().decode("utf-8").strip()
                if body == token:
                    print(
                        f"[ok] SSH port-forward works! "
                        f"127.0.0.1:{local_port} -> Colab 127.0.0.1:{remote_port} verified."
                    )
                    return True
            except Exception as exc:
                last_err = exc
                time.sleep(0.5)
        print(f"[fail] SSH tunnel probe timed out: {last_err}", file=sys.stderr)
        return False
    finally:
        ssh_proc.terminate()
        try:
            ssh_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ssh_proc.kill()
        run_colab(
            ["exec", "-s", session_name],
            input_text="import os; os.system('pkill -f \"http.server 18188\"')",
            check=False,
            capture=True,
            public_api=public_api,
        )


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--gpu",
        default="T4",
        choices=SUPPORTED_GPUS,
        help="GPU accelerator to request (default: T4 to minimize CU usage).",
    )
    parser.add_argument("--cpu", action="store_true", help="Allocate a CPU runtime instead of GPU.")
    parser.add_argument("--high-mem", action="store_true", help="Request high-RAM machine shape.")
    parser.add_argument("--session", default=f"spike-rt-{uuid.uuid4().hex[:6]}")
    parser.add_argument("--probe-mb", type=int, default=64, help="HF download probe size in MB (0 to skip).")
    parser.add_argument(
        "--skip-ssh-tunnel",
        action="store_true",
        help="Skip testing colab ssh command & local port forwarding.",
    )
    parser.add_argument("--keep", action="store_true", help="Leave session running after probe.")
    parser.add_argument("--public-api", action="store_true", default=None)
    args = parser.parse_args()
    ensure_auth_ready()

    gpu = None if args.cpu else args.gpu
    print_usage("before", public_api=args.public_api)

    ok = True
    with managed_session(
        args.session,
        gpu=gpu,
        high_mem=args.high_mem,
        keep=args.keep,
        public_api=args.public_api,
    ):
        print("\n=== Remote Runtime Probe ===", flush=True)
        run_colab(
            ["exec", "-s", args.session, "--env", f"PROBE_MB={args.probe_mb}"],
            input_text=REMOTE_PROBE_PY,
            check=True,
            timeout=60,
            retries=3,
            public_api=args.public_api,
        )
        print_usage("during active runtime", public_api=args.public_api)
        if not args.skip_ssh_tunnel:
            ok = _test_ssh_and_tunnel(args.session, public_api=args.public_api)

    if not args.keep:
        print("\n=== Confirming zero leftover sessions ===", flush=True)
        run_colab(["sessions"], check=False, public_api=args.public_api)
        print_usage("after teardown", public_api=args.public_api)

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
