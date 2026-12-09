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
import shutil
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
MAX_QUEUED = 16
MAX_HISTORY = 20
MAX_EVENT = 16 * 1024
DOWNLOAD_ACTIVE = {"downloading", "verifying", "cancelling"}
DOWNLOAD_TERMINAL = {"done", "error", "cancelled"}
DOWNLOADER = Path(__file__).with_name("bootstrap_comfyui.py")
validate_tokens = bootstrap.validate_tokens
LOGS = {
    "bootstrap": Path("/tmp/my_colab_bootstrap.log"),
    "comfyui": bootstrap.COMFY_LOG,
    "llama": Path("/tmp/llama_server.log"),
    "watchdog": watchdog.DEFAULT_LOG_FILE,
}
PHASES = {"IDLE", "ALLOCATING", "PROVISIONING", "BOOTSTRAPPING", "DOWNLOADING", "LOADING",
          "STARTING", "READY", "BUSY", "STOPPING", "ERROR"}
HOOKS = {"lms_link_disable": ["lms", "link", "disable"]}
RUNNERS = {
    "comfyui": DOWNLOADER,
    "llama_cpp": Path(__file__).with_name("bootstrap_llama.py"),
}
BEARER = re.compile(rb"(?i)\bbearer[ \t]+[^\s\"',;]+")
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
DOWNLOAD_CANCEL = re.compile(r"/downloads/([A-Za-z0-9_-]{1,100})/cancel\Z")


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
        self.condition = threading.Condition(self.lock)
        self.log_positions = {}
        self.jobs = {}
        self.process = None
        saved = read_json(bootstrap.STATUS)
        self.job_id = saved.get("job_id") if isinstance(saved, dict) else None
        if self.job_id:
            self.jobs[self.job_id] = saved
        self.should_unassign = False
        self.downloads = {}
        self._pending_inputs: dict[str, tuple[str, dict[str, str]]] = {}
        self.active_process = None
        self.active_finished = None
        self.closed = False
        self.dispatcher = threading.Thread(target=self.dispatch_downloads, daemon=True)
        self.dispatcher.start()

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
                    "watchdog": status, "watchdog_age_seconds": age, "job": self.job(),
                    "model_downloads": self._list_downloads(), "vm_disk": self.vm_disk()}

    @staticmethod
    def vm_disk():
        root = bootstrap.ROOT.parent
        if root.is_dir():
            with contextlib.suppress(OSError):
                disk = shutil.disk_usage(root)
                return {"total_bytes": disk.total, "free_bytes": disk.free}
        return None

    def _list_downloads(self):
        active, queued, history = [], [], []
        for item in self.downloads.values():
            if item["state"] in DOWNLOAD_ACTIVE:
                active.append(item.copy())
            elif item["state"] == "queued":
                queued.append(item.copy())
            else:
                history.append(item.copy())
        history.sort(key=lambda item: item["finished_at"], reverse=True)
        return active + queued + history

    def list_downloads(self):
        with self.lock:
            return self._list_downloads()

    def create_download(self, payload):
        tokens = payload.get("tokens", {})
        try:
            bootstrap.validate_download_payload(payload)
            download_id, path = payload["id"], payload["path"]
            overwrite = payload.get("overwrite", False)
            with self.condition:
                if (self.closed or self.should_unassign or self.process is not None
                        or not bootstrap.ROOT.is_dir() or bootstrap.ROOT.is_symlink()):
                    return 409, {"error": "runtime_not_ready"}
                if any(item["path"] == path and item["state"] not in DOWNLOAD_TERMINAL
                       for item in self.downloads.values()):
                    return 409, {"error": "download_path_conflict"}
                if download_id in self.downloads:
                    return 409, {"error": "download_id_conflict"}
                if len(self._pending_inputs) >= MAX_QUEUED:
                    return 409, {"error": "download_queue_full"}
                try:
                    dest, _ = bootstrap.download_destination(path)
                except (OSError, ValueError):
                    return 400, {"error": "invalid_model_path"}
                if not overwrite and dest.exists():
                    return 409, {"error": "file_exists"}
                item = {
                    "id": download_id, "path": path, "display_url": bootstrap.sanitize_display_url(payload["url"]),
                    "overwrite": overwrite, "sha256": payload.get("sha256"), "size_bytes": payload.get("size_bytes"),
                    "state": "queued", "bytes_downloaded": 0, "total_bytes": payload.get("size_bytes"),
                    "speed_bps": 0, "percent": None, "created_at": time.time(), "started_at": None,
                    "finished_at": None, "error_code": None, "error": None,
                }
                self._pending_inputs[download_id] = (payload["url"], tokens.copy())
                self.downloads[download_id] = item
                self.condition.notify()
                return 202, {"item": item.copy(), "items": self._list_downloads()}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        finally:
            if isinstance(tokens, dict):
                tokens.clear()

    def _discard_input(self, download_id):
        pending = self._pending_inputs.pop(download_id, None)
        if pending:
            pending[1].clear()

    def _finish_download(self, item, state, error_code=None):
        item.update(state=state, finished_at=time.time(), speed_bps=0, error_code=error_code,
                    error=bootstrap.DOWNLOAD_ERRORS.get(error_code))
        history = [value for value in reversed(self.downloads.values()) if value["state"] in DOWNLOAD_TERMINAL]
        history.sort(key=lambda value: value["finished_at"], reverse=True)
        for old in history[MAX_HISTORY:]:
            self.downloads.pop(old["id"])

    def _stop_download_process(self, process):
        signal_group(process, signal.SIGTERM)

        def kill_later():
            with self.lock:
                if self.active_process is process:
                    signal_group(process, signal.SIGKILL)

        timer = threading.Timer(3, kill_later)
        timer.daemon = True
        timer.start()

    def _cancel_download(self, item):
        if item["state"] == "queued":
            self._discard_input(item["id"])
            self._finish_download(item, "cancelled")
        else:
            item["state"] = "cancelling"
            if self.active_process is not None:
                self._stop_download_process(self.active_process)

    def cancel_download(self, download_id):
        with self.lock:
            item = self.downloads.get(download_id)
            if item is None:
                return 404, {"error": "download_not_found"}
            if item["state"] in {"done", "error"}:
                return 409, {"error": "download_already_finished"}
            if item["state"] in {"cancelled", "cancelling"}:
                return (202 if item["state"] == "cancelling" else 200), {
                    "item": item.copy(), "items": self._list_downloads(),
                }
            self._cancel_download(item)
            finished = self.active_finished if item["state"] == "cancelling" else None
        exited = finished is None or finished.wait(1.5)
        with self.lock:
            return (200 if exited or item["state"] in DOWNLOAD_TERMINAL else 202), {
                "item": item.copy(), "items": self._list_downloads(),
            }

    def _cancel_all_downloads(self):
        items = [item for item in self.downloads.values() if item["state"] in {"queued", "downloading", "verifying"}]
        for item in items:
            self._cancel_download(item)
        return len(items)

    def cancel_all_downloads(self):
        with self.lock:
            return {"cancelled": self._cancel_all_downloads()}

    def dispatch_downloads(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self._pending_inputs)
                if self.closed:
                    return
                download_id, (url, tokens) = next(iter(self._pending_inputs.items()))
                self._pending_inputs.pop(download_id)
                item = self.downloads[download_id]
                item.update(state="downloading", started_at=time.time())
                self.active_finished = threading.Event()
            self.run_download(item, url, tokens)

    def _download_event(self, item, data):
        if not isinstance(data, dict):
            return None
        event = data.get("event")
        if event in ("progress", "verifying", "done"):
            with self.lock:
                for name in ("bytes_downloaded", "total_bytes", "speed_bps", "percent"):
                    value = data.get(name)
                    if type(value) in (int, float) and 0 <= value <= (100 if name == "percent" else 2**53):
                        item[name] = value
                if event == "verifying" and item["state"] == "downloading":
                    item["state"] = "verifying"
            return ("done", None) if event == "done" else None
        if event == "cancelled":
            return "cancelled", None
        if event == "error":
            code = data.get("error_code")
            return "error", code if isinstance(code, str) and code in bootstrap.DOWNLOAD_ERRORS else "transfer_failed"
        return None

    def run_download(self, item, url, tokens):
        process = terminal = None
        try:
            with self.lock:
                if self.closed or item["state"] == "cancelling":
                    return
            process = subprocess.Popen(
                [sys.executable, "-u", str(DOWNLOADER), "--download-one"], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=bootstrap.clean_env(), start_new_session=True,
            )
            with self.lock:
                self.active_process = process
                if self.closed:
                    signal_group(process, signal.SIGKILL)
                elif item["state"] == "cancelling":
                    self._stop_download_process(process)
            payload = {key: item[key] for key in ("id", "path", "overwrite", "size_bytes", "sha256")}
            try:
                with process.stdin as pipe:
                    pipe.write(json.dumps({**payload, "url": url, "tokens": tokens}).encode())
            finally:
                tokens.clear()
            with process.stdout as output:
                while line := output.readline(MAX_EVENT + 1):
                    if len(line) > MAX_EVENT:
                        raise ValueError("download event too large")
                    with contextlib.suppress(ValueError, RecursionError):
                        result = self._download_event(item, json.loads(line))
                        if terminal is None and result is not None:
                            terminal = result
        except (OSError, ValueError, subprocess.SubprocessError):
            if process is not None:
                with self.lock:
                    signal_group(process, signal.SIGKILL)
        finally:
            tokens.clear()
            if process is not None:
                # Wait for exit without reaping, so the cancellation timer cannot signal a reused PID.
                with contextlib.suppress(ChildProcessError):
                    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            with self.lock:
                if process is not None:
                    # Ensure no orphaned child (e.g. curl) survives in the process group before reaping PID.
                    signal_group(process, signal.SIGKILL)
                returncode = process.wait() if process is not None else None
                if terminal == ("done", None) and returncode == 0:
                    self._finish_download(item, "done")
                else:
                    with contextlib.suppress(OSError, ValueError):
                        bootstrap.download_destination(item["path"], check_dest=False)[1].unlink(missing_ok=True)
                    if item["state"] == "cancelling" or terminal == ("cancelled", None):
                        self._finish_download(item, "cancelled")
                    else:
                        code = terminal[1] if terminal and terminal[1] else "worker_stopped"
                        self._finish_download(item, "error", code)
                self.active_process = None
                self.active_finished.set()
                self.active_finished = None

    def close(self):
        with self.condition:
            self.closed = True
            self._cancel_all_downloads()
            if self.active_process is not None:
                signal_group(self.active_process, signal.SIGKILL)
            self.condition.notify()
        self.dispatcher.join()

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
        validate_tokens(tokens)

        with self.lock:
            if job_id in self.jobs:
                return 200, (self.job() if job_id == self.job_id else self.jobs[job_id])
            if self.process is not None:
                return 409, {"error": "bootstrap already running"}
            if self.active_finished is not None or self._pending_inputs:
                return 409, {"error": "downloads already running"}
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
            if self.should_unassign:
                return {"accepted": True}
            self.should_unassign = True
        self.cancel_all_downloads()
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
            if url.path == "/downloads":
                return 200, {"items": self.agent.list_downloads(), "vm_disk": self.agent.vm_disk()}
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
            if url.path == "/downloads":
                return self.agent.create_download(payload)
            if url.path == "/downloads/cancel-all":
                return 200, self.agent.cancel_all_downloads()
            if match := DOWNLOAD_CANCEL.fullmatch(url.path):
                return self.agent.cancel_download(match[1])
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
        previous_signals = {}
        if threading.current_thread() is threading.main_thread():
            def stop(_signum, _frame):
                raise SystemExit(0)

            for sig in (signal.SIGTERM, signal.SIGINT):
                previous_signals[sig] = signal.signal(sig, stop)
        try:
            server.serve_forever()
        finally:
            for sig in previous_signals:
                signal.signal(sig, signal.SIG_IGN)
            try:
                server.agent.close()
            finally:
                for sig, handler in previous_signals.items():
                    signal.signal(sig, handler)


if __name__ == "__main__":
    main()
