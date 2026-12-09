"""VM worker checks using a real loopback HTTP server and local dummy processes."""

import asyncio
import errno
import hashlib
import io
import json
import os
import runpy
import signal
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import httpx
import pytest

from app.services.vm_agent_client import VMAgentClient
from worker import bootstrap_comfyui as bootstrap
from worker import vm_agent, watchdog

from conftest import API, install_session

AGENT_TOKEN = "a" * 64
AUTH = {"X-Agent-Token": AGENT_TOKEN}


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("local VM worker did not reach the expected state")
        time.sleep(0.02)


@pytest.fixture
def agent_server(tmp_path, monkeypatch):
    token_file = tmp_path / "agent.token"
    token_file.write_text(AGENT_TOKEN, encoding="ascii")
    token_file.chmod(0o600)
    logs = {name: tmp_path / f"{name}.log" for name in vm_agent.LOGS}
    monkeypatch.setattr(vm_agent, "LOGS", logs)
    monkeypatch.setattr(bootstrap, "STATUS", tmp_path / "bootstrap.json")
    monkeypatch.setattr(bootstrap, "PHASE", tmp_path / "phase")
    monkeypatch.setattr(watchdog, "DEFAULT_STATUS_FILE", tmp_path / "watchdog.json")
    monkeypatch.setattr(watchdog, "DEFAULT_KEEPALIVE_FILE", tmp_path / "keepalive")
    monkeypatch.setattr(vm_agent.Agent, "_unassign", Mock(side_effect=AssertionError("VM unassign disabled")))
    ready = threading.Event()
    servers = []

    class LocalServer(vm_agent.ThreadingHTTPServer):
        def serve_forever(self):
            servers.append(self)
            ready.set()
            super().serve_forever(poll_interval=0.01)

    monkeypatch.setattr(vm_agent, "ThreadingHTTPServer", LocalServer)
    monkeypatch.setattr(sys, "argv", ["vm_agent.py", "--port", "0", "--token-file", str(token_file)])
    thread = threading.Thread(target=vm_agent.main, daemon=True)
    thread.start()
    assert ready.wait(5)
    server, = servers
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False, timeout=8) as client:
            yield client, server.agent, token_file, logs
    finally:
        if server.agent.process:
            vm_agent.signal_group(server.agent.process, signal.SIGKILL)
        server.shutdown()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_agent_token_origin_and_unlink(agent_server):
    client, _, token_file, _ = agent_server
    assert not token_file.exists()
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"X-Agent-Token": "b" * 64}).status_code == 401
    assert client.get("/health", headers=AUTH | {"Origin": "http://127.0.0.1"}).status_code == 403
    assert client.get("/health", headers=AUTH).json() == {"status": "ok"}
    assert client.post("/pre-stop", headers=AUTH, json={"hook": "unregistered"}).status_code == 400


@pytest.mark.parametrize(("updated", "age"), [(995.25, 4.75), (1050, 0.0), (None, None)])
def test_agent_status_reports_watchdog_age_from_local_clock(agent_server, monkeypatch, updated, age):
    client, *_ = agent_server
    payload = {"busy_reasons": ["gpu_util=90"]}
    if updated is not None:
        payload["updated_at"] = updated
    watchdog.DEFAULT_STATUS_FILE.write_text(json.dumps(payload))
    monkeypatch.setattr(vm_agent, "time", SimpleNamespace(time=lambda: 1000.0))
    status = client.get("/status", headers=AUTH)
    assert status.status_code == 200
    assert status.json()["watchdog_age_seconds"] == age


@pytest.mark.parametrize("stream", ["bootstrap", "llama"])
def test_agent_logs_increment_in_bytes_and_reset_after_rotation(agent_server, stream):
    client, _, _, logs = agent_server
    path = logs[stream]

    def read_log(**params):
        return client.get("/logs", headers=AUTH, params={"stream": stream} | params).json()

    path.write_bytes("猫\n".encode())
    first = read_log(limit=3)
    assert (first["text"], first["offset"], first["next_offset"], first["eof"]) == ("猫", 0, 3, False)
    with path.open("ab") as logfile:
        logfile.write(b"abc")
    next_chunk = read_log(offset=first["next_offset"])
    assert (next_chunk["text"], next_chunk["offset"], next_chunk["next_offset"], next_chunk["eof"]) == (
        "\nabc", 3, 7, True,
    )
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"replacement line")
    rotated = read_log(offset=7, limit=3)
    assert rotated["reset"] is True
    assert rotated["text"] == "rep"
    resumed = read_log(offset=rotated["next_offset"])
    assert resumed["text"] == "lacement line"
    assert resumed["reset"] is False
    path.write_bytes(b"x")
    truncated = read_log(offset=resumed["next_offset"])
    assert truncated["reset"] is True
    assert truncated["text"] == "x"


