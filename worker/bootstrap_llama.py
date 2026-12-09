#!/usr/bin/env python3
"""Install a pinned llama-server release and start it on VM loopback."""
from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

if __package__:
    from . import bootstrap_comfyui as common
else:
    import bootstrap_comfyui as common

ROOT = Path("/content/.my_colab/llama")
LLAMA_LOG = Path("/tmp/llama_server.log")
LLAMA_PORT = 8190
DISK_RESERVE = 512 * 1024**2
LLAMA_EXTRA_ARGS = frozenset({
    "--mlock", "--no-mmap", "--no-kv-offload", "--cont-batching",
    "--no-cont-batching", "--no-warmup", "--metrics", "--no-webui",
})
SHARD = re.compile(r"(.+)-(\d{5})-of-(\d{5})\.gguf", re.I)
TEMPLATE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ALIAS = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RELEASES = {
    "ggml_cuda13": {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13075/llama-b13075-bin-ubuntu-cuda-13.5-x64.tar.gz",
        "size_bytes": 234214903,
        "sha256": "97f568793b49ac4571368f8852b3712f2d52cdab4101356c176f9b7ee6c20f04",
    },
    "ggml_cuda": {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13075/llama-b13075-bin-ubuntu-cuda-12.8-x64.tar.gz",
        "size_bytes": 230500860,
        "sha256": "b2515b93326a77e1daa32f5b9e46e917021713f3702740680bdaaaa2b22a33bf",
    },
    "aidock_cuda": {
        "url": "https://github.com/ai-dock/llama.cpp-cuda/releases/download/v1.1.1/llama.cpp-v1.1.1-cuda-12.8-amd64.tar.gz",
        "size_bytes": 207671631,
        "sha256": "856a7ca670648fc7b7b2aa8d8b9afc1f4ffda3e27d68f98f2abb7b5cf27d6b30",
    },
    "ggml_cpu": {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b13075/llama-b13075-bin-ubuntu-x64.tar.gz",
        "size_bytes": 23834476,
        "sha256": "81aaad80f1b35cf663582b840f83307741b55333028e559b76eea22f30657a71",
    },
}


def llama_model_path(value: str) -> tuple[str, ...]:
    parts = tuple(value.split("/"))
    if (
        not 2 <= len(parts) <= 4 or len(value) > 512 or parts[0] != "gguf"
        or not parts[-1].lower().endswith(".gguf")
        or any(not common.PART.fullmatch(part) or part.endswith((".", " ")) for part in parts)
    ):
        raise ValueError("invalid GGUF model path")
    return parts


def primary_model_path(paths, primary=None):
    parts = [llama_model_path(path) for path in paths]
    if not 1 <= len(parts) <= 32 or len(set(parts)) != len(parts):
        raise ValueError("expected 1 to 32 distinct GGUF paths")
    if primary is not None and primary not in paths:
        raise ValueError("primary_model must be a downloaded GGUF path")
    shards = [SHARD.fullmatch(path[-1]) for path in parts]
    if len(parts) == 1 and not shards[0]:
        return paths[0]
    if len({path[:-1] for path in parts}) != 1:
        raise ValueError("GGUF files must share a parent directory")
    if any(shards):
        if not all(shards):
            raise ValueError("GGUF shards must belong to the same model")
        stem, _, total = shards[0].groups()
        valid = all(match[1] == stem and match[3] == total for match in shards)
        numbers = sorted(int(match[2]) for match in shards)
        if not valid or int(total) != len(parts) or numbers != list(range(1, len(parts) + 1)):
            raise ValueError("GGUF shards must be complete and consecutive")
        if primary is not None:
            return primary
        return next(path for path, match in zip(paths, shards) if match[2] == "00001")
    if primary is None:
        raise ValueError("primary_model is required for multiple GGUF files")
    return primary


def detect_glibc() -> tuple[int, int]:
    try:
        version = os.confstr("CS_GNU_LIBC_VERSION")
    except (AttributeError, OSError, ValueError):
        version = None
    if not version:
        libc, version = platform.libc_ver()
        if libc != "glibc":
            return (0, 0)
    match = re.search(r"(\d+)\.(\d+)", version)
    return (int(match[1]), int(match[2])) if match else (0, 0)


