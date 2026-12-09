#!/usr/bin/env python3
"""In-VM idle & max-lifetime watchdog for Google Colab GPU runtimes.

Designed to run as a detached background process inside a Colab VM so that
even if the external control plane / local machine goes offline, an idle VM
still cleans up (e.g. `lms link disable`) and terminates itself via
`google.colab.runtime.unassign()`.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

DEFAULT_PHASE_FILE = Path("/tmp/my_colab_phase")
DEFAULT_KEEPALIVE_FILE = Path("/tmp/my_colab_keepalive")
DEFAULT_STATUS_FILE = Path("/tmp/my_colab_watchdog.json")
DEFAULT_LOG_FILE = Path("/tmp/my_colab_watchdog.log")

PAUSED_PHASES = {"PROVISIONING", "BOOTSTRAPPING", "DOWNLOADING", "LOADING", "STARTING", "BUSY"}


def _log(msg: str, log_file: Path) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = f"[{ts}] {msg}\n"
    try:
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(line)
        if log_file.stat().st_size > 5 * 1024 * 1024:
            with log_file.open("r+b") as fh:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(size - 1024 * 1024, 0))
                tail = fh.read()
                fh.seek(0)
                fh.write(tail)
                fh.truncate()
    except OSError:
        pass
    print(line, end="", flush=True)


def _read_gpu_metrics() -> dict[str, float | int | str | None]:
    """Query GPU utilization (%), power draw (W), and VRAM used/total (MiB)."""
    cmd = [
        "nvidia-smi",
        "--query-gpu=utilization.gpu,power.draw,memory.used,memory.total",
        "--format=csv,noheader,nounits",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=True)
    except (FileNotFoundError, subprocess.SubprocessError):
        return {
            "available": 0,
            "util_pct": None,
            "power_w": None,
            "mem_used_mib": None,
            "mem_total_mib": None,
        }
    max_util = 0.0
    total_power = 0.0
    has_power = False
    mem_used = 0.0
    mem_total = 0.0
    for line in res.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            max_util = max(max_util, float(parts[0]))
        except ValueError:
            pass
        try:
            total_power += float(parts[1])
            has_power = True
        except ValueError:
            pass
        try:
            mem_used += float(parts[2])
            mem_total += float(parts[3])
        except ValueError:
            pass
    return {
        "available": 1,
        "util_pct": round(max_util, 2),
        "power_w": round(total_power, 2) if has_power else None,
        "mem_used_mib": round(mem_used, 1),
        "mem_total_mib": round(mem_total, 1),
    }


def _read_net_bytes() -> int:
    """Sum RX+TX bytes across non-loopback interfaces from /proc/net/dev."""
    total = 0
    try:
        lines = Path("/proc/net/dev").read_text(encoding="utf-8").splitlines()[2:]
    except OSError:
        return 0
    for line in lines:
        if ":" not in line:
            continue
        iface, data = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        cols = data.split()
        if len(cols) >= 9:
            try:
                total += int(cols[0]) + int(cols[8])
            except ValueError:
                pass
    return total


def _probe_comfyui_queue(url: str) -> tuple[bool, str | None]:
    """Return (is_busy, reason) by polling ComfyUI /queue."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        running = len(data.get("queue_running") or [])
        pending = len(data.get("queue_pending") or [])
        if running > 0 or pending > 0:
            return True, f"comfyui_queue(running={running},pending={pending})"
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        pass
    return False, None


def _probe_llama_slots(url: str) -> tuple[bool, str | None]:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        limit = 1024**2
        with opener.open(url, timeout=2.0) as response:
            raw = response.read(limit)
        if len(raw) < limit:
            data = json.loads(raw)
            if isinstance(data, list):
                busy = sum(isinstance(item, dict) and item.get("is_processing") is True for item in data)
                if busy:
                    return True, f"llama_slots(busy={busy},total={len(data)})"
    except (OSError, ValueError, HTTPException, RecursionError):
        pass
    return False, None


def _read_phase(phase_file: Path) -> str:
    try:
        return phase_file.read_text(encoding="utf-8").strip().upper() or "READY"
    except OSError:
        return "READY"