def test_agent_bootstrap_passes_secrets_in_stdin_and_cancels_process_group(agent_server, tmp_path, monkeypatch):
    client, agent, _, _ = agent_server
    runner = tmp_path / "dummy_runner.py"
    runner_ready = tmp_path / "runner-ready"
    ready = tmp_path / "child-ready"
    stopped = tmp_path / "child-stopped"
    child = tmp_path / "dummy_child.py"
    child.write_text(
        "import os, signal, sys\nfrom pathlib import Path\n"
        "def stop(*_):\n    Path(sys.argv[2]).touch()\n    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "Path(sys.argv[1]).write_text(str(os.getpgrp()))\n"
        "while True: signal.pause()\n"
    )
    runner.write_text(
        "import json, os, signal, subprocess, sys\n"
        "from pathlib import Path\n"
        "job = json.load(sys.stdin)\n"
        "assert len(sys.argv) == 1 and 'HF_TOKEN' not in os.environ\n"
        "token = job['tokens']['HF_TOKEN']\n"
        "assert token == 'mock-download-secret' and job['job_id'] == 'offline-job'\n"
        "assert job['manifest'] == {'offline': True}\n"
        "print(f'stdin accepted: {token} Bearer mock-bearer-secret', flush=True)\n"
        f"child = subprocess.Popen([sys.executable, {str(child)!r}, {str(ready)!r}, {str(stopped)!r}])\n"
        "def stop(*_):\n"
        "    child.wait(timeout=2)\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        f"Path({str(runner_ready)!r}).touch()\n"
        "while True: signal.pause()\n"
    )
    monkeypatch.setattr(vm_agent, "RUNNERS", {"comfyui": runner})
    monkeypatch.setenv("HF_TOKEN", "mock-ambient-secret")
    response = client.post("/jobs/bootstrap", headers=AUTH, json={
        "job_id": "offline-job", "runner": "comfyui", "manifest": {"offline": True},
        "tokens": {"HF_TOKEN": "mock-download-secret"},
    })
    assert response.status_code == 202
    wait_until(lambda: ready.exists() and runner_ready.exists())
    pid = agent.process.pid
    wait_until(lambda: ready.read_text() == str(pid))
    logs = client.get("/logs", headers=AUTH).json()["text"]
    assert "stdin accepted:" in logs
    assert "mock-download-secret" not in logs
    assert "mock-bearer-secret" not in logs
    assert client.post("/jobs/bootstrap/cancel", headers=AUTH, json={"job_id": "offline-job"}).json() == {
        "cancelled": True,
    }
    wait_until(lambda: agent.process is None)
    assert stopped.exists()
    job = client.get("/status", headers=AUTH).json()["job"]
    assert job["state"] == "cancelled"
    assert job["exit_code"] == -signal.SIGTERM


@pytest.mark.parametrize(("pause_limit", "expected_trigger", "uptime"), [
    ([], "max_lifetime_exceeded", 12), (["--paused-phase-max-seconds", "4"], "idle_timeout", 6),
])
def test_watchdog_pause_deadline_and_legacy_cli(tmp_path, monkeypatch, pause_limit, expected_trigger, uptime):
    phase, status, log = (tmp_path / name for name in ("phase", "status", "log"))
    phase.write_text("STARTING")
    argv = ["watchdog.py", "--idle-seconds", "4", "--max-lifetime-seconds", "12", "--poll-interval", "2",
            "--pre-stop-cmd", "echo offline", "--phase-file", str(phase), "--status-file", str(status),
            "--log-file", str(log), "--keepalive-file", str(tmp_path / "keepalive"), "--dry-run", *pause_limit]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(watchdog, "signal", SimpleNamespace(SIGTERM=signal.SIGTERM, SIGINT=signal.SIGINT,
                                                           signal=Mock()))
    monkeypatch.setattr(watchdog, "time", SimpleNamespace(
        monotonic=Mock(side_effect=iter([0, 0, 2, 4, 6, 8, 10, 12])), sleep=Mock(),
        time=time.time, strftime=time.strftime, gmtime=time.gmtime,
    ))
    monkeypatch.setattr(watchdog, "_read_gpu_metrics", lambda: {"util_pct": None, "power_w": None})
    monkeypatch.setattr(watchdog, "_read_net_bytes", lambda: 0)
    assert watchdog.main() == 0
    state = json.loads(status.read_text())
    assert state["trigger_reason"].startswith(expected_trigger)
    assert state["uptime_seconds"] == uptime
    assert state["dry_run"] is True
    assert "Running pre-stop command: echo offline" in log.read_text()


def test_watchdog_retries_unassign_until_success(tmp_path, monkeypatch):

    colab = ModuleType("google.colab")
    unassign = Mock(side_effect=[RuntimeError("offline"), RuntimeError("offline"), None])
    colab.runtime = SimpleNamespace(unassign=unassign)
    monkeypatch.setitem(sys.modules, "google.colab", colab)
    sleep = Mock()
    monkeypatch.setattr(watchdog, "time", SimpleNamespace(
        time=time.time, sleep=sleep, strftime=time.strftime, gmtime=time.gmtime,
    ))
    status, log = tmp_path / "status", tmp_path / "log"
    assert watchdog._trigger_shutdown("test", pre_stop_cmd=None, dry_run=False, log_file=log,
                                      status_file=status, status_payload={}) == 0
    assert unassign.call_count == 3
    assert sleep.call_args_list == [call(15), call(15)]
    assert "unassign_error" not in json.loads(status.read_text())
    assert "attempt 3/5" in log.read_text()


