"""Validate llama presets, local installation, and watchdog probes offline."""

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import time
from http.client import IncompleteRead
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest
from pydantic import ValidationError

from app.drivers.registry import DRIVERS
from app.models.presets import Preset
from worker import bootstrap_llama as llama
from worker import watchdog

URL = "https://huggingface.co/offline/model/resolve/main/model.gguf"
RELEASE_URL = "https://github.com/offline/llama/releases/download/v1/llama.tar.gz"
FIRST = "gguf/qwen/model-00001-of-00002.gguf"
SECOND = "gguf/qwen/model-00002-of-00002.gguf"


def model(path):
    return {"path": path, "url": URL}


def preset_data(**changes):
    return {"id": "offline-llama", "name": "Offline llama", "driver": "llama_cpp",
            "models": [model("gguf/qwen/model.gguf")]} | changes


@pytest.mark.parametrize(("filenames", "primary"), [
    (["gguf/model.gguf"], "gguf/model.gguf"),
    ([SECOND, FIRST], FIRST),
])
def test_preset_model_defaults_and_worker_launch_contract(filenames, primary):
    preset = Preset.model_validate(preset_data(models=[model(path) for path in filenames]))
    assert preset.llama.primary_model == primary
    driver = DRIVERS["llama_cpp"]
    assert (driver.slot, driver.health_path, driver.llama_slots_path, driver.log_stream) == (
        "text", "/health", "/slots", "llama",
    )
    assert driver.remote_service_port == llama.LLAMA_PORT == 8190
    manifest = driver.manifest(preset, "CPU", ctx_size=4096)
    args = llama.server_args(manifest, primary)
    assert args[:8] == ["--host", "127.0.0.1", "--port", "8190", "-m", primary, "--alias", preset.id]
    for flag, expected in (("-c", "4096"), ("-ngl", "0"), ("-fa", "off"), ("-ctv", "f16"),
                           ("--fit", "off"), ("-lv", "1")):
        assert args[args.index(flag) + 1] == expected
    assert {"--slots", "--metrics", "--no-webui"} <= set(args)
    assert "--log-disable" not in args


@pytest.mark.parametrize("flag", ["--verbose", "-lv", "--log-verbosity"])
def test_worker_rejects_extra_logging_flags(flag):
    preset = Preset.model_validate(preset_data())
    manifest = DRIVERS["llama_cpp"].manifest(preset, "CPU") | {"extra_llama_args": [flag]}
    with pytest.raises(ValueError, match="invalid extra llama argument"):
        llama.server_args(manifest, preset.llama.primary_model)


@pytest.mark.parametrize(("changes", "error"), [
    ({"models": [model(FIRST)]}, "complete and consecutive"),
    ({"models": [model(FIRST), model(SECOND.replace("/qwen/", "/other/"))]}, "share a parent"),
    ({"models": [model(FIRST), model(SECOND.replace("/model-", "/different-"))]}, "complete and consecutive"),
    ({"models": [model("checkpoints/model.gguf")]}, "invalid GGUF model path"),
    ({"custom_nodes": [{"repo": "https://github.com/offline/node"}]}, "cannot configure ComfyUI"),
    ({"extra_comfy_args": ["--cpu"]}, "cannot configure ComfyUI"),
    ({"llama": {"extra_llama_args": ["--host"]}}, "unsupported or duplicate llama argument"),
    ({"llama": {"extra_llama_args": ["--metrics", "--metrics"]}}, "unsupported or duplicate llama argument"),
    ({"llama": {"chat_template": "../template"}}, "String should match pattern"),
    ({"driver": "comfyui", "llama": {}, "models": []}, "cannot configure llama-server"),
])
def test_preset_rejects_cross_workload_and_incomplete_invalid_models(changes, error):
    with pytest.raises(ValidationError, match=error):
        Preset.model_validate(preset_data(**changes))


