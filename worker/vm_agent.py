#!/usr/bin/env python3
"""Authenticated VM-local control protocol. Compatible with Python 3.10+."""
from __future__ import annotations

import argparse
import contextlib
import hmac
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import bootstrap_comfyui as bootstrap, watchdog
else:
    import bootstrap_comfyui as bootstrap
    import watchdog

MAX_BODY = 1024 * 1024
LOGS = {
    "bootstrap": Path("/tmp/my_colab_bootstrap.log"),
    "comfyui": bootstrap.COMFY_LOG,
    "watchdog": watchdog.DEFAULT_LOG_FILE,
}
PHASES = {"IDLE", "ALLOCATING", "PROVISIONING", "BOOTSTRAPPING", "DOWNLOADING", "LOADING",
          "STARTING", "READY", "BUSY", "STOPPING", "ERROR"}
HOOKS = {"lms_link_disable": ["lms", "link", "disable"]}
RUNNERS = {"comfyui": Path(__file__).with_name("bootstrap_comfyui.py")}
BEARER = re.compile(rb"(?i)\bbearer[ \t]+[^\s\"',;]+")
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def signal_group(process, sig):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, sig)


class Agent:
    def __init__(self, token):
        self.token = token
        self.secrets = {token.encode()}
        self.lock = threading.Lock()
        self.log_positions = {}
        self.jobs = {}
        self.process = None
        saved = read_json(bootstrap.STATUS)
        self.job_id = saved.get("job_id") if isinstance(saved, dict) else None
        if self.job_id:
            self.jobs[self.job_id] = saved
        self.should_unassign = False

    def job(self):
        value = read_json(bootstrap.STATUS)
        if isinstance(value, dict) and value.get("job_id") == self.job_id:
            return value
        return self.jobs.get(self.job_id)

    def status(self):
        with self.lock:
            status = read_json(watchdog.DEFAULT_STATUS_FILE)
            updated = status.get("updated_at") if isinstance(status, dict) else None
            age = max(0.0, time.time() - updated) if isinstance(updated, (float, int)) and math.isfinite(updated) else None
            return {"phase": watchdog._read_phase(bootstrap.PHASE),
                    "watchdog": status, "watchdog_age_seconds": age, "job": self.job()}

    def start(self, payload):
        if set(payload) - {"job_id", "runner", "manifest", "tokens"}:
            raise ValueError("unknown bootstrap field")
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise ValueError("invalid job_id")
        runner = payload.get("runner")
        if not isinstance(runner, str) or runner not in RUNNERS:
            raise ValueError("invalid runner")
        manifest = payload.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("invalid manifest")
        tokens = payload.get("tokens", {})
        if not isinstance(tokens, dict) or set(tokens) - bootstrap.TOKENS or any(
            not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,2048}", value)
            or '"' in value or "\\" in value for value in tokens.values()
        ):
            raise ValueError("invalid tokens")

        with self.lock:
            if job_id in self.jobs:
                return 200, (self.job() if job_id == self.job_id else self.jobs[job_id])
            if self.process is not None:
                return 409, {"error": "bootstrap already running"}
            self.secrets.update(value.encode() for value in tokens.values())
            initial = {"job_id": job_id, "state": "running", "step": "queued", "step_index": 0,
                       "steps_total": None, "downloads": [], "exit_code": None, "error": None}
            with LOGS["bootstrap"].open("ab") as log:
                process = subprocess.Popen(
                    [sys.executable, "-u", str(RUNNERS[runner])],
                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, env=bootstrap.clean_env(),
                )
            self.process, self.job_id = process, job_id
            self.jobs[job_id] = initial
            pipe_data = json.dumps({"job_id": job_id, "manifest": manifest, "tokens": tokens}).encode()
            threading.Thread(target=self.wait, args=(process, job_id, pipe_data), daemon=True).start()
            return 202, initial

    def wait(self, process, job_id, data):
        process.communicate(data)
        del data
        with self.lock:
            if self.process is process:
                status = self.job()
                if status["state"] == "running":
                    status = status | {"state": "cancelled" if process.returncode < 0 else "error",
                                       "exit_code": process.returncode, "error": "runner stopped"}
                    bootstrap.atomic_write(bootstrap.STATUS, json.dumps(status))
                self.jobs[job_id] = status
                self.process = None

    def cancel(self, job_id=None):
        with self.lock:
            process = self.process if job_id in (None, self.job_id) else None
            if process is None:
                return {"cancelled": False}
            signal_group(process, signal.SIGTERM)
        # A subprocess in the group may ignore TERM even if the parent exits.
        time.sleep(3)
        signal_group(process, signal.SIGKILL)
        return {"cancelled": True}

    def unassign(self):
        with self.lock:
            if not self.should_unassign:
                self.should_unassign = True
                threading.Thread(target=self._unassign, daemon=True).start()
        return {"accepted": True}

    def _unassign(self):
        try:
            watchdog._trigger_shutdown(
                "vm_agent_request", pre_stop_cmd=None, dry_run=False,
                log_file=watchdog.DEFAULT_LOG_FILE, status_file=watchdog.DEFAULT_STATUS_FILE,
                status_payload=read_json(watchdog.DEFAULT_STATUS_FILE) or {},
            )
        finally:
            with self.lock:
                self.should_unassign = False

    def logs(self, stream, offset, limit):
        if stream not in LOGS or offset < 0 or not 1 <= limit <= 32768:
            raise ValueError("invalid log parameters")
        try:
            with self.lock, LOGS[stream].open("rb") as log:
                secrets = tuple(self.secrets)
                stat = os.fstat(log.fileno())
                size = stat.st_size
                identity = stat.st_dev, stat.st_ino
                previous, previous_size, base = self.log_positions.get(stream, (identity, 0, 0))
                if identity != previous or size < previous_size:
                    # Keep cursors from the previous generation distinct even when the new file is larger.
                    base += previous_size + 1
                self.log_positions[stream] = identity, size, base
                reset = not base <= offset <= base + size
                if reset:
                    offset = base
                offset -= base
                start = max(0, offset - 8192)
                log.seek(start)
                raw = log.read(offset - start + limit + 8192)
        except FileNotFoundError:
            return {"stream": stream, "offset": 0, "next_offset": 0, "text": "", "reset": offset != 0, "eof": True}
        masked = bytearray(raw)
        spans = [match.span() for match in BEARER.finditer(raw)]
        # The read may begin inside a very long credential on the previous line.
        if start and b"\n" not in raw[:offset - start]:
            spans.append((0, raw.index(b"\n") if b"\n" in raw else len(raw)))
        for secret in secrets:
            pos = raw.find(secret)
            while pos >= 0:
                spans.append((pos, pos + len(secret)))
                pos = raw.find(secret, pos + 1)
        for left, right in spans:
            masked[left:right] = b"*" * (right - left)
        count = min(limit, max(0, len(raw) - (offset - start)))
        return {"stream": stream, "offset": base + offset, "next_offset": base + offset + count,
                "text": masked[offset - start:offset - start + count].decode(errors="replace"),
                "reset": reset, "eof": offset + count >= size}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        pass

    @property
    def agent(self):
        return self.server.agent

    def respond(self, code, payload):
        self.close_connection = True
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        if "Origin" in self.headers:
            return 403, {"error": "origin_forbidden"}
        tokens = self.headers.get_all("X-Agent-Token", [])
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), self.agent.token.encode()):
            return 401, {"error": "unauthorized"}
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            return 400, {"error": "invalid_body_framing"}
        length = int(lengths[0]) if lengths else 0
        if length < 0:
            raise ValueError("invalid length")
        if length > MAX_BODY:
            return 413, {"error": "body_too_large"}

        url = urlsplit(self.path)
        if self.command == "GET":
            if url.path == "/health":
                return 200, {"status": "ok"}
            if url.path == "/status":
                return 200, self.agent.status()
            if url.path == "/logs":
                args = parse_qs(url.query)
                return 200, self.agent.logs(args.get("stream", ["bootstrap"])[0],
                                            int(args.get("offset", ["0"])[0]),
                                            int(args.get("limit", ["32768"])[0]))
        if self.command == "POST":
            payload = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(payload, dict):
                raise ValueError("invalid body")
            if url.path == "/jobs/bootstrap":
                return self.agent.start(payload)
            if url.path == "/jobs/bootstrap/cancel":
                return 200, self.agent.cancel(payload.get("job_id"))
            if url.path == "/keepalive":
                watchdog.DEFAULT_KEEPALIVE_FILE.touch()
                return 200, {"ok": True}
            if url.path == "/phase":
                phase = payload.get("phase")
                if not isinstance(phase, str) or phase not in PHASES:
                    raise ValueError("invalid phase")
                bootstrap.atomic_write(bootstrap.PHASE, phase)
                return 200, {"phase": phase}
            if url.path == "/pre-stop":
                hook = payload.get("hook")
                if not isinstance(hook, str) or hook not in HOOKS or set(payload) != {"hook"}:
                    raise ValueError("invalid hook")
                result = subprocess.run(HOOKS[hook], timeout=30, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=bootstrap.clean_env())
                return 200, {"ok": result.returncode == 0, "exit_code": result.returncode}
            if url.path == "/self-unassign":
                return 202, self.agent.unassign()
        return 404, {"error": "not_found"}

    def handle_request(self):
        try:
            status, result = self.dispatch()
        except (ValueError, TypeError, RecursionError):
            status, result = 400, {"error": "invalid_request"}
        except (OSError, subprocess.SubprocessError):
            status, result = 500, {"error": "worker_error"}
        self.respond(status, result)

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = handle_request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["127.0.0.1"], default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8189)
    parser.add_argument("--token-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        with args.token_file.open("r", encoding="ascii") as source:
            args.token_file.unlink()
            token = source.read(100).strip()
    except (OSError, UnicodeError):
        parser.error("agent token could not be read")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", token):
        parser.error("invalid agent token")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.agent = Agent(token)
        server.serve_forever()


if __name__ == "__main__":
    main()