def test_watchdog_truncates_large_log_to_recent_tail(tmp_path):
    path = tmp_path / "watchdog.log"
    path.write_bytes(b"old-prefix\n" + b"x" * (5 * 1024 * 1024) + b"recent\n")
    watchdog._log("final", path)
    data = path.read_bytes()
    assert len(data) == 1024 * 1024
    assert b"old-prefix" not in data
    assert b"recent\n" in data
    assert data.endswith(b"final\n")


@pytest.mark.parametrize(("host", "expected"), [
    ("huggingface.co", "hf-offline"), ("cdn.huggingface.co", "hf-offline"),
    ("hf.co", "hf-offline"), ("evil.com", None), ("evil-huggingface.co", None),
    ("huggingface.co.evil.com", None), ("civitai.com", "civitai-offline"),
])
def test_worker_token_scoped_to_exact_domain_or_subdomain(host, expected):
    tokens = {"HF_TOKEN": "hf-offline", "CIVITAI_TOKEN": "civitai-offline"}
    assert bootstrap.token_header(host, tokens) == expected


@pytest.mark.parametrize("address", [
    "100.64.0.1", "169.254.0.1", "192.0.0.8", "192.0.0.170", "0.0.0.0", "224.0.0.1",
    "::", "::ffff:100.64.1.1", "64:ff9b:1::100", "2002:0a00:0001::1",
    "2001:0000:0808:0808:0000:0000:f5ff:fffe",
])
def test_worker_rejects_nonpublic_and_embedded_ipv4_addresses(address):
    with pytest.raises(ValueError, match="non-public download address"):
        bootstrap.public_address(address)
    assert bootstrap.public_address("8.8.8.8") == "8.8.8.8"
    assert bootstrap.public_address("::ffff:8.8.8.8") == "8.8.8.8"


@pytest.mark.parametrize("previous", [None, "huggingface.co", "civitai.com.example.invalid",
                                      "civitai-delivery-worker-prod.a1.r2.cloudflarestorage.com"])
def test_worker_rejects_civitai_r2_without_civitai_parent(previous):
    with pytest.raises(ValueError, match="not allowlisted"):
        bootstrap.download_host("https://civitai-delivery-worker-prod.a1.r2.cloudflarestorage.com/file",
                                previous_host=previous)


def test_worker_follows_civitai_307_to_exact_r2_host_without_authorization(tmp_path, monkeypatch):
    r2_host = "civitai-delivery-worker-prod.a1.r2.cloudflarestorage.com"
    with pytest.raises(ValueError, match="not allowlisted"):
        bootstrap.download_host("https://unrelated.a1.r2.cloudflarestorage.com/file", previous_host="civitai.com")

    r2_url = f"https://{r2_host}/file?x-amz-signature=offline"
    begun = []
    configs = []
    replies = iter([b"HTTP/1.1 307 Temporary Redirect\r\n\r\n\n307\n" + r2_url.encode() + b"\n", b"",
                    b"HTTP/1.1 200 OK\r\n\r\n\n200\n\n", b""])

    class FakePipe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def write(self, data):
            configs.append(data)

    def popen(args, **kwargs):
        begun.append(args)
        return SimpleNamespace(stdin=FakePipe(), stdout=SimpleNamespace(fileno=lambda: 10, close=Mock()),
                               wait=Mock(), poll=lambda: 0, returncode=0)

    monkeypatch.setattr(bootstrap.subprocess, "Popen", popen)
    monkeypatch.setattr(bootstrap, "os", SimpleNamespace(read=lambda *args: next(replies), environ=os.environ))
    monkeypatch.setattr(bootstrap.select, "select", lambda readers, *args: (readers, [], []))
    monkeypatch.setattr(bootstrap, "resolve_public", lambda host: ["8.8.8.8"])
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(disk_usage=lambda path: SimpleNamespace(free=2**30)))
    part = tmp_path / "file.part"
    part.touch()
    bootstrap.run_download("https://www.civitai.com/api/download/file", part,
                           {"CIVITAI_TOKEN": "offline-civitai-secret"}, Mock(), None)
    with pytest.raises(ValueError, match="url_secret_query_forbidden"):
        bootstrap.reject_secret_query(r2_url)
    assert b"Authorization: Bearer offline-civitai-secret" in configs[0]
    assert r2_url.encode() in configs[1]
    assert b"Authorization" not in configs[1]
    assert f"{r2_host}:443:8.8.8.8" in begun[1]


def test_worker_dl_rejects_misleading_query_before_running_curl(tmp_path, monkeypatch):
    run = Mock(side_effect=AssertionError("curl must never run for this test"))
    monkeypatch.setattr(bootstrap.subprocess, "Popen", run)
    with pytest.raises(ValueError, match="allowlisted"):
        bootstrap.run_download("https://evil.com/?huggingface.co", tmp_path / "model.part",
                               {"HF_TOKEN": "fake-key"}, Mock(), None)
    run.assert_not_called()


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "10.0.0.1", "::ffff:127.0.0.1"])
def test_worker_download_rejects_private_resolution_before_curl(tmp_path, monkeypatch, address):
    monkeypatch.setattr(bootstrap.socket, "getaddrinfo", lambda *args, **kwargs: [
        (None, None, None, "", ("1.1.1.1", 443)),
        (None, None, None, "", (address, 443)),
    ])
    run = Mock(side_effect=AssertionError("curl must never run for this test"))
    monkeypatch.setattr(bootstrap.subprocess, "Popen", run)
    with pytest.raises(ValueError, match="non-public"):
        bootstrap.run_download("https://huggingface.co/model", tmp_path / "model.part",
                               {"HF_TOKEN": "fake-key"}, Mock(), None)
    run.assert_not_called()