def _host_library_dirs() -> list[Path]:
    local = Path("/usr/local")
    directories = []
    for packages in ("dist-packages", "site-packages"):
        for library in ("cu13", "cublas", "cuda_runtime", "nccl", "cudnn"):
            directories.extend(sorted(local.glob(f"lib/python3.*/{packages}/nvidia/{library}/lib")))
    return directories + [
        local / "cuda/lib64",
        local / "cuda/targets/x86_64-linux/lib",
        *sorted(local.glob("cuda-13*/lib64")),
        *sorted(local.glob("cuda-12*/lib64")),
        Path("/usr/lib/x86_64-linux-gnu"),
        Path("/lib/x86_64-linux-gnu"),
    ]


def detect_cuda_major() -> int | None:
    directories = _host_library_dirs()
    for major in (13, 12):
        if any((path / f"libcudart.so.{major}").is_file() for path in directories):
            return major
    return None


def release_candidates(cpu: bool) -> tuple[str, ...]:
    version = detect_glibc()
    if version < (2, 34):
        raise RuntimeError("unsupported glibc version")
    if version < (2, 38):
        return ("aidock_cuda",)
    if cpu:
        return ("ggml_cpu", "aidock_cuda")
    if detect_cuda_major() == 12:
        return ("ggml_cuda", "ggml_cuda13", "aidock_cuda")
    return ("ggml_cuda13", "ggml_cuda", "aidock_cuda")


def _archive_path(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("unsafe tar path")
    return path


def _inside(path, root):
    path = path.resolve()
    if root not in path.parents:
        raise ValueError("tar link escapes the installation")
    return path


def _publish_install(staging, dest):
    try:
        os.replace(staging, dest)
    except OSError as exc:
        if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY} or dest.is_symlink() or not dest.is_dir():
            raise
        # Linux cannot replace a populated directory with rename. Exchange the
        # paths atomically and let the staging context remove the old contents.
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        at_fdcwd, rename_exchange = -100, 2
        if rename(at_fdcwd, os.fsencode(staging), at_fdcwd, os.fsencode(dest), rename_exchange):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(dest)) from exc


def safe_extract_tar(archive, dest):
    """Publish a validated archive without exposing a partial installation."""
    dest = Path(dest)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".llama-extract-") as staging_root:
        staging = Path(staging_root).resolve() / "install"
        staging.mkdir(mode=0o700)
        size = 0
        directories = {}
        symlinks = []
        with tarfile.open(archive, "r:*") as source:
            for count, member in enumerate(source, 1):
                size += member.size
                if count > 1000 or member.size < 0 or size > 2 * 1024**3:
                    raise ValueError("tar extraction limits exceeded")
                relative = _archive_path(member.name)
                if not relative.parts and member.isdir():
                    continue
                target = staging / relative
                if target.parent.resolve() != target.parent or not relative.parts:
                    raise ValueError("unsafe tar parent")
                target.parent.mkdir(parents=True, exist_ok=True)
                if member.isdir():
                    if target.is_symlink():
                        raise ValueError("tar directory is a symlink")
                    target.mkdir(exist_ok=True)
                    directories[target] = member.mode & 0o777
                elif member.isreg():
                    with source.extractfile(member) as contents, target.open("xb") as output:
                        shutil.copyfileobj(contents, output)
                    target.chmod(member.mode & 0o777)
                elif member.issym():
                    if PurePosixPath(member.linkname).is_absolute():
                        raise ValueError("absolute tar symlink")
                    _inside(target.parent / member.linkname, staging)
                    target.symlink_to(member.linkname)
                    symlinks.append(target)
                elif member.islnk():
                    linked = staging / _archive_path(member.linkname)
                    if _inside(linked, staging) != linked or not stat.S_ISREG(linked.lstat().st_mode):
                        raise ValueError("tar hard link must target an existing regular file")
                    os.link(linked, target)
                else:
                    raise ValueError("unsupported tar member type")
        for link in symlinks:
            _inside(link, staging)
        for path, mode in sorted(directories.items(), key=lambda item: len(item[0].parts), reverse=True):
            path.chmod(mode)
        _publish_install(staging, dest)


def library_path(binary, install_dir):
    directories = [binary.parent, install_dir / "lib", *_host_library_dirs()]
    return os.pathsep.join(dict.fromkeys(str(path) for path in directories if path.is_dir()))