def test_cuda13_release_is_pinned():
    assert llama.RELEASES["ggml_cuda13"] == {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13075/llama-b13075-bin-ubuntu-cuda-13.5-x64.tar.gz",
        "size_bytes": 234214903,
        "sha256": "97f568793b49ac4571368f8852b3712f2d52cdab4101356c176f9b7ee6c20f04",
    }


@pytest.mark.parametrize(("confstr", "fallback", "version"), [
    ("glibc 2.38", None, (2, 38)),
    ("glibc 2.34", None, (2, 34)),
    ("glibc 2.33", None, (2, 33)),
    (None, ("glibc", "2.39"), (2, 39)),
    (ValueError("unsupported confstr"), ("glibc", "2.37"), (2, 37)),
    ("unknown", None, (0, 0)),
    (None, ("musl", "1.2.5"), (0, 0)),
])
def test_detect_glibc(monkeypatch, confstr, fallback, version):
    probe = Mock(side_effect=confstr) if isinstance(confstr, Exception) else Mock(return_value=confstr)
    libc_ver = Mock(return_value=fallback)
    monkeypatch.setattr(llama.os, "confstr", probe)
    monkeypatch.setattr(llama.platform, "libc_ver", libc_ver)
    assert llama.detect_glibc() == version
    probe.assert_called_once_with("CS_GNU_LIBC_VERSION")
    assert libc_ver.call_count == (fallback is not None)


@pytest.mark.parametrize(("glibc", "cpu", "cuda", "expected"), [
    ((2, 33), False, 13, None),
    ((2, 33), True, 13, None),
    ((2, 34), False, 12, ("aidock_cuda",)),
    ((2, 37), True, 13, ("aidock_cuda",)),
    ((2, 38), True, 13, ("ggml_cpu", "aidock_cuda")),
    ((2, 38), False, 12, ("ggml_cuda", "ggml_cuda13", "aidock_cuda")),
    ((2, 39), False, 13, ("ggml_cuda13", "ggml_cuda", "aidock_cuda")),
    ((2, 39), False, None, ("ggml_cuda13", "ggml_cuda", "aidock_cuda")),
])
def test_release_selection_uses_glibc_and_cuda(monkeypatch, glibc, cpu, cuda, expected):
    monkeypatch.setattr(llama, "detect_glibc", lambda: glibc)
    detect_cuda = Mock(return_value=cuda)
    monkeypatch.setattr(llama, "detect_cuda_major", detect_cuda)
    if expected is None:
        with pytest.raises(RuntimeError, match="^unsupported glibc version$"):
            llama.release_candidates(cpu)
    else:
        assert llama.release_candidates(cpu) == expected
    assert detect_cuda.call_count == (glibc >= (2, 38) and not cpu)


@pytest.fixture
def host_root(tmp_path, monkeypatch):
    monkeypatch.setattr(llama, "Path", lambda path: tmp_path / path.lstrip("/"))
    return tmp_path


@pytest.mark.parametrize(("libraries", "major"), [
    (("usr/local/cuda/lib64/libcudart.so.13",), 13),
    (("usr/local/cuda/targets/x86_64-linux/lib/libcudart.so.13",), 13),
    (("usr/local/cuda-13.5/lib64/libcudart.so.13",), 13),
    (("usr/local/cuda-12.8/lib64/libcudart.so.12",), 12),
    (("usr/lib/x86_64-linux-gnu/libcudart.so.12",), 12),
    (("lib/x86_64-linux-gnu/libcudart.so.13",), 13),
    (("usr/local/lib/python3.11/site-packages/nvidia/cuda_runtime/lib/libcudart.so.12",), 12),
    (("usr/local/lib/python3.12/dist-packages/nvidia/cu13/lib/libcudart.so.13",
      "usr/local/cuda/lib64/libcudart.so.12"), 13),
    ((), None),
])
def test_detect_cuda_major(host_root, libraries, major):
    for library in libraries:
        path = host_root / library
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert llama.detect_cuda_major() == major