def test_bootstrap_filters_torch_from_pip_requirements(tmp_path, monkeypatch):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("torch==2.0\nTorchVision>=1.0\n torchaudio ; python_version>'3.10'\n"
                            "numpy>=1.0\ntorchsde==0.2\ntorch-fidelity\ntorch-c-dlpack-ext\n")
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: None)
    monkeypatch.setenv("HF_TOKEN", "mock-ambient-secret")
    installed = []

    def pip(argv, *, cwd, env, check):
        assert argv[:5] == [sys.executable, "-m", "pip", "install", "-r"]
        assert cwd == tmp_path and check is True
        assert "HF_TOKEN" not in env
        path = Path(argv[5])
        assert path.parent == tmp_path
        installed.extend(path.read_text().splitlines())

    monkeypatch.setattr(bootstrap.subprocess, "run", pip)
    bootstrap.install_requirements(requirements)
    assert installed == ["numpy>=1.0", "torchsde==0.2", "torch-fidelity", "torch-c-dlpack-ext"]
    assert list(tmp_path.iterdir()) == [requirements]


DOWNLOAD_URL = "https://huggingface.co/offline/fixture/resolve/main/weights.bin"
DOWNLOAD_SECRET = "hf_offline_fixture_token"
DOWNLOAD_PATH = "checkpoints/weights.bin"


def download_payload(**overrides):
    return {"id": "offline-id", "url": DOWNLOAD_URL, "path": DOWNLOAD_PATH, **overrides}


@pytest.mark.parametrize("query", [
    "token=offline", "%74oken=offline", "api_key=offline", "x-amz-signature=offline",
    "source=hf_offline_fixture_token", "source=prefix%3Ahf_offline_fixture_token",
])
def test_download_rejects_secret_queries(query):
    with pytest.raises(ValueError, match="url_secret_query_forbidden"):
        bootstrap.reject_secret_query(f"{DOWNLOAD_URL}?{query}")


def test_display_url_removes_query_and_fragment():
    assert bootstrap.sanitize_display_url(f"{DOWNLOAD_URL}?download=true#release") == DOWNLOAD_URL


@pytest.mark.parametrize("path", [
    "checkpoints/" + "模" * 86,
    "checkpoints/" + "模" * 84,  # The filename fits, the hidden partial does not.
    "checkpoints/" + "模" * 86 + "/file.bin",
    "checkpoints/a/../file.bin", "checkpoints/.hidden", "checkpoints/a//file.bin",
    "checkpoints/a\\file.bin", "checkpoints/model.", "checkpoints/model ", "models/model.bin",
])
def test_download_rejects_invalid_path_segments_and_byte_lengths(path):
    with pytest.raises(ValueError, match="invalid model path"):
        bootstrap.validate_model_path_bytes(path)


def test_download_accepts_exact_utf8_byte_limits():
    path = f"checkpoints/{'模' * 85}/{'模' * 83}"
    assert bootstrap.validate_model_path_bytes(path) == path


