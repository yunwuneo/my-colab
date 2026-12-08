#!/opt/my-colab/.venv/bin/python
"""Phase 0 Spike #2: LM Studio headless daemon (llmster) + LM Link probe on Colab.

Note: LM Studio + LM Link is for LLMs/VLMs (not diffusion image generation).
Tests:
  1. Installing llmster + lms CLI and timing cold bootstrap.
  2. `lms daemon up` inside Colab container.
  3. Authentication via pre-authenticated keys (if LMS_* env vars set in .env)
     or printing the interactive pairing instructions.
  4. `lms link enable` without /dev/net/tun, plus `lms link status`.
  5. Optional small model `lms get` timing.
  6. Clean `lms link disable` before stopping to avoid ghost devices.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid

from _common import (
    SUPPORTED_GPUS,
    ensure_auth_ready,
    load_dotenv,
    managed_session,
    print_usage,
    run_colab,
)

INSTALL_AND_DAEMON_PY = r"""
import os, subprocess, time
from pathlib import Path

lms_bin = Path.home() / ".lmstudio" / "bin" / "lms"
env = os.environ.copy()
env["PATH"] = f"{lms_bin.parent}:{env.get('PATH', '')}"

if not lms_bin.exists():
    t0 = time.monotonic()
    print("[remote] Installing LM Studio headless daemon (llmster + lms)...", flush=True)
    r = subprocess.run(
        ["bash", "-lc", "curl -fsSL https://lmstudio.ai/install.sh | bash"],
        env=env,
        text=True,
    )
    print(f"[remote] install rc={r.returncode} elapsed={time.monotonic()-t0:.1f}s", flush=True)
    if r.returncode != 0:
        raise SystemExit(r.returncode)
else:
    print(f"[remote] lms already installed at {lms_bin}", flush=True)

ver = subprocess.run([str(lms_bin), "version"], env=env, capture_output=True, text=True)
print("[remote] lms version:", ver.stdout.strip() or ver.stderr.strip(), flush=True)

t0 = time.monotonic()
r = subprocess.run([str(lms_bin), "daemon", "up"], env=env, text=True)
print(f"[remote] daemon up rc={r.returncode} elapsed={time.monotonic()-t0:.1f}s", flush=True)
if r.returncode != 0:
    raise SystemExit(r.returncode)

print("[remote] /dev/net/tun exists:", os.path.exists("/dev/net/tun"), flush=True)
"""

LOGIN_AND_LINK_PY = r"""
import os, subprocess, time
from pathlib import Path

lms_bin = str(Path.home() / ".lmstudio" / "bin" / "lms")
env = os.environ.copy()
env["PATH"] = f"{Path.home() / '.lmstudio' / 'bin'}:{env.get('PATH', '')}"

key_id = os.environ.get("LMS_KEY_ID", "").strip()
pub_key = os.environ.get("LMS_PUBLIC_KEY", "").strip()
priv_key = os.environ.get("LMS_PRIVATE_KEY", "").strip()
device_name = os.environ.get("LMS_DEVICE_NAME", "colab-spike").strip()
model_id = os.environ.get("LMS_MODEL_ID", "").strip()