def _file_stat(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("download destination must be an unlinked regular file")
    return info


def _valid_download(path, model):
    info = _file_stat(path)
    size, checksum = model.get("size_bytes"), model.get("sha256")
    return bool(info and info.st_size and (size is None or info.st_size == size)
                and (checksum is None or common.file_hash(path) == checksum.lower()))


def _download(path, model, tokens, update):
    if not _valid_download(path, model):
        partial = path.with_name(path.name + ".part")
        info = _file_stat(partial)
        if info and model.get("size_bytes") and info.st_size >= model["size_bytes"]:
            if _valid_download(partial, model):
                os.replace(partial, path)
                return path.stat().st_size
            partial.unlink()
        partial.touch(mode=0o600, exist_ok=True)
        common.run_download(model["url"], partial, tokens, update, model.get("size_bytes"))
        if not _valid_download(partial, model):
            partial.unlink(missing_ok=True)
            raise RuntimeError("download size or SHA256 mismatch")
        os.replace(partial, path)
    return path.stat().st_size


def _directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if path.resolve() != path or not path.is_dir():
        raise ValueError("invalid llama installation directory")
    return path


def _model_dest(value):
    parts = llama_model_path(value)
    parent = ROOT
    for part in parts[:-1]:
        parent = _directory(parent / part)
    return parent / parts[-1]


def _validate_model(model):
    common.download_host(model["url"])
    llama_model_path(model["path"])
    size, digest = model.get("size_bytes"), model.get("sha256")
    if size is not None and (type(size) is not int or not 0 < size <= 2**50):
        raise ValueError("invalid GGUF size")
    if digest is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("invalid GGUF checksum")


def server_args(manifest, model):
    alias = manifest["alias"]
    if not ALIAS.fullmatch(alias):
        raise ValueError("invalid model alias")
    args = ["--host", "127.0.0.1", "--port", str(LLAMA_PORT), "-m", str(model), "--alias", alias]
    for key, flag, low, high in (
        ("ctx_size", "-c", 512, 131072), ("n_gpu_layers", "-ngl", -1, 999),
        ("parallel", "-np", 1, 4), ("batch_size", "-b", 32, 16384),
        ("ubatch_size", "-ub", 32, 8192), ("reasoning_budget", "--reasoning-budget", -1, 65536),
    ):
        value = manifest[key] if key in {"ctx_size", "n_gpu_layers", "parallel"} else manifest.get(key)
        if value is None and key not in {"ctx_size", "n_gpu_layers", "parallel"}:
            continue
        if type(value) is not int or not low <= value <= high:
            raise ValueError("invalid numeric llama argument")
        args += [flag, str(999 if key == "n_gpu_layers" and value == -1 else value)]
    for key, flag, choices in (
        ("flash_attn", "-fa", {"on", "off", "auto"}),
        ("cache_type_k", "-ctk", {"f16", "q8_0", "q4_0", "bf16"}),
        ("cache_type_v", "-ctv", {"f16", "q8_0", "q4_0", "bf16"}),
        ("fit", "--fit", {"on", "off"}),
        ("reasoning_format", "--reasoning-format", {"deepseek", "deepseek-legacy", "auto", "none"}),
    ):
        value = manifest[key]
        if value not in choices:
            raise ValueError("invalid llama argument")
        # llama.cpp rejects quantized V caches with Flash Attention disabled.
        if key == "cache_type_v" and manifest["flash_attn"] == "off" and value in {"q4_0", "q8_0"}:
            value = "f16"
        args += [flag, value]
    template = manifest.get("chat_template")
    if template is not None:
        if not TEMPLATE.fullmatch(template):
            raise ValueError("invalid llama chat template")
        args += ["--chat-template", template]
    jinja = manifest.get("jinja", True)
    if not isinstance(jinja, bool):
        raise ValueError("invalid jinja setting")
    args.append("--jinja" if jinja else "--no-jinja")
    extra = manifest.get("extra_llama_args", [])
    if (not isinstance(extra, list) or len(extra) > 16
            or any(not isinstance(arg, str) or arg not in LLAMA_EXTRA_ARGS for arg in extra)
            or len(set(extra)) != len(extra)):
        raise ValueError("invalid extra llama argument")
    # Keep the error threshold below the request diagnostics in b13075.
    args += ["-lv", "1"]
    return args + list(dict.fromkeys(("--slots", "--metrics", "--no-webui", *extra)))


def _startup_error_summary(log_start: int) -> str:
    try:
        with LLAMA_LOG.open("rb") as log:
            end = log.seek(0, os.SEEK_END)
            start = max(log_start, end - 8192)
            log.seek(start)
            tail = log.read(8192)
    except OSError:
        return ""
    if start > log_start:
        # A partial line could start inside a credential.
        tail = tail.partition(b"\n")[2]
    lines = tail.rstrip().splitlines()
    if not lines:
        return ""
    line = lines[-1].decode(errors="replace")
    line = "".join(char if char.isprintable() else " " for char in line).strip()
    line = re.sub(r"(?i)(\b(?:authorization|(?:set-)?cookie)\s*:)\s*.*", r"\1 [redacted]", line)
    line = re.sub(r"""(?i)\b(?:https?://[^\s"']+|bearer\s+[^\s"',;]+)""", "[redacted]", line)
    line = re.sub(
        r"""(?i)(\b(?:[\w-]*token|api[-_]?key|client_secret|password)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;}]+)""",
        r"\1[redacted]", line,
    )
    return common.HF_QUERY_TOKEN.sub("[redacted]", line)[:200]


class Bootstrap:
    def __init__(self, job_id, manifest, tokens):
        self.manifest = manifest
        self.tokens = tokens
        self.process = None
        self.launching = False
        self.cancel_requested = False
        self.status = {
            "job_id": job_id, "state": "running", "step": "install_llama",
            "step_index": 0, "steps_total": 3 + len(manifest.get("models", [])),
            "downloads": [], "exit_code": None, "error": None,
        }

    def write(self):
        common.atomic_write(common.STATUS, json.dumps(self.status))

    def step(self, step, phase=None):
        if phase:
            common.atomic_write(common.PHASE, phase)
        self.status.update(step=step, step_index=self.status["step_index"] + 1)
        self.write()
        print(step, flush=True)

    def install(self, workspace, cpu):
        for release in release_candidates(cpu):
            install_dir = workspace / release
            archive = workspace / f"{release}.tar.gz"
            try:
                _download(archive, RELEASES[release], {}, lambda *_: None)
                safe_extract_tar(archive, install_dir)
                binaries = [path for path in install_dir.rglob("llama-server") if path.is_file()]
                if len(binaries) != 1:
                    raise RuntimeError("release does not contain one llama-server binary")
                binary = binaries[0]
                env = common.clean_env() | {"LD_LIBRARY_PATH": library_path(binary, install_dir)}
                if cpu and release == "aidock_cuda":
                    env["CUDA_VISIBLE_DEVICES"] = ""
                smoke = subprocess.run([str(binary), "--version"], env=env, timeout=20,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                if smoke.returncode:
                    missing = re.search(rb"error while loading shared libraries: ([a-zA-Z0-9_.+-]{1,128}):", smoke.stderr)
                    if missing:
                        print(f"{release} could not load {missing[1].decode('ascii')}", flush=True)
                    elif b"error while loading shared libraries:" not in smoke.stderr:
                        for line in smoke.stderr.splitlines():
                            diagnostic = re.sub(rb"[^\x20-\x7e]", b"", line).strip()[:200]
                            if diagnostic:
                                print(f"{release} smoke test failed: {diagnostic.decode('ascii')}", flush=True)
                                break
                    smoke.check_returncode()
                return binary, env
            except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as exc:
                if isinstance(exc, InterruptedError):
                    raise
                print(f"{release} installation failed ({type(exc).__name__})", flush=True)
                shutil.rmtree(install_dir, ignore_errors=True)
            finally:
                archive.unlink(missing_ok=True)
                archive.with_name(archive.name + ".part").unlink(missing_ok=True)
        raise RuntimeError("no compatible llama-server release passed the smoke test")

    def download_models(self, models):
        destinations = {}
        needed = 0
        for model in models:
            _validate_model(model)
            path = _model_dest(model["path"])
            destinations[model["path"]] = path
            part = path.with_name(path.name + ".part")
            partial = _file_stat(part)
            expected = model.get("size_bytes")
            if expected is not None and not _valid_download(path, model):
                if partial and (partial.st_size < expected or _valid_download(part, model)):
                    needed += expected - partial.st_size
                else:
                    needed += expected
        if shutil.disk_usage(ROOT).free < needed + DISK_RESERVE:
            raise RuntimeError("insufficient free disk space for GGUF models")
        common.atomic_write(common.PHASE, "DOWNLOADING")
        try:
            for model in models:
                self.step(f"download:{model['path']}")
                expected = model.get("size_bytes")
                entry = {"path": model["path"], "state": "downloading", "total_bytes": expected,
                         "bytes_downloaded": 0, "speed_bps": 0, "percent": None}
                self.status["downloads"].append(entry)

                def update(size, speed, total):
                    if shutil.disk_usage(ROOT).free < DISK_RESERVE:
                        raise RuntimeError("insufficient free disk space for GGUF models")
                    entry.update(bytes_downloaded=size, total_bytes=total, speed_bps=round(speed),
                                 percent=round(min(100, size * 100 / total), 1) if total else None)
                    self.write()

                try:
                    size = _download(destinations[model["path"]], model, self.tokens, update)
                except Exception:
                    entry["state"] = "error"
                    raise
                entry["state"] = "done"
                update(size, 0, size)
        finally:
            self.tokens.clear()
        return destinations

    def run(self):
        models = self.manifest["models"]
        primary = primary_model_path([model["path"] for model in models], self.manifest.get("primary_model"))
        # The split loader takes the first file even when a preset selects another shard.
        shard = SHARD.fullmatch(Path(primary).name)
        if shard and shard[2] != "00001":
            primary = primary_model_path([model["path"] for model in models])
        args = server_args(self.manifest, ROOT / primary)
        _directory(ROOT)
        self.step("install_llama", "BOOTSTRAPPING")
        workspace = Path(tempfile.mkdtemp(dir=ROOT, prefix="run-"))
        try:
            binary, env = self.install(workspace, self.manifest["n_gpu_layers"] == 0)
            self.download_models(models)
            self.step("start_llama", "STARTING")
            with LLAMA_LOG.open("ab") as log:
                log_start = log.tell()
                self.launching = True
                try:
                    self.process = subprocess.Popen([str(binary), *args], shell=False, start_new_session=True,
                                                    env=env, cwd=binary.parent, stdin=subprocess.DEVNULL,
                                                    stdout=log, stderr=subprocess.STDOUT)
                finally:
                    self.launching = False
                if self.cancel_requested:
                    raise InterruptedError("bootstrap cancelled")
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    message = "llama-server exited during startup"
                    if summary := _startup_error_summary(log_start):
                        message += f": {summary}"
                    raise RuntimeError(message)
                try:
                    with common.DIRECT.open(f"http://127.0.0.1:{LLAMA_PORT}/health", timeout=2) as response:
                        if response.status == 200:
                            self.step("ready", "READY")
                            self.status.update(state="succeeded", exit_code=0)
                            self.write()
                            return
                except InterruptedError:
                    raise
                except OSError:
                    pass
                time.sleep(1)
            raise RuntimeError("llama-server startup timed out")
        except BaseException:
            self.stop()
            shutil.rmtree(workspace, ignore_errors=True)
            raise
        finally:
            self.tokens.clear()

    def cancel(self, _signum, _frame):
        if not self.cancel_requested:
            self.cancel_requested = True
            if not self.launching:
                raise InterruptedError("bootstrap cancelled")

    def stop(self):
        if self.process is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                # A descendant may still be running after the group leader exits.
                os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()


def main():
    with sys.stdin as pipe:
        payload = json.load(pipe)
    bootstrap = Bootstrap(payload["job_id"], payload["manifest"], payload["tokens"])

    signal.signal(signal.SIGTERM, bootstrap.cancel)
    try:
        bootstrap.run()
    except (Exception, KeyboardInterrupt) as exc:
        cancelled = isinstance(exc, (InterruptedError, KeyboardInterrupt))
        message = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        bootstrap.status.update(state="cancelled" if cancelled else "error", exit_code=1, error=message)
        common.atomic_write(common.PHASE, "ERROR")
        bootstrap.write()
        print(message, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
