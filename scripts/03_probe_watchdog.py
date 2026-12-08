#!/opt/my-colab/.venv/bin/python
"""Phase 0 Spike #3: Verify in-VM watchdog pause, GPU burst reset, and unassign().

By default runs watchdog in `--dry-run` mode so we inspect the JSON telemetry cleanly.
Pass `--real-unassign` to verify that a detached background process inside Colab can
successfully terminate its own billable VM via `google.colab.runtime.unassign()`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid

from _common import (
    ROOT_DIR,
    SUPPORTED_GPUS,
    ensure_auth_ready,
    load_dotenv,
    managed_session,
    run_colab,
)

WATCHDOG_LOCAL = ROOT_DIR / "worker" / "watchdog.py"


def _remote_exec_json(session: str, code: str, *, public_api: bool | None) -> dict | None:
    res = run_colab(
        ["exec", "-s", session],
        input_text=code,
        capture=True,
        check=False,
        timeout=20,
        public_api=public_api,
    )
    if res.returncode != 0:
        return None
    text = res.stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        print("[warn] non-JSON output:", text[:200], file=sys.stderr)
        return None


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpu", default="T4", choices=SUPPORTED_GPUS)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--idle-seconds", type=int, default=20)
    parser.add_argument("--session", default=f"spike-wd-{uuid.uuid4().hex[:6]}")
    parser.add_argument(
        "--real-unassign",
        action="store_true",
        help="Actually invoke google.colab.runtime.unassign() from the detached watchdog.",
    )
    parser.add_argument("--public-api", action="store_true", default=None)
    args = parser.parse_args()
    ensure_auth_ready()

    gpu = None if args.cpu else args.gpu
    dry_flag = "" if args.real_unassign else "--dry-run"

    with managed_session(
        args.session,
        gpu=gpu,
        keep=False,
        public_api=args.public_api,
    ):
        print("[1/4] Uploading worker/watchdog.py to /content/watchdog.py...", flush=True)
        run_colab(
            ["upload", "-s", args.session, str(WATCHDOG_LOCAL), "/content/watchdog.py"],
            check=True,
            public_api=args.public_api,
        )

        print("[2/4] Starting detached watchdog in DOWNLOADING phase (timer must stay paused)...", flush=True)
        start_code = f"""
import os, subprocess, sys
from pathlib import Path

Path('/tmp/my_colab_phase').write_text('DOWNLOADING')
for p in ('/tmp/my_colab_watchdog.json', '/tmp/my_colab_watchdog.log'):
    if os.path.exists(p):
        os.remove(p)

cmd = [
    sys.executable, '/content/watchdog.py',
    '--idle-seconds', '{args.idle_seconds}',
    '--max-lifetime-seconds', '600',
    '--poll-interval', '2',
    '--pre-stop-cmd', 'echo pre_stop_hook_ok > /tmp/my_colab_prestop.txt',
]
if {dry_flag!r}:
    cmd.append({dry_flag!r})

proc = subprocess.Popen(
    cmd,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    env=os.environ.copy(),
)
print('watchdog_pid=', proc.pid)
"""
        run_colab(["exec", "-s", args.session], input_text=start_code, check=True, public_api=args.public_api)
        time.sleep(8)
        st_dl = _remote_exec_json(
            args.session,
            "print(open('/tmp/my_colab_watchdog.json').read())",
            public_api=args.public_api,
        )
        print("  DOWNLOADING status:", json.dumps(st_dl, ensure_ascii=False))
        if not st_dl or st_dl.get("idle_seconds", 999) > 2.5 or not st_dl.get("busy"):
            print("[fail] Watchdog did not stay paused during DOWNLOADING!", file=sys.stderr)
            return 1

        print("[3/4] Switching to READY and running synthetic GPU matmul burst...", flush=True)
        burst_code = """
import time
from pathlib import Path
Path('/tmp/my_colab_phase').write_text('READY')
try:
    import torch
    if torch.cuda.is_available():
        a = torch.randn(4096, 4096, device='cuda', dtype=torch.float16)
        b = torch.randn(4096, 4096, device='cuda', dtype=torch.float16)
        t_end = time.monotonic() + 5.0
        while time.monotonic() < t_end:
            c = a @ b
        torch.cuda.synchronize()
        del a, b, c
        torch.cuda.empty_cache()
        print('gpu_burst=done')
    else:
        print('gpu_burst=skipped_no_cuda')
except Exception as e:
    print('gpu_burst_error=', e)
"""
        run_colab(["exec", "-s", args.session], input_text=burst_code, check=True, public_api=args.public_api)
        st_busy = _remote_exec_json(
            args.session,
            "print(open('/tmp/my_colab_watchdog.json').read())",
            public_api=args.public_api,
        )
        print("  Post-burst status:", json.dumps(st_busy, ensure_ascii=False))

        wait_total = args.idle_seconds + 12
        print(
            f"[4/4] Idling for up to {wait_total}s to confirm "
            f"{'REAL runtime.unassign()' if args.real_unassign else 'dry-run trigger'}...",
            flush=True,
        )
        deadline = time.monotonic() + wait_total
        triggered = False
        while time.monotonic() < deadline:
            time.sleep(4)
            if args.real_unassign:
                sr = run_colab(
                    ["sessions"],
                    capture=True,
                    check=False,
                    public_api=args.public_api,
                )
                if args.session not in (sr.stdout or ""):
                    print(f"[ok] Session '{args.session}' disappeared from server (self-unassigned!).")
                    triggered = True
                    break
                print("  still listed on server; waiting...", flush=True)
            else:
                st = _remote_exec_json(
                    args.session,
                    "print(open('/tmp/my_colab_watchdog.json').read())",
                    public_api=args.public_api,
                )
                if st:
                    print(
                        f"  idle={st.get('idle_seconds')}s "
                        f"rem={st.get('idle_remaining_seconds')}s "
                        f"busy={st.get('busy')} reasons={st.get('busy_reasons')} "
                        f"triggered={st.get('triggered')}",
                        flush=True,
                    )
                    if st.get("triggered"):
                        triggered = True
                        break

        if not args.real_unassign:
            log_res = run_colab(
                ["exec", "-s", args.session],
                input_text="print(open('/tmp/my_colab_watchdog.log').read())",
                capture=True,
                check=False,
                public_api=args.public_api,
            )
            print("\n=== Watchdog Log ===")
            print(log_res.stdout.strip())

        if not triggered:
            if args.real_unassign:
                print(
                    "[warn] Session did NOT self-unassign within window. "
                    "Checking watchdog log for errors...",
                    file=sys.stderr,
                )
                log_res = run_colab(
                    ["exec", "-s", args.session],
                    input_text="print(open('/tmp/my_colab_watchdog.log').read())",
                    capture=True,
                    check=False,
                    public_api=args.public_api,
                )
                print(log_res.stdout.strip(), file=sys.stderr)
            return 1

    print("\n[ok] Watchdog verification PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
