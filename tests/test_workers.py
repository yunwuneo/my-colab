"""VM worker checks using a real loopback HTTP server and local dummy processes."""

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import httpx
import pytest

from worker import bootstrap_comfyui as bootstrap
from worker import vm_agent, watchdog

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
    logs = {name: tmp_path / f"{name}.log" for name in ("bootstrap", "comfyui", "watchdog")}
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


def test_agent_logs_increment_in_bytes_and_reset_after_rotation(agent_server):
    client, _, _, logs = agent_server
    path = logs["bootstrap"]
    path.write_bytes("猫\n".encode())
    first = client.get("/logs", headers=AUTH, params={"limit": 3}).json()
    assert (first["text"], first["offset"], first["next_offset"], first["eof"]) == ("猫", 0, 3, False)
    with path.open("ab") as stream:
        stream.write(b"abc")
    next_chunk = client.get("/logs", headers=AUTH, params={"offset": first["next_offset"]}).json()
    assert (next_chunk["text"], next_chunk["offset"], next_chunk["next_offset"], next_chunk["eof"]) == (
        "\nabc", 3, 7, True,
    )
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"replacement line")
    rotated = client.get("/logs", headers=AUTH, params={"offset": 7, "limit": 3}).json()
    assert rotated["reset"] is True
    assert rotated["text"] == "rep"
    resumed = client.get("/logs", headers=AUTH, params={"offset": rotated["next_offset"]}).json()
    assert resumed["text"] == "lacement line"
    assert resumed["reset"] is False
    path.write_bytes(b"x")
    truncated = client.get("/logs", headers=AUTH, params={"offset": resumed["next_offset"]}).json()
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

    r2_url = f"https://{r2_host}/file?synthetic-signature=offline"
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
    assert b"Authorization: Bearer offline-civitai-secret" in configs[0]
    assert r2_url.encode() in configs[1]
    assert b"Authorization" not in configs[1]
    assert f"{r2_host}:443:8.8.8.8" in begun[1]


def test_worker_dl_rejects_misleading_query_before_running_curl(tmp_path, monkeypatch):
    run = Mock(side_effect=AssertionError("curl must never run for this test"))
    monkeypatch.setattr(bootstrap.subprocess, "run", run)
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
    monkeypatch.setattr(bootstrap.subprocess, "run", run)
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