if key_id and pub_key and priv_key:
    print("[remote] Logging in via --with-pre-authenticated-keys...", flush=True)
    r = subprocess.run(
        [
            lms_bin, "login",
            "--with-pre-authenticated-keys",
            "--key-id", key_id,
            "--public-key", pub_key,
            "--private-key", priv_key,
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    print(f"[remote] login rc={r.returncode}", flush=True)
    if r.stdout.strip():
        print(r.stdout.strip(), flush=True)
    if r.stderr.strip():
        print(r.stderr.strip(), flush=True)
else:
    print("[remote] LMS_* pre-authenticated keys not set; checking `lms login --status` / help...", flush=True)
    r = subprocess.run([lms_bin, "login", "--help"], env=env, text=True, capture_output=True)
    print((r.stdout or r.stderr).strip(), flush=True)
    print("[remote] Running `lms link --help` to inspect exact CLI subcommands...", flush=True)
    lh = subprocess.run([lms_bin, "link", "--help"], env=env, text=True, capture_output=True)
    print((lh.stdout or lh.stderr).strip(), flush=True)
    if os.environ.get("LMS_INTERACTIVE_PAIR", "0") == "1":
        print("[remote] Starting `lms login` (timeout 180s) — watch for verification URL/code!", flush=True)
        try:
            subprocess.run([lms_bin, "login"], env=env, timeout=180)
        except subprocess.TimeoutExpired:
            print("[remote] lms login timed out after 180s.", flush=True)

print(f"[remote] Enabling LM Link (device_name={device_name})...", flush=True)
subprocess.run([lms_bin, "link", "set-device-name", device_name], env=env, check=False)
r_en = subprocess.run([lms_bin, "link", "enable"], env=env, capture_output=True, text=True, timeout=60)
print(f"[remote] link enable rc={r_en.returncode}", flush=True)
if r_en.stdout.strip():
    print(r_en.stdout.strip(), flush=True)
if r_en.stderr.strip():
    print(r_en.stderr.strip(), flush=True)

r_st = subprocess.run([lms_bin, "link", "status"], env=env, capture_output=True, text=True, timeout=30)
print(f"[remote] link status rc={r_st.returncode}", flush=True)
print((r_st.stdout + "\n" + r_st.stderr).strip(), flush=True)

# List filenames only (never print secret values) under ~/.lmstudio to map identity files.
lm_dir = Path.home() / ".lmstudio"
if lm_dir.is_dir():
    entries = sorted(
        str(p.relative_to(lm_dir))
        for p in lm_dir.rglob("*")
        if p.is_file() and len(p.relative_to(lm_dir).parts) <= 3
    )[:60]
    print("[remote] ~/.lmstudio sample files (names only):", entries, flush=True)

if model_id:
    t0 = time.monotonic()
    print(f"[remote] Downloading model {model_id!r} via `lms get --yes`...", flush=True)
    rg = subprocess.run([lms_bin, "get", model_id, "--yes"], env=env, text=True)
    print(f"[remote] lms get rc={rg.returncode} elapsed={time.monotonic()-t0:.1f}s", flush=True)
"""

DISABLE_LINK_PY = r"""
import subprocess
from pathlib import Path

lms_bin = Path.home() / ".lmstudio" / "bin" / "lms"
if lms_bin.exists():
    r = subprocess.run([str(lms_bin), "link", "disable"], capture_output=True, text=True, timeout=20)
    print(f"[remote] lms link disable rc={r.returncode} out={r.stdout.strip()!r} err={r.stderr.strip()!r}")
"""


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpu", default="T4", choices=SUPPORTED_GPUS)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--session", default=f"spike-lms-{uuid.uuid4().hex[:6]}")
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="Reuse an existing active session named --session.",
    )
    parser.add_argument(
        "--interactive-pair",
        action="store_true",
        help="Run `lms login` waiting up to 180s for browser verification if LMS_* keys are absent.",
    )
    parser.add_argument(
        "--hold-seconds",
        type=int,
        default=0,
        help="Keep runtime alive N seconds after link enable so you can test from local LM Studio.",
    )
    parser.add_argument("--model", default="", help="Optional model handle to benchmark `lms get`.")
    parser.add_argument("--device-name", default="", help="Device label shown in LM Link.")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--public-api", action="store_true", default=None)
    args = parser.parse_args()
    ensure_auth_ready()

    gpu = None if args.cpu else args.gpu
    device_name = args.device_name or f"colab-spike-{(gpu or 'cpu').lower()}"

    def _pre_stop() -> None:
        print("[cleanup] Running remote `lms link disable` to prevent ghost devices...", flush=True)
        run_colab(
            ["exec", "-s", args.session],
            input_text=DISABLE_LINK_PY,
            check=False,
            timeout=30,
            public_api=args.public_api,
        )

    print_usage("before", public_api=args.public_api)

    with managed_session(
        args.session,
        gpu=gpu,
        reuse_existing=args.reuse,
        keep=args.keep,
        public_api=args.public_api,
        pre_stop_hook=_pre_stop,
    ):
        run_colab(
            ["exec", "-s", args.session],
            input_text=INSTALL_AND_DAEMON_PY,
            check=True,
            public_api=args.public_api,
        )

        env_flags = [
            "--env", f"LMS_DEVICE_NAME={device_name}",
            "--env", f"LMS_INTERACTIVE_PAIR={'1' if args.interactive_pair else '0'}",
        ]
        if args.model:
            env_flags.extend(["--env", f"LMS_MODEL_ID={args.model}"])
        for key in ("LMS_KEY_ID", "LMS_PUBLIC_KEY", "LMS_PRIVATE_KEY"):
            val = os.environ.get(key, "").strip()
            if val:
                env_flags.extend(["--env", f"{key}={val}"])

        run_colab(
            ["exec", "-s", args.session, *env_flags],
            input_text=LOGIN_AND_LINK_PY,
            check=True,
            public_api=args.public_api,
        )

        if args.hold_seconds > 0:
            print(
                f"\n[hold] Keeping LM Link active for {args.hold_seconds}s "
                "(Ctrl+C to disable link and stop immediately)...",
                flush=True,
            )
            import time

            time.sleep(args.hold_seconds)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
