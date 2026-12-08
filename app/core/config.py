"""Local control-plane settings and private file helpers."""
from __future__ import annotations

import os
import re
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HIGH_MEM_SUPPORTED = frozenset({"CPU", "T4", "A100"})
SESSION_COOKIE = "my_colab_session"


class ConfigError(ValueError):
    pass


def private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)


def private_write(path: Path, data: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def dotenv(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            key, sep, value = line.strip().partition("=")
            if not sep or key.startswith("#"):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip().removeprefix("export ")] = value
    return values


def session_key(path: Path) -> bytes:
    private_dir(path.parent)
    if not path.exists():
        temporary = path.with_name(f".session_secret.{secrets.token_hex(8)}")
        try:
            private_write(temporary, secrets.token_hex(32))
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    path.chmod(0o600)
    value = path.read_bytes().strip()
    if len(value) < 32:
        raise ConfigError("session_secret.key is invalid")
    return value


@dataclass(frozen=True)
class Settings:
    root: Path
    state_dir: Path
    secrets_dir: Path
    outputs_dir: Path
    adc_path: Path
    password_hash: str = field(repr=False)
    session_secret: bytes = field(repr=False)
    tokens: dict[str, str] = field(repr=False)
    username: str = "admin"
    cookie_secure: str = "auto"
    auth_ttl: int = 86400
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")
    public_origin: str | None = None
    idle_seconds: int = 600
    vm_idle_buffer_seconds: int = 90
    ttl_seconds: int = 10800
    proxy_max_upload_mb: int = 512
    auto_adopt: bool = True
    stop_on_shutdown: bool = False
    public_api: bool = False
    output_min_free_mb: int = 512
    output_max_file_mb: int = 2048
    lms_private_key: str | None = field(default=None, repr=False)

    @property
    def state_file(self):
        return self.state_dir / "colab_sessions.json"

    @property
    def ssh_key(self):
        return self.secrets_dir / "id_ed25519"

    @classmethod
    def load(cls, root: Path = ROOT, *, env=None, env_file: Path | None = None):
        from .security import parse_password_hash, origin_tuple

        values = dotenv(env_file or root / ".env") | dict(os.environ if env is None else env)
        password_hash = values.get("WEB_AUTH_PASSWORD_HASH", "")
        if not password_hash:
            raise ConfigError("WEB_AUTH_PASSWORD_HASH is required")
        try:
            parse_password_hash(password_hash)
        except ValueError as exc:
            raise ConfigError("WEB_AUTH_PASSWORD_HASH is invalid") from exc

        def path(name, default):
            result = Path(values.get(name) or default).expanduser()
            return result if result.is_absolute() else root / result

        def integer(name, default, minimum=1, maximum=2**31 - 1):
            try:
                value = int(values.get(name, default))
            except ValueError:
                raise ConfigError(f"{name} must be an integer") from None
            if not minimum <= value <= maximum:
                raise ConfigError(f"{name} is out of bounds")
            return value

        def boolean(name, default):
            raw = str(values.get(name, str(default))).lower()
            if raw not in {"true", "false", "yes", "no", "1", "0"}:
                raise ConfigError(f"{name} must be a boolean")
            return raw in {"true", "yes", "1"}

        state = path("STATE_DIR", root / "state")
        secrets_dir = path("SECRETS_DIR", root / "secrets")
        cookie_secure = values.get("COOKIE_SECURE", "auto").lower()
        origin = values.get("PUBLIC_ORIGIN") or None
        if cookie_secure not in {"auto", "true", "false"}:
            raise ConfigError("COOKIE_SECURE must be auto, true or false")
        if origin and not origin_tuple(origin):
            raise ConfigError("PUBLIC_ORIGIN must be an HTTP(S) origin")
        secret = values.get("SESSION_SECRET")
        if secret and len(secret.encode()) < 32:
            raise ConfigError("SESSION_SECRET must be at least 32 bytes")
        tokens = {}
        for name in ("HF_TOKEN", "CIVITAI_TOKEN"):
            token = values.get(name, "")
            if token:
                if not re.fullmatch(r"[!-~]{1,2048}", token) or '"' in token or "\\" in token:
                    raise ConfigError(f"{name} has an invalid format")
                tokens[name] = token
        return cls(
            root=root, state_dir=state, secrets_dir=secrets_dir,
            outputs_dir=path("OUTPUTS_DIR", root / "outputs"),
            adc_path=path("COLAB_ADC_PATH", secrets_dir / "colab_adc.json"),
            password_hash=password_hash, session_secret=secret.encode() if secret else session_key(state / "session_secret.key"),
            tokens=tokens,
            username=values.get("WEB_AUTH_USERNAME", "admin"), cookie_secure=cookie_secure,
            auth_ttl=integer("AUTH_SESSION_TTL_SECONDS", 86400),
            trusted_proxies=tuple(part.strip() for part in values.get("TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if part.strip()),
            public_origin=origin, idle_seconds=integer("IDLE_SECONDS", 600),
            vm_idle_buffer_seconds=integer("VM_IDLE_BUFFER_SECONDS", 90, 0),
            ttl_seconds=integer("HARD_TTL_SECONDS", 10800),
            proxy_max_upload_mb=integer("PROXY_MAX_UPLOAD_MB", 512),
            output_min_free_mb=integer("OUTPUT_MIN_FREE_MB", 512, 0),
            output_max_file_mb=integer("OUTPUT_MAX_FILE_MB", 2048),
            auto_adopt=boolean("AUTO_ADOPT_ON_RESTART", True),
            stop_on_shutdown=boolean("STOP_COLAB_ON_SERVICE_SHUTDOWN", False),
            public_api=boolean("COLAB_CLI_PUBLIC_API", False),
            lms_private_key=values.get("LMS_PRIVATE_KEY"),
        )