@pytest.fixture
def standalone_download(tmp_path, monkeypatch, capsys):
    root = tmp_path / "ComfyUI"
    root.mkdir()
    dest = root / "models" / DOWNLOAD_PATH
    part = dest.with_name(f".{dest.name}.part")
    status, phase = tmp_path / "bootstrap.json", tmp_path / "phase"
    status.write_text('{"job_id":"unchanged"}')
    phase.write_text("READY")
    snapshots = [(p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in (status, phase)]
    monkeypatch.setattr(bootstrap, "ROOT", root)
    monkeypatch.setattr(bootstrap, "STATUS", status)
    monkeypatch.setattr(bootstrap, "PHASE", phase)
    monkeypatch.setattr(bootstrap, "KEEPALIVE", tmp_path / "keepalive")
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(
        disk_usage=lambda path: SimpleNamespace(free=2**30),
    ))

    def run(**overrides):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(download_payload(**overrides))))
        code = bootstrap.download_one()
        output = capsys.readouterr()
        assert not output.err
        assert DOWNLOAD_SECRET not in output.out
        assert "?download=" not in output.out
        assert [(p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in (status, phase)] == snapshots
        return code, [json.loads(line) for line in output.out.splitlines()]

    return run, dest, part


def test_download_one_cli_dispatch_does_not_access_bootstrap_state(monkeypatch, capsys):
    status_paths = {bootstrap.STATUS, bootstrap.PHASE}
    # Exercise the real __main__ dispatch and fail before any access to the production paths.
    for method in ("open", "stat", "lstat", "touch", "unlink"):
        original = getattr(Path, method)

        def guarded(path, *args, original=original, **kwargs):
            assert path not in status_paths, f"unexpected bootstrap state access: {path}"
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, method, guarded)
    monkeypatch.setattr(sys, "argv", [str(bootstrap.__file__), "--download-one"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(bootstrap.__file__, run_name="__main__")
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "transfer_failed"


@pytest.mark.parametrize(("status", "curl_code", "media", "error"), [
    (200, 63, "application/octet-stream", "insufficient_disk_space"),
    (200, 28, "application/octet-stream", "download_timeout"),
    (401, 22, "application/octet-stream", "http_auth_failed"),
    (403, 22, "application/octet-stream", "http_auth_failed"),
    (404, 22, "application/octet-stream", "http_not_found"),
    (429, 22, "application/octet-stream", "http_rate_limited"),
    (200, 0, "text/html; charset=UTF-8", "unexpected_html_response"),
    (206, 0, "text/html", "unexpected_html_response"),
])
def test_download_one_maps_curl_failures_and_removes_partial(
    standalone_download, monkeypatch, status, curl_code, media, error,
):
    run, dest, part = standalone_download
    commands = []
    configs = []

    class CurlConfig(io.BytesIO):
        def __exit__(self, *args):
            configs.append(self.getvalue())
            super().__exit__(*args)

    def popen(argv, **kwargs):
        commands.append(argv)
        output = Path(argv[argv.index("--output") + 1])
        assert output == part
        assert output.read_bytes() == b""
        output.write_bytes(b"synthetic partial")
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb") as stream:
            stream.write(f"HTTP/1.1 {status} Test\r\nContent-Type: {media}\r\n\r\n\n{status}\n\n".encode())
        return SimpleNamespace(
            stdin=CurlConfig(), stdout=os.fdopen(read_fd, "rb"), returncode=curl_code,
            wait=Mock(return_value=curl_code), poll=lambda: curl_code,
        )

    monkeypatch.setattr(bootstrap, "resolve_public", lambda host: ["1.1.1.1"])
    monkeypatch.setattr(bootstrap.subprocess, "Popen", popen)
    dest.parent.mkdir(parents=True)
    part.write_bytes(b"partial from a different URL")
    code, events = run(url=DOWNLOAD_URL + "?download=1", tokens={"HF_TOKEN": DOWNLOAD_SECRET})
    assert code == 1
    assert events[-1]["event"] == "error"
    assert events[-1]["error_code"] == error
    assert not dest.exists() and not part.exists()
    [argv] = commands
    assert "--continue-at" not in argv and DOWNLOAD_SECRET not in argv
    assert b"Authorization: Bearer " + DOWNLOAD_SECRET.encode() in configs[0]


def test_download_total_deadline_applies_across_redirects(tmp_path, monkeypatch):
    part = tmp_path / "weights.part"
    part.touch()
    now = 0
    first = b"HTTP/1.1 307 Temporary Redirect\r\n\r\n\n307\nhttps://cdn.hf.co/weights.bin?x-amz-signature=offline\n"
    second = b"HTTP/1.1 200 OK\r\n\r\n\n200\n\n"
    chunks = iter((first, b"", second, b""))

    def read(*args):
        nonlocal now
        now += 2
        return next(chunks)

    def fake_curl(*args, **kwargs):
        return SimpleNamespace(
            stdin=io.BytesIO(), stdout=SimpleNamespace(fileno=lambda: 10, close=Mock()),
            returncode=0, wait=Mock(), poll=lambda: 0,
        )

    curl = Mock(side_effect=fake_curl)
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(bootstrap, "os", SimpleNamespace(read=read, environ=os.environ))
    monkeypatch.setattr(bootstrap.select, "select", lambda readers, *args: (readers, [], []))
    monkeypatch.setattr(bootstrap, "resolve_public", lambda host: ["1.1.1.1"])
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(disk_usage=lambda path: SimpleNamespace(free=2**30)))
    monkeypatch.setattr(bootstrap.subprocess, "Popen", curl)
    with pytest.raises(bootstrap.DownloadError) as exc:
        bootstrap.run_download(DOWNLOAD_URL, part, {}, Mock(), None, max_time=8, resume=False)
    assert exc.value.code == "download_timeout"
    commands = [request.args[0] for request in curl.call_args_list]
    assert [args[args.index("--max-time") + 1] for args in commands] == ["8", "4"]


@pytest.mark.parametrize("failure", ["already-exists", "link-race", "hardlink-unavailable"])
def test_download_one_without_overwrite_preserves_other_writer(standalone_download, monkeypatch, failure):
    run, dest, part = standalone_download
    dest.parent.mkdir(parents=True)
    if failure == "already-exists":
        dest.write_bytes(b"original")
    transfer = Mock(side_effect=lambda url, temp, *args, **kwargs: temp.write_bytes(b"new"))
    monkeypatch.setattr(bootstrap, "run_download", transfer)

    if failure == "link-race":
        original_link = os.link

        def other_writer(temp, target, **kwargs):
            target.write_bytes(b"original")
            return original_link(temp, target, **kwargs)

        monkeypatch.setattr(bootstrap.os, "link", other_writer)
    elif failure == "hardlink-unavailable":
        monkeypatch.setattr(bootstrap.os, "link", Mock(side_effect=OSError(errno.ENOTSUP, "no hardlinks")))
        replace = Mock(wraps=os.replace)
        monkeypatch.setattr(bootstrap.os, "replace", replace)

    code, events = run()
    assert code == 1
    assert events[-1]["error_code"] == ("transfer_failed" if failure == "hardlink-unavailable" else "file_exists")
    if failure == "already-exists":
        transfer.assert_not_called()
    if failure == "hardlink-unavailable":
        replace.assert_not_called()
        assert not dest.exists()
    else:
        assert dest.read_bytes() == b"original"
    assert not part.exists()


def test_download_one_atomically_overwrites_after_successful_hash(standalone_download, monkeypatch):
    run, dest, part = standalone_download
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"old")
    content = b"new complete model"
    monkeypatch.setattr(bootstrap, "run_download",
                        lambda url, temp, *args, **kwargs: temp.write_bytes(content))
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(bootstrap.os, "replace", replace)
    with dest.open("rb") as original:
        code, events = run(overwrite=True, size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest())
        assert original.read() == b"old"
    assert code == 0
    assert [event["event"] for event in events] == ["verifying", "done"]
    replace.assert_called_once_with(part, dest)
    assert dest.read_bytes() == content
    assert not part.exists()