def test_library_path_includes_installed_and_host_cuda_libraries(host_root):
    paths = [
        "install/bin",
        "install/lib",
        "usr/local/lib/python3.12/dist-packages/nvidia/cu13/lib",
        "usr/local/lib/python3.11/site-packages/nvidia/cuda_runtime/lib",
        "usr/local/cuda/lib64",
        "usr/local/cuda/targets/x86_64-linux/lib",
        "usr/local/cuda-13.1/lib64",
        "usr/local/cuda-13.5/lib64",
        "usr/local/cuda-12.8/lib64",
        "usr/lib/x86_64-linux-gnu",
        "lib/x86_64-linux-gnu",
    ]
    for path in reversed(paths):
        (host_root / path).mkdir(parents=True)
    install = host_root / "install"
    result = llama.library_path(install / "bin/llama-server", install)
    assert result.split(os.pathsep) == [str(host_root / path) for path in paths]


def tar_entry(name, *, kind=tarfile.REGTYPE, link="", content=b""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.size = kind, link, len(content)
    info.mode = 0o755 if info.isdir() or name.endswith("llama-server") else 0o644
    return info, io.BytesIO(content)


def write_tar(archive, entries):
    with tarfile.open(archive, "w") as package:
        for info, data in entries:
            package.addfile(info, data)


def test_archive_accepts_shared_library_symlink_and_keeps_executable_mode(tmp_path):
    archive, install = tmp_path / "fixture.tar", tmp_path / "install"
    write_tar(archive, [
        tar_entry("bin/llama-server", content=b"fixture-binary"),
        tar_entry("lib", kind=tarfile.DIRTYPE),
        tar_entry("lib/libggml.so.1", content=b"fixture-library"),
        tar_entry("lib/libggml.so", kind=tarfile.SYMTYPE, link="libggml.so.1"),
    ])
    llama.safe_extract_tar(archive, install)
    assert (install / "bin/llama-server").stat().st_mode & 0o111 == 0o111
    link = install / "lib/libggml.so"
    assert link.is_symlink() and link.read_bytes() == b"fixture-library"
    assert not list(tmp_path.glob(".llama-extract-*"))


@pytest.mark.parametrize(("name", "kind", "link", "error"), [
    ("../outside", tarfile.REGTYPE, "", "unsafe tar path"),
    ("/outside", tarfile.REGTYPE, "", "unsafe tar path"),
    ("lib/library.so", tarfile.SYMTYPE, "../../outside", "tar link escapes"),
    ("lib/library.so", tarfile.SYMTYPE, "/outside", "absolute tar symlink"),
    ("lib/library.so", tarfile.LNKTYPE, "../outside", "unsafe tar path"),
    ("unexpected-device", tarfile.CHRTYPE, "", "unsupported tar member"),
])
def test_unsafe_archive_does_not_replace_existing_installation(tmp_path, name, kind, link, error):
    archive, install = tmp_path / "fixture.tar", tmp_path / "install"
    install.mkdir()
    sentinel = install / "current"
    sentinel.write_text("preserve this installation")
    if name.startswith("/"):
        name = str(tmp_path / name.lstrip("/"))
    if link.startswith("/"):
        link = str(tmp_path / link.lstrip("/"))
    write_tar(archive, [tar_entry("partial", content=b"staging only"), tar_entry(name, kind=kind, link=link)])
    with pytest.raises(ValueError, match=error):
        llama.safe_extract_tar(archive, install)
    assert set(install.iterdir()) == {sentinel}
    assert sentinel.read_text() == "preserve this installation"
    assert not (tmp_path / "outside").exists()
    assert not list(tmp_path.glob(".llama-extract-*"))


@pytest.mark.parametrize("limit", ["member_count", "unpacked_bytes"])
def test_archive_rejects_excessive_members_or_declared_size_without_large_fixture(tmp_path, limit):
    archive, install = tmp_path / "fixture.tar", tmp_path / "install"
    if limit == "member_count":
        write_tar(archive, (tar_entry(".", kind=tarfile.DIRTYPE) for _ in range(1001)))
    else:
        info = tarfile.TarInfo("large-file")
        info.size = 2 * 1024**3 + 1
        archive.write_bytes(info.tobuf() + b"\0" * 1024)
    with pytest.raises(ValueError, match="tar extraction limits exceeded"):
        llama.safe_extract_tar(archive, install)
    assert not install.exists()
    assert not list(tmp_path.glob(".llama-extract-*"))


@pytest.mark.parametrize("corruption", [None, "size", "sha256"])
def test_binary_release_checks_integrity_without_forwarding_model_tokens(tmp_path, monkeypatch, corruption):
    source = tmp_path / "release-fixture.tar"
    write_tar(source, [tar_entry("bin/llama-server", content=b"fixture")])
    contents = source.read_bytes()
    archive_size = len(contents) + (1 if corruption == "size" else 0)
    checksum = "0" * 64 if corruption == "sha256" else hashlib.sha256(contents).hexdigest()
    metadata = {"url": RELEASE_URL, "size_bytes": archive_size, "sha256": checksum}
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def run_download(url, path, tokens, update, expected_size):
        assert (url, tokens, expected_size) == (RELEASE_URL, {}, archive_size)
        path.write_bytes(contents)

    transfer = Mock(side_effect=run_download)
    smoke = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(llama, "RELEASES", {"ggml_cpu": metadata})
    monkeypatch.setattr(llama, "release_candidates", lambda cpu: ("ggml_cpu",))
    monkeypatch.setattr(llama.common, "run_download", transfer)
    monkeypatch.setattr(llama.subprocess, "run", smoke)
    bootstrap = llama.Bootstrap("offline", {}, {"HF_TOKEN": "synthetic-model-token"})
    if corruption:
        with pytest.raises(RuntimeError, match="no compatible llama-server release"):
            bootstrap.install(workspace, cpu=True)
        smoke.assert_not_called()
        assert not list(workspace.iterdir())
    else:
        binary, env = bootstrap.install(workspace, cpu=True)
        assert binary.read_bytes() == b"fixture"
        smoke.assert_called_once()
        assert smoke.call_args.args == ([str(binary), "--version"],)
        assert str(binary.parent) in env["LD_LIBRARY_PATH"].split(":")
        assert "HF_TOKEN" not in env
    transfer.assert_called_once()
    assert not list(workspace.glob("*.tar.gz*"))


@pytest.mark.parametrize(("stderr", "diagnostic"), [
    (b"\n \t\r\nCUDA init\x00 failed\xff\nsecond line", "ggml_cuda13 smoke test failed: CUDA init failed"),
    (b"x" * 201 + b"\nsecond line", "ggml_cuda13 smoke test failed: " + "x" * 200),
    (b"llama-server: error while loading shared libraries: libcudart.so.13: missing",
     "ggml_cuda13 could not load libcudart.so.13"),
    (b"llama-server: error while loading shared libraries: invalid name: missing", None),
    (b"\n \t\x00\xff\r\n", None),
])
def test_install_logs_smoke_failure_and_tries_next_release(tmp_path, monkeypatch, capsys, stderr, diagnostic):
    def extract(_archive, destination):
        destination.mkdir()
        (destination / "llama-server").touch()

    monkeypatch.setattr(llama, "release_candidates", lambda cpu: ("ggml_cuda13", "ggml_cuda"))
    monkeypatch.setattr(llama, "_download", Mock())
    monkeypatch.setattr(llama, "safe_extract_tar", extract)
    monkeypatch.setattr(llama.subprocess, "run", Mock(side_effect=[
        subprocess.CompletedProcess(["llama-server", "--version"], 1, stderr=stderr),
        subprocess.CompletedProcess(["llama-server", "--version"], 0),
    ]))
    bootstrap = llama.Bootstrap("offline", {}, {})
    binary, _ = bootstrap.install(tmp_path, cpu=False)
    assert binary == tmp_path / "ggml_cuda/llama-server"
    assert not (tmp_path / "ggml_cuda13").exists()
    lines = [diagnostic] if diagnostic else []
    assert capsys.readouterr().out.splitlines() == lines + [
        "ggml_cuda13 installation failed (CalledProcessError)",
    ]


def test_model_disk_shortage_fails_before_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(llama, "ROOT", tmp_path)
    monkeypatch.setattr(llama.shutil, "disk_usage", lambda _: SimpleNamespace(free=llama.DISK_RESERVE + 9))
    download = Mock(side_effect=AssertionError("disk preflight was bypassed"))
    write_status = Mock()
    monkeypatch.setattr(llama.common, "run_download", download)
    monkeypatch.setattr(llama.common, "atomic_write", write_status)
    bootstrap = llama.Bootstrap("offline", {}, {})
    with pytest.raises(RuntimeError, match="insufficient free disk space"):
        bootstrap.download_models([model("gguf/model.gguf") | {"size_bytes": 10}])
    download.assert_not_called()
    write_status.assert_not_called()
    assert not list(tmp_path.rglob("*.part"))


@pytest.fixture
def llama_startup(tmp_path, monkeypatch):
    preset = Preset.model_validate(preset_data())
    bootstrap = llama.Bootstrap("offline", DRIVERS["llama_cpp"].manifest(preset, "CPU"), {})
    log = tmp_path / "llama_server.log"
    monkeypatch.setattr(llama, "ROOT", tmp_path / "llama")
    monkeypatch.setattr(llama, "LLAMA_LOG", log)
    monkeypatch.setattr(llama.common, "PHASE", tmp_path / "phase")
    monkeypatch.setattr(llama.common, "STATUS", tmp_path / "status")
    monkeypatch.setattr(bootstrap, "install", lambda workspace, _: (workspace / "llama-server", {}))
    monkeypatch.setattr(bootstrap, "download_models", Mock())
    monkeypatch.setattr(bootstrap, "stop", Mock())
    return bootstrap, log


def test_llama_startup_probes_the_configured_port(llama_startup, monkeypatch):
    bootstrap, _ = llama_startup
    launch = Mock(return_value=Mock(poll=Mock(return_value=None)))
    open_health = Mock(return_value=io.BytesIO())
    open_health.return_value.status = 200
    monkeypatch.setattr(llama.subprocess, "Popen", launch)
    monkeypatch.setattr(llama.common.DIRECT, "open", open_health)
    bootstrap.run()
    assert launch.call_args.args[0][1:5] == ["--host", "127.0.0.1", "--port", "8190"]
    open_health.assert_called_once_with("http://127.0.0.1:8190/health", timeout=2)
    assert bootstrap.status["state"] == "succeeded"


@pytest.mark.parametrize("diagnostic", [b"", b"x" * 9000, (
    b"E srv start: couldn't bind HTTP server socket, port: 8190 "
    b"Bearer\toffline-bearer-secret access_token=offline-access-secret hf_offline_fixture " + b"x" * 200 + b"\n\n"
)])
def test_llama_startup_exit_summarizes_new_log_without_rewriting_it(llama_startup, monkeypatch, diagnostic):
    bootstrap, log = llama_startup
    previous = b"E previous startup failure\n"
    log.write_bytes(previous)

    def launch(*_, stdout, **kwargs):
        stdout.write(diagnostic)
        return Mock(poll=Mock(return_value=1))

    monkeypatch.setattr(llama.subprocess, "Popen", launch)
    with pytest.raises(RuntimeError, match="^llama-server exited during startup") as error:
        bootstrap.run()
    base, _, summary = str(error.value).partition(": ")
    assert base == "llama-server exited during startup"
    if diagnostic.startswith(b"E"):
        assert summary.startswith("E srv start: couldn't bind HTTP server socket, port: 8190")
        assert len(summary) == 200 and summary.count("[redacted]") == 3
        assert not any(secret in summary for secret in ("offline-bearer-secret", "offline-access-secret", "hf_"))
    else:
        assert summary == ""
    assert log.read_bytes() == previous + diagnostic
    bootstrap.stop.assert_called_once()


@pytest.mark.parametrize(("response", "reason"), [
    (b'[{"is_processing":true},{"is_processing":false},null]', "llama_slots(busy=1,total=3)"),
    (b'[{"is_processing":false},{"is_processing":1}]', None),
    (b'{"is_processing":true}', None),
    (b'not JSON', None),
    (b"[" * 2000 + b"]" * 2000, None),
    (b'[{"is_processing":true}]' + b' ' * (1024**2), None),
    (TimeoutError("local timeout"), None),
    (URLError("local connection failure"), None),
    (HTTPError("http://127.0.0.1:8190/slots", 503, "loading", {}, None), None),
    (IncompleteRead(b"["), None),
])
def test_watchdog_llama_slots_probe_is_bounded_and_tolerates_local_failures(monkeypatch, response, reason):
    upstream = Mock()
    body = None
    if isinstance(response, IncompleteRead):
        body = io.BytesIO()
        body.read = Mock(side_effect=response)
    elif isinstance(response, Exception):
        upstream.open.side_effect = response
    else:
        body = io.BytesIO(response)
        body.read = Mock(side_effect=body.read)
    if body is not None:
        upstream.open.return_value = body
    monkeypatch.setattr(watchdog.urllib.request, "build_opener", lambda _: upstream)
    url = "http://127.0.0.1:8190/slots"
    assert watchdog._probe_llama_slots(url) == (reason is not None, reason)
    upstream.open.assert_called_once_with(url, timeout=2.0)
    if body is not None:
        body.read.assert_called_once_with(1024**2)
        assert body.closed


def test_watchdog_cli_counts_active_llama_at_idle_deadline(tmp_path, monkeypatch):
    phase, status, log = (tmp_path / name for name in ("phase", "status", "log"))
    phase.write_text("READY")
    url = "http://127.0.0.1:8190/slots"
    monkeypatch.setattr(sys, "argv", [
        "watchdog.py", "--llama-slots-url", url, "--idle-seconds", "4", "--poll-interval", "2",
        "--phase-file", str(phase), "--status-file", str(status), "--log-file", str(log),
        "--keepalive-file", str(tmp_path / "keepalive"), "--dry-run",
    ])
    upstream = Mock()
    upstream.open.side_effect = [io.BytesIO(body) for body in (
        b"[]", b"[]", b'[{"is_processing":true}]', b"[]", b"[]",
    )]
    monkeypatch.setattr(watchdog.urllib.request, "build_opener", lambda _: upstream)
    monkeypatch.setattr(watchdog, "signal", SimpleNamespace(SIGTERM=signal.SIGTERM, SIGINT=signal.SIGINT,
                                                           signal=Mock()))
    monkeypatch.setattr(watchdog, "time", SimpleNamespace(
        monotonic=Mock(side_effect=[0, 0, 2, 4, 6, 8]), sleep=Mock(),
        time=time.time, strftime=time.strftime, gmtime=time.gmtime,
    ))
    monkeypatch.setattr(watchdog, "_read_gpu_metrics", lambda: {"util_pct": None, "power_w": None})
    monkeypatch.setattr(watchdog, "_read_net_bytes", lambda: 0)
    assert watchdog.main() == 0
    assert upstream.open.call_count == 5
    result = json.loads(status.read_text())
    assert result["trigger_reason"].startswith("idle_timeout")
    assert result["uptime_seconds"] == 8 and result["idle_seconds"] == 4