def _file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _latest_mtime_in_paths(paths: list[Path]) -> float | None:
    latest: float | None = None
    for path in paths:
        if path.is_file():
            mt = _file_mtime(path)
            if mt is not None and (latest is None or mt > latest):
                latest = mt
        elif path.is_dir():
            try:
                for child in path.rglob("*"):
                    if child.is_file():
                        mt = _file_mtime(child)
                        if mt is not None and (latest is None or mt > latest):
                            latest = mt
            except OSError:
                pass
    return latest


def _write_status(status_file: Path, payload: dict) -> None:
    tmp = status_file.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, status_file)
    except OSError:
        pass


def _trigger_shutdown(
    reason: str,
    *,
    pre_stop_cmd: str | None,
    dry_run: bool,
    log_file: Path,
    status_file: Path,
    status_payload: dict,
) -> int:
    _log(f"TRIGGER SHUTDOWN reason={reason} dry_run={dry_run}", log_file)
    status_payload["triggered"] = True
    status_payload["trigger_reason"] = reason
    status_payload["dry_run"] = dry_run
    status_payload["triggered_at"] = time.time()
    _write_status(status_file, status_payload)

    if pre_stop_cmd:
        _log(f"Running pre-stop command: {pre_stop_cmd}", log_file)
        if not dry_run:
            try:
                res = subprocess.run(
                    ["bash", "-lc", pre_stop_cmd],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                _log(
                    f"pre-stop rc={res.returncode} "
                    f"out={res.stdout.strip()[:200]!r} err={res.stderr.strip()[:200]!r}",
                    log_file,
                )
            except Exception as exc:
                _log(f"pre-stop exception: {exc}", log_file)

    if dry_run:
        _log("DRY_RUN: skipping google.colab.runtime.unassign().", log_file)
        return 0

    for attempt in range(1, 6):
        try:
            from google.colab import runtime  # type: ignore

            _log(f"Calling google.colab.runtime.unassign() (attempt {attempt}/5)...", log_file)
            runtime.unassign()
            status_payload.pop("unassign_error", None)
            _write_status(status_file, status_payload)
            _log("runtime.unassign() returned cleanly.", log_file)
            return 0
        except Exception as exc:
            status_payload["unassign_error"] = type(exc).__name__
            _log(f"ERROR calling google.colab.runtime.unassign(): {type(exc).__name__}", log_file)
            _write_status(status_file, status_payload)
            if attempt < 5:
                time.sleep(15)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--idle-seconds", type=int, default=900)
    parser.add_argument("--max-lifetime-seconds", type=int, default=10800)
    parser.add_argument("--llama-slots-url", default="")
    parser.add_argument("--paused-phase-max-seconds", type=int, default=0)
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--gpu-util-threshold", type=float, default=5.0)
    parser.add_argument("--power-delta-threshold", type=float, default=15.0)
    parser.add_argument("--net-kbps-threshold", type=float, default=256.0)
    parser.add_argument(
        "--comfyui-queue-url",
        default="",
        help="Optional ComfyUI /queue endpoint (e.g. http://127.0.0.1:8188/queue).",
    )
    parser.add_argument(
        "--watch-log-path",
        action="append",
        default=[],
        help="Optional log file/dir whose mtime updates count as activity (repeatable).",
    )
    parser.add_argument("--pre-stop-cmd", default="", help="Shell command run before unassign.")
    parser.add_argument("--phase-file", type=Path, default=DEFAULT_PHASE_FILE)
    parser.add_argument("--keepalive-file", type=Path, default=DEFAULT_KEEPALIVE_FILE)
    parser.add_argument("--status-file", type=Path, default=DEFAULT_STATUS_FILE)
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_FILE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    stop_requested = False

    def _on_signal(signum, _frame):
        nonlocal stop_requested
        _log(f"Received signal {signum}; watchdog exiting without unassign.", args.log_file)
        stop_requested = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    watch_paths = [Path(p).expanduser() for p in args.watch_log_path]
    started_at = time.monotonic()
    last_active_at = started_at
    prev_net = _read_net_bytes()
    prev_ts = started_at
    prev_keepalive_mtime = _file_mtime(args.keepalive_file)
    prev_log_mtime = _latest_mtime_in_paths(watch_paths) if watch_paths else None
    power_baseline: float | None = None
    paused_since: float | None = None

    _log(
        f"Watchdog started pid={os.getpid()} idle={args.idle_seconds}s "
        f"max_ttl={args.max_lifetime_seconds}s poll={args.poll_interval}s "
        f"dry_run={args.dry_run}",
        args.log_file,
    )

    while not stop_requested:
        now = time.monotonic()
        uptime = now - started_at
        dt = max(now - prev_ts, 0.1)

        phase = _read_phase(args.phase_file)
        gpu = _read_gpu_metrics()
        net_bytes = _read_net_bytes()
        net_kbps = max(net_bytes - prev_net, 0) / dt / 1024.0
        prev_net = net_bytes
        prev_ts = now

        reasons: list[str] = []

        if phase in PAUSED_PHASES:
            if paused_since is None:
                paused_since = now
            if args.paused_phase_max_seconds <= 0 or now - paused_since < args.paused_phase_max_seconds:
                reasons.append(f"phase={phase}")
        else:
            paused_since = None

        keepalive_mtime = _file_mtime(args.keepalive_file)
        if keepalive_mtime is not None and keepalive_mtime != prev_keepalive_mtime:
            prev_keepalive_mtime = keepalive_mtime
            reasons.append("keepalive_touched")

        if watch_paths:
            log_mtime = _latest_mtime_in_paths(watch_paths)
            if log_mtime is not None and prev_log_mtime is not None and log_mtime > prev_log_mtime:
                reasons.append("watched_log_updated")
            prev_log_mtime = log_mtime

        util = gpu["util_pct"]
        if isinstance(util, (int, float)) and util >= args.gpu_util_threshold:
            reasons.append(f"gpu_util={util:.1f}%")

        power = gpu["power_w"]
        if isinstance(power, (int, float)):
            if isinstance(util, (int, float)) and util < 2.0:
                if power_baseline is None:
                    power_baseline = power
                else:
                    # Track lowest calm baseline slowly so idle power shifts don't fool us.
                    power_baseline = min(power_baseline, power) * 0.9 + power * 0.1
            if (
                power_baseline is not None
                and (power - power_baseline) >= args.power_delta_threshold
            ):
                reasons.append(
                    f"gpu_power={power:.1f}W(base={power_baseline:.1f}W)"
                )

        if net_kbps >= args.net_kbps_threshold:
            reasons.append(f"net={net_kbps:.1f}KB/s")

        for url, probe in ((args.comfyui_queue_url, _probe_comfyui_queue), (args.llama_slots_url, _probe_llama_slots)):
            if url:
                busy, reason = probe(url)
                if busy and reason:
                    reasons.append(reason)

        if reasons:
            last_active_at = now

        idle_for = now - last_active_at
        idle_remaining = max(args.idle_seconds - idle_for, 0.0)
        ttl_remaining = max(args.max_lifetime_seconds - uptime, 0.0)

        payload = {
            "pid": os.getpid(),
            "updated_at": time.time(),
            "phase": phase,
            "busy": bool(reasons),
            "busy_reasons": reasons,
            "uptime_seconds": round(uptime, 1),
            "idle_seconds": round(idle_for, 1),
            "idle_remaining_seconds": round(idle_remaining, 1),
            "ttl_remaining_seconds": round(ttl_remaining, 1),
            "net_kbps": round(net_kbps, 2),
            "power_baseline_w": round(power_baseline, 2) if power_baseline is not None else None,
            "gpu": gpu,
            "triggered": False,
        }
        _write_status(args.status_file, payload)

        if args.max_lifetime_seconds > 0 and uptime >= args.max_lifetime_seconds:
            return _trigger_shutdown(
                f"max_lifetime_exceeded({uptime:.1f}s>={args.max_lifetime_seconds}s)",
                pre_stop_cmd=args.pre_stop_cmd or None,
                dry_run=args.dry_run,
                log_file=args.log_file,
                status_file=args.status_file,
                status_payload=payload,
            )

        if idle_for >= args.idle_seconds:
            return _trigger_shutdown(
                f"idle_timeout({idle_for:.1f}s>={args.idle_seconds}s)",
                pre_stop_cmd=args.pre_stop_cmd or None,
                dry_run=args.dry_run,
                log_file=args.log_file,
                status_file=args.status_file,
                status_payload=payload,
            )

        time.sleep(args.poll_interval)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