@pytest.mark.parametrize(("failure", "error"), [
    ("wrong-hash", "sha256_mismatch"), ("wrong-size", "size_mismatch"),
    ("empty", "empty_file"), ("failure", "transfer_failed"), ("cancel", None),
])
def test_download_one_cleans_partial_without_publishing(standalone_download, monkeypatch, failure, error):
    run, dest, part = standalone_download
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"previous model")

    def transfer(url, temp, *args, **kwargs):
        assert kwargs["resume"] is False and kwargs["reject_html"] is True
        if failure != "empty":
            temp.write_bytes(b"new partial")
        if failure == "failure":
            raise OSError(f"must not expose {DOWNLOAD_SECRET}")
        if failure == "cancel":
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(bootstrap, "run_download", transfer)
    code, events = run(overwrite=True, sha256="0" * 64, size_bytes=1 if failure == "wrong-size" else None)
    assert code == 1
    assert events[-1]["event"] == ("cancelled" if failure == "cancel" else "error")
    assert events[-1].get("error_code") == error
    if failure == "wrong-hash":
        assert events[0]["event"] == "verifying"
    assert not part.exists()
    assert dest.read_bytes() == b"previous model"


def test_download_one_keepalive_requires_time_and_new_bytes(standalone_download, monkeypatch):
    run, _, _ = standalone_download
    now = 0
    touched = []
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(bootstrap, "KEEPALIVE", SimpleNamespace(touch=lambda: touched.append(now)))

    def transfer(url, temp, tokens, update, expected, **kwargs):
        nonlocal now
        mib = 1024**2
        kib = 1024
        for now, size in [(29, 64 * kib), (30, 64 * kib - 1), (31, 64 * kib), (61, 64 * kib),
                          (62, 1), (63, 128 * kib - 1), (64, 128 * kib), (93, 192 * kib), (94, 192 * kib)]:
            update(size, kib, mib)
        temp.write_bytes(b"complete")

    monkeypatch.setattr(bootstrap, "run_download", transfer)
    code, events = run()
    assert code == 0, events
    assert touched == [31, 64, 94]


@pytest.fixture
def download_agent(agent_server, tmp_path, monkeypatch):
    client, agent, _, logs = agent_server
    root = tmp_path / "ComfyUI"
    root.mkdir()
    monkeypatch.setattr(bootstrap, "ROOT", root)
    runner = tmp_path / "offline_downloader.py"
    runner.write_text(textwrap.dedent(f'''
        import json
        import sys
        import time
        from io import StringIO
        from pathlib import Path
        from types import SimpleNamespace
        from urllib.parse import parse_qs, urlsplit

        sys.path.insert(0, {str(Path(bootstrap.__file__).resolve().parents[1])!r})
        from worker import bootstrap_comfyui as bootstrap

        assert sys.argv[1:] == ["--download-one"]
        trace = Path({str(tmp_path)!r})
        bootstrap.ROOT = trace / "ComfyUI"
        bootstrap.STATUS = trace / "bootstrap.json"
        bootstrap.PHASE = trace / "phase"
        bootstrap.KEEPALIVE = trace / "keepalive"
        bootstrap.shutil = SimpleNamespace(disk_usage=lambda path: SimpleNamespace(free=2**30))
        payload = json.load(sys.stdin)
        name = payload["id"]
        assert payload["tokens"] == {{"HF_TOKEN": {DOWNLOAD_SECRET!r}}}
        mode = parse_qs(urlsplit(payload["url"]).query).get("mode", ["hold"])[0]
        sys.stdin = StringIO(json.dumps(payload))

        def wait_for(suffix):
            until = time.monotonic() + 12
            while not (trace / (name + suffix)).exists():
                if time.monotonic() >= until:
                    raise RuntimeError("offline test gate expired")
                time.sleep(0.01)

        def transfer(url, part, tokens, update, expected, **kwargs):
            part.write_bytes(name.encode())
            with (trace / "started").open("a") as stream:
                stream.write(name + "\\n")
            if mode == "hold":
                wait_for(".release")
            elif mode == "error":
                detail = url + " " + tokens["HF_TOKEN"]
                print(detail, file=sys.stderr)
                raise bootstrap.DownloadError("http_not_found", detail)

        bootstrap.run_download = transfer
        result = bootstrap.download_one(restore_signal=False)
        if mode == "commit":
            (trace / (name + ".committed")).touch()
            wait_for(".exit")
        raise SystemExit(result)
    '''))
    monkeypatch.setattr(vm_agent, "DOWNLOADER", runner)
    return client, agent, root, tmp_path, logs


