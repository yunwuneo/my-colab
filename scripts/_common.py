"""Shared helpers for Phase 0 Google Colab spike scripts."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, Sequence

ROOT_DIR = Path(__file__).resolve().parent.parent
VENV_BIN = ROOT_DIR / ".venv" / "bin"
COLAB_BIN = VENV_BIN / "colab"
SECRETS_DIR = ROOT_DIR / "secrets"
STATE_DIR = ROOT_DIR / "state"
DEFAULT_ADC_PATH = SECRETS_DIR / "colab_adc.json"
DEFAULT_STATE_PATH = STATE_DIR / "colab_sessions.json"
DEFAULT_SSH_KEY = SECRETS_DIR / "id_ed25519"
DEFAULT_SSH_PUBKEY = SECRETS_DIR / "id_ed25519.pub"
DEFAULT_ENV_PATH = ROOT_DIR / ".env"

SUPPORTED_GPUS = ("T4", "L4", "G4", "A100", "H100")


def load_dotenv(path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """Minimal .env reader (does not overwrite existing os.environ keys)."""
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            loaded[key] = value
            os.environ.setdefault(key, value)
    return loaded


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def write_private_file(path: Path, content: str) -> None:
    """Create or replace a file atomically with 0600 permissions."""
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def adc_path() -> Path:
    return Path(os.environ.get("COLAB_ADC_PATH", str(DEFAULT_ADC_PATH))).expanduser()


def ensure_auth_ready() -> Path:
    path = adc_path()
    if not path.is_file():
        print(
            f"[error] Missing Colab ADC token file: {path}\n"
            f"Run: {VENV_BIN / 'python'} {ROOT_DIR / 'scripts' / '00_auth_setup.py'}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return path


def colab_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_path())
    return env


def build_colab_cmd(
    args: Sequence[str],
    *,
    public_api: bool | None = None,
    state_path: Path = DEFAULT_STATE_PATH,
) -> list[str]:
    if not COLAB_BIN.is_file():
        print(
            f"[error] colab binary not found at {COLAB_BIN}. "
            "Install requirements-phase0.txt into .venv first.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    ensure_private_dir(state_path.parent)
    cmd = [
        str(COLAB_BIN),
        "--auth",
        "adc",
        "--config",
        str(state_path),
    ]
    if public_api is True:
        cmd.append("--public-api")
    elif public_api is False:
        cmd.append("--no-public-api")
    cmd.extend(args)
    return cmd


TRANSIENT_ERROR_MARKERS = (
    "UNEXPECTED_EOF_WHILE_READING",
    "SSLEOFError",
    "ProxyError",
    "Connection aborted",
    "RemoteDisconnected",
)


def run_colab(
    args: Sequence[str],
    *,
    input_text: str | None = None,
    capture: bool = False,
    check: bool = True,
    timeout: float | None = None,
    retries: int = 1,
    retry_delay: float = 2.0,
    public_api: bool | None = None,
    state_path: Path = DEFAULT_STATE_PATH,
) -> subprocess.CompletedProcess[str]:
    cmd = build_colab_cmd(args, public_api=public_api, state_path=state_path)
    attempt = 0
    while True:
        attempt += 1
        # When retries > 1 and capture is False, still capture stderr to detect
        # transient proxy/TLS EOF failures (e.g. mihomo resets) and echo it back.
        capture_err = (not capture) and retries > 1
        try:
            res = subprocess.run(
                cmd,
                input=input_text,
                text=True,
                capture_output=capture,
                stderr=subprocess.PIPE if capture_err else None,
                check=False,
                timeout=timeout,
                env=colab_env(),
            )
        except subprocess.TimeoutExpired:
            if attempt < retries:
                wait = retry_delay * attempt
                print(
                    f"[retry] Timed out ({timeout}s) on `colab {' '.join(args[:2])}` "
                    f"(attempt {attempt}/{retries}); retrying in {wait:.0f}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(wait)
                continue
            raise
        err_text = res.stderr or ""
        if res.returncode == 0:
            if capture_err and err_text:
                sys.stderr.write(err_text)
                sys.stderr.flush()
            return res
        is_transient = any(m in err_text for m in TRANSIENT_ERROR_MARKERS)
        if attempt < retries and is_transient:
            wait = retry_delay * attempt
            print(
                f"[retry] Transient TLS/proxy error on `colab {' '.join(args[:2])}` "
                f"(attempt {attempt}/{retries}); retrying in {wait:.0f}s...",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait)
            continue
        if capture_err and err_text:
            sys.stderr.write(err_text)
            sys.stderr.flush()
        if check:
            raise subprocess.CalledProcessError(
                res.returncode, cmd, output=res.stdout, stderr=res.stderr
            )
        return res


def ensure_ssh_key(key_path: Path = DEFAULT_SSH_KEY) -> Path:
    """Ensure a dedicated Ed25519 SSH keypair exists (Colab rejects RSA keys)."""
    ensure_private_dir(key_path.parent)
    pub_path = key_path.with_suffix(".pub")
    if key_path.is_file() and pub_path.is_file():
        return key_path
    subprocess.run(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "my-colab-cli",
            "-f",
            str(key_path),
        ],
        check=True,
    )
    os.chmod(key_path, 0o600)
    os.chmod(pub_path, 0o644)
    return key_path


def print_usage(label: str, *, public_api: bool | None = None) -> str:
    print(f"\n=== Compute Units ({label}) ===", flush=True)
    res = run_colab(
        ["usage"],
        capture=True,
        check=False,
        timeout=20,
        retries=2,
        public_api=public_api,
    )
    out = (res.stdout or "").strip()
    err = (res.stderr or "").strip()
    if out:
        print(out, flush=True)
    if err:
        print(err, file=sys.stderr, flush=True)
    return out


def format_cmd(argv: Sequence[str]) -> str:
    return shlex.join(argv)


@contextlib.contextmanager
def managed_session(
    session_name: str,
    *,
    gpu: str | None,
    high_mem: bool = False,
    reuse_existing: bool = False,
    keep: bool = False,
    public_api: bool | None = None,
    pre_stop_hook=None,
) -> Iterator[dict[str, float | str | bool]]:
    """Create a Colab session and GUARANTEE teardown on exit or SIGINT/SIGTERM."""
    info: dict[str, float | str | bool] = {
        "session": session_name,
        "gpu": gpu or "CPU",
        "created": False,
        "alloc_seconds": 0.0,
    }
    stopped = False

    def _cleanup(reason: str) -> None:
        nonlocal stopped
        if stopped:
            return
        stopped = True
        if keep:
            print(
                f"\n[warn] --keep set; leaving session '{session_name}' RUNNING "
                f"(it continues consuming Compute Units!).\n"
                f"Stop manually with:\n"
                f"  GOOGLE_APPLICATION_CREDENTIALS={adc_path()} "
                f"{COLAB_BIN} --auth adc --config {DEFAULT_STATE_PATH} "
                f"stop -s {session_name}",
                file=sys.stderr,
                flush=True,
            )
            return
        if not info["created"] and reuse_existing:
            print(
                f"\n[info] Reused existing session '{session_name}'; not stopping.",
                flush=True,
            )
            return
        if pre_stop_hook is not None:
            try:
                pre_stop_hook()
            except Exception as exc:
                print(f"[warn] pre_stop_hook failed: {exc}", file=sys.stderr, flush=True)
        print(f"\n[cleanup] Stopping session '{session_name}' ({reason})...", flush=True)
        res = run_colab(
            ["stop", "-s", session_name],
            capture=True,
            check=False,
            timeout=60,
            retries=3,
            public_api=public_api,
        )
        if res.stdout.strip():
            print(res.stdout.strip(), flush=True)
        if res.returncode != 0 and res.stderr.strip():
            print(res.stderr.strip(), file=sys.stderr, flush=True)

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_signal(signum, _frame):
        _cleanup(f"signal {signum}")
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        if not reuse_existing:
            args = ["new", "-s", session_name]
            if gpu:
                args.extend(["--gpu", gpu])
            if high_mem:
                args.append("--high-mem")
            print(
                f"[colab] Allocating session '{session_name}' "
                f"(hardware={gpu or 'CPU'}, high_mem={high_mem})...",
                flush=True,
            )
            t0 = time.monotonic()
            run_colab(args, check=True, timeout=120, retries=1, public_api=public_api)
            info["alloc_seconds"] = round(time.monotonic() - t0, 2)
            info["created"] = True
            print(
                f"[colab] Session '{session_name}' ready in {info['alloc_seconds']}s.",
                flush=True,
            )
        yield info
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        _cleanup("exit")