def enqueue_download(client, name, *, path=None, mode="hold", **overrides):
    return client.post(
        "/downloads", headers=AUTH,
        json=download_payload(id=name, path=path or f"checkpoints/{name}.bin",
                              url=f"{DOWNLOAD_URL}?mode={mode}&download=1",
                              tokens={"HF_TOKEN": DOWNLOAD_SECRET}, **overrides),
    )


def vm_download_state(agent, name):
    return next(item["state"] for item in agent.list_downloads() if item["id"] == name)


def test_vm_download_fifo_queue_bounds_auth_and_public_payload(download_agent):
    client, agent, root, trace, _ = download_agent
    assert client.get("/downloads").status_code == 401
    assert client.get("/downloads", headers=AUTH | {"Origin": "http://127.0.0.1"}).status_code == 403
    status = client.get("/status", headers=AUTH).json()
    assert status["model_downloads"] == []
    assert 0 <= status["vm_disk"]["free_bytes"] <= status["vm_disk"]["total_bytes"]
    assert enqueue_download(client, "first").status_code == 202
    wait_until(lambda: (trace / "started").exists())
    assert vm_download_state(agent, "first") == "downloading"

    assert enqueue_download(client, "second", path="loras/absent/second.bin").status_code == 202
    assert enqueue_download(client, "third").status_code == 202
    assert not (root / "models" / "loras").exists()
    for name, path, error in [
        ("other", "checkpoints/first.bin", "download_path_conflict"),
        ("second", "checkpoints/other.bin", "download_id_conflict"),
    ]:
        response = enqueue_download(client, name, path=path)
        assert (response.status_code, response.json()) == (409, {"error": error})

    for index in range(14):
        assert enqueue_download(client, f"queued-{index}").status_code == 202
    response = enqueue_download(client, "overflow")
    assert (response.status_code, response.json()) == (409, {"error": "download_queue_full"})
    with agent.lock:
        assert len(agent._pending_inputs) == 16
        dropped_tokens = agent._pending_inputs["queued-0"][1]

    cancelled = client.post("/downloads/queued-0/cancel", headers=AUTH)
    assert cancelled.status_code == 200
    assert cancelled.json()["item"]["state"] == "cancelled"
    with agent.lock:
        assert dropped_tokens == {}
        assert "queued-0" not in agent._pending_inputs

    listed = client.get("/downloads", headers=AUTH)
    status = client.get("/status", headers=AUTH)
    logs = client.get("/logs", headers=AUTH, params={"stream": "bootstrap"})
    for response in (listed, status, logs):
        assert response.status_code == 200
        assert DOWNLOAD_SECRET not in response.text
        assert "?mode=" not in response.text and "download=1" not in response.text
    assert listed.json()["vm_disk"]["total_bytes"] == status.json()["vm_disk"]["total_bytes"]
    assert listed.json()["items"] == status.json()["model_downloads"]
    assert listed.json()["items"][0]["display_url"] == DOWNLOAD_URL

    for previous, next_name in (("first", "second"), ("second", "third")):
        assert (trace / "started").read_text().splitlines()[-1] == previous
        (trace / f"{previous}.release").touch()
        wait_until(lambda: (trace / "started").read_text().splitlines()[-1] == next_name)
        assert vm_download_state(agent, previous) == "done"
    assert (trace / "started").read_text().splitlines() == ["first", "second", "third"]
    assert client.post("/downloads/cancel-all", headers=AUTH).status_code == 200


def test_vm_download_preflight_rejects_invalid_inputs_without_changing_disk(download_agent, monkeypatch):
    client, agent, root, _, _ = download_agent
    dest = root / "models" / DOWNLOAD_PATH
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"existing model")
    response = enqueue_download(client, "duplicate", path=DOWNLOAD_PATH)
    assert (response.status_code, response.json()) == (409, {"error": "file_exists"})
    assert dest.read_bytes() == b"existing model"

    for overrides, code in [
        ({"tokens": {"HF_TOKEN": "bad\nvalue"}}, "invalid_tokens"),
        ({"tokens": {"CIVITAI_TOKEN": "offline-token"}}, "invalid_tokens"),
        ({"unexpected": True}, "invalid_request"),
        ({"url": DOWNLOAD_URL + "?%74oken=offline"}, "url_secret_query_forbidden"),
        ({"path": "checkpoints/../escape"}, "invalid_model_path"),
    ]:
        response = client.post("/downloads", headers=AUTH, json=download_payload(**overrides))
        assert (response.status_code, response.json()) == (400, {"error": code})

    with monkeypatch.context() as patch:
        with agent.lock:
            patch.setattr(agent, "process", object())
        response = enqueue_download(client, "not-ready", path="loras/absent/not-ready.bin")
        assert (response.status_code, response.json()) == (409, {"error": "runtime_not_ready"})
    assert not (root / "models" / "loras").exists()
    assert client.get("/downloads", headers=AUTH).json()["items"] == []


def test_vm_download_cancel_sends_sigterm_and_removes_partial(download_agent, monkeypatch):
    client, agent, root, trace, _ = download_agent
    send = Mock(wraps=vm_agent.signal_group)
    monkeypatch.setattr(vm_agent, "signal_group", send)
    assert enqueue_download(client, "active").status_code == 202
    wait_until(lambda: (trace / "started").exists())
    part = root / "models/checkpoints/.active.bin.part"
    assert part.read_bytes() == b"active"
    with agent.lock:
        process = agent.active_process
    assert os.getpgid(process.pid) == process.pid

    response = client.post("/downloads/active/cancel", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["item"]["state"] == "cancelled"
    send.assert_any_call(process, signal.SIGTERM)
    assert process.poll() is not None
    assert not part.exists() and not part.with_name("active.bin").exists()


def test_vm_download_late_cancel_preserves_done_and_reports_terminal_errors(download_agent):
    client, agent, root, trace, _ = download_agent
    assert enqueue_download(client, "committed", mode="commit").status_code == 202
    wait_until(lambda: (trace / "committed.committed").exists())
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(client.post, "/downloads/committed/cancel", headers=AUTH)
        try:
            wait_until(lambda: vm_download_state(agent, "committed") == "cancelling")
        finally:
            (trace / "committed.exit").touch()
        assert cancel.result(timeout=5).json()["item"]["state"] == "done"
    assert (root / "models/checkpoints/committed.bin").read_bytes() == b"committed"
    assert enqueue_download(client, "failed", mode="error").status_code == 202
    wait_until(lambda: vm_download_state(agent, "failed") == "error")
    for path in ("/status", "/logs?stream=bootstrap"):
        public = client.get(path, headers=AUTH)
        assert public.status_code == 200
        assert DOWNLOAD_SECRET not in public.text and "?mode=" not in public.text
    failed = next(item for item in agent.list_downloads() if item["id"] == "failed")
    assert failed["error_code"] == "http_not_found"
    assert failed["error"] == bootstrap.DOWNLOAD_ERRORS["http_not_found"]

    for name in ("committed", "failed"):
        response = client.post(f"/downloads/{name}/cancel", headers=AUTH)
        assert (response.status_code, response.json()) == (409, {"error": "download_already_finished"})
    response = client.post("/downloads/nonexistent/cancel", headers=AUTH)
    assert (response.status_code, response.json()) == (404, {"error": "download_not_found"})


@pytest.mark.parametrize("shutdown", ["cancel-all", "close"])
def test_vm_download_bulk_cleanup_wipes_inputs_and_reaps_active_group(download_agent, monkeypatch, shutdown):
    client, agent, root, trace, _ = download_agent
    send = Mock(wraps=vm_agent.signal_group)
    monkeypatch.setattr(vm_agent, "signal_group", send)
    assert enqueue_download(client, "running").status_code == 202
    wait_until(lambda: (trace / "started").exists())
    assert enqueue_download(client, "pending").status_code == 202
    with agent.lock:
        process = agent.active_process
        pending_tokens = agent._pending_inputs["pending"][1]
    if shutdown == "close":
        agent.close()
        assert not agent.dispatcher.is_alive()
        send.assert_any_call(process, signal.SIGKILL)
    else:
        response = client.post("/downloads/cancel-all", headers=AUTH)
        assert (response.status_code, response.json()) == (200, {"cancelled": 2})
    wait_until(lambda: vm_download_state(agent, "running") == "cancelled")
    assert vm_download_state(agent, "pending") == "cancelled"
    send.assert_any_call(process, signal.SIGTERM)
    with agent.lock:
        assert not agent._pending_inputs and not pending_tokens
        assert agent.active_process is None
    assert process.poll() is not None
    assert not (root / "models/checkpoints/.running.bin.part").exists()
    assert (trace / "started").read_text().splitlines() == ["running"]


@pytest.mark.anyio
async def test_control_plane_downloads_through_real_loopback_vm_agent(
    logged_in, manager, settings, download_agent, monkeypatch,
):
    client, agent, root, trace, _ = download_agent
    monkeypatch.setitem(settings.tokens, "HF_TOKEN", DOWNLOAD_SECRET)
    install_session(manager, port=10001)
    manager.agent = VMAgentClient(client.base_url.port, AGENT_TOKEN)
    api = f"{API}/session/downloads"
    queued = await logged_in.post(api, json={"url": DOWNLOAD_URL + "?download=1", "path": DOWNLOAD_PATH})
    assert queued.status_code == 202
    item = queued.json()["item"]
    assert item["display_url"] == DOWNLOAD_URL
    assert DOWNLOAD_SECRET not in queued.text and "?download=" not in queued.text
    await asyncio.to_thread(wait_until, lambda: (trace / "started").exists())
    assert vm_download_state(agent, item["id"]) == "downloading"

    current = await logged_in.get(api)
    assert current.status_code == 200
    assert current.json()["items"][0]["state"] == "downloading"
    assert current.json()["vm_disk"]["free_bytes"] > 0
    cancelled = await logged_in.post(f"{api}/{item['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["item"]["state"] == "cancelled"
    assert not (root / "models" / DOWNLOAD_PATH).exists()
    assert not (root / "models/checkpoints/.weights.bin.part").exists()
