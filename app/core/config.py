"""Local control-plane settings and private file helpers."""
from __future__ import annotations

import os
import re
import secrets
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HIGH_MEM_SUPPORTED = frozenset({"CPU", "T4", "A100"})
SESSION_COOKIE = "my_colab_session"
OIDC_TX_COOKIE = "my_colab_oidc"
PROTECTED_COOKIES = frozenset({SESSION_COOKIE.encode(), OIDC_TX_COOKIE.encode()})
OIDC_PATH = "/_colab/api/auth/oidc"
OIDC_CALLBACK_PATH = f"{OIDC_PATH}/callback"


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


def config_values(root: Path = ROOT, *, env=None, env_file: Path | None = None):
    return dotenv(env_file or root / ".env") | dict(os.environ if env is None else env)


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
    password_hash: str | None = field(repr=False)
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
    local_auth_enabled: bool = True
    oidc_enabled: bool = False
    oidc_display_name: str = "SSO"
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = field(default=None, repr=False)
    oidc_redirect_uri: str | None = None
    oidc_internal_base_url: str | None = None
    oidc_use_proxy: bool = False
    oidc_allowed_emails: tuple[str, ...] = ()
    oidc_allowed_subjects: tuple[str, ...] = ()
    oidc_require_email_verified: bool = True
    oidc_scopes: tuple[str, ...] = ("openid", "profile", "email")
    oidc_http_timeout: int = 10
    oidc_clock_skew: int = 60

    @property
    def state_file(self):
        return self.state_dir / "colab_sessions.json"

    @property
    def ssh_key(self):
        return self.secrets_dir / "id_ed25519"

    @classmethod
    def load(cls, root: Path = ROOT, *, env=None, env_file: Path | None = None):
        return cls.from_values(root, config_values(root, env=env, env_file=env_file))

    @classmethod
    def from_values(cls, root, values):
        from .security import origin_tuple, parse_password_hash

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

        local_enabled = boolean("WEB_AUTH_LOCAL_ENABLED", True)
        oidc_enabled = boolean("OIDC_ENABLED", False)
        if not (local_enabled or oidc_enabled):
            raise ConfigError("At least one authentication method must be enabled (WEB_AUTH_LOCAL_ENABLED or OIDC_ENABLED)")
        password_hash = values.get("WEB_AUTH_PASSWORD_HASH") or None
        if local_enabled and not password_hash:
            hint = " or set WEB_AUTH_LOCAL_ENABLED=false" if oidc_enabled else ""
            raise ConfigError(f"WEB_AUTH_PASSWORD_HASH is required{hint}")
        if password_hash:
            try:
                parse_password_hash(password_hash)
            except ValueError:
                raise ConfigError("WEB_AUTH_PASSWORD_HASH is invalid") from None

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
        client_secret = values.get("OIDC_CLIENT_SECRET") or None
        oidc_config = _oidc_settings(values, origin, integer, boolean) if oidc_enabled else {}

        return cls(
            root=root, state_dir=state, secrets_dir=secrets_dir,
            outputs_dir=path("OUTPUTS_DIR", root / "outputs"),
            adc_path=path("COLAB_ADC_PATH", secrets_dir / "colab_adc.json"),
            password_hash=password_hash,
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
            local_auth_enabled=local_enabled, oidc_enabled=oidc_enabled,
            oidc_client_secret=client_secret,
            **oidc_config,
            session_secret=secret.encode() if secret else session_key(state / "session_secret.key"),
        )


def _oidc_settings(values, public_origin, integer, boolean):
    from .security import format_origin, is_loopback_host, oidc_origin, split_oidc_url

    display_name = values.get("OIDC_DISPLAY_NAME", "SSO")
    if (not display_name.strip() or len(display_name) > 48
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in display_name)):
        raise ConfigError("OIDC_DISPLAY_NAME must contain 1 to 48 printable characters")

    def url(name, value, *, require_https=True):
        try:
            return split_oidc_url(value, require_https=require_https)
        except ValueError:
            raise ConfigError(f"{name} must be a valid OIDC URL") from None

    issuer = values.get("OIDC_ISSUER", "").rstrip("/")
    url("OIDC_ISSUER", issuer)

    for field_name in ("OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"):
        value = values.get(field_name, "")
        if not value.strip() or not re.fullmatch(r"[ -~]{1,4096}", value):
            raise ConfigError(f"{field_name} is required and must contain printable ASCII")

    canonical_origin = public = None
    if public_origin:
        public = oidc_origin(url("PUBLIC_ORIGIN", public_origin, require_https=False))
        canonical_origin = format_origin(*public)
    redirect_uri = values.get("OIDC_REDIRECT_URI")
    if not redirect_uri:
        if canonical_origin is None:
            raise ConfigError("OIDC_REDIRECT_URI or PUBLIC_ORIGIN is required with OIDC enabled")
        redirect_uri = canonical_origin + OIDC_CALLBACK_PATH
    parsed = url("OIDC_REDIRECT_URI", redirect_uri, require_https=True)
    if parsed.path != OIDC_CALLBACK_PATH or public and oidc_origin(parsed) != public:
        raise ConfigError("OIDC_REDIRECT_URI must use the public origin and the OIDC callback path")

    use_proxy = boolean("OIDC_USE_PROXY", False)
    internal_base_url = values.get("OIDC_INTERNAL_BASE_URL") or None
    if internal_base_url:
        parsed = url("OIDC_INTERNAL_BASE_URL", internal_base_url)
        if parsed.path not in ("", "/"):
            raise ConfigError("OIDC_INTERNAL_BASE_URL must be an origin")
        if use_proxy and is_loopback_host(parsed.hostname):
            raise ConfigError("OIDC_USE_PROXY cannot be enabled with a loopback OIDC_INTERNAL_BASE_URL")
        internal_base_url = format_origin(*oidc_origin(parsed))

    def allowlist(name, pattern, *, lowercase=False):
        entries = {part.strip() for part in values.get(name, "").split(",") if part.strip()}
        if any("*" in entry or not re.fullmatch(pattern, entry) for entry in entries):
            raise ConfigError(f"{name} contains an invalid entry")
        return tuple(sorted({entry.lower() for entry in entries} if lowercase else entries))

    scopes = tuple(dict.fromkeys(values.get("OIDC_SCOPES", "openid profile email").split()))
    if "openid" not in scopes or any(not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", scope) for scope in scopes):
        raise ConfigError("OIDC_SCOPES must contain openid and use valid scope names")

    return dict(
        oidc_display_name=display_name, oidc_issuer=issuer,
        oidc_client_id=values["OIDC_CLIENT_ID"], oidc_redirect_uri=redirect_uri,
        oidc_internal_base_url=internal_base_url, oidc_use_proxy=use_proxy,
        oidc_allowed_emails=allowlist("OIDC_ALLOWED_EMAILS", r"[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+", lowercase=True),
        oidc_allowed_subjects=allowlist("OIDC_ALLOWED_SUBJECTS", r"[!-~]{1,255}"),
        oidc_require_email_verified=boolean("OIDC_REQUIRE_EMAIL_VERIFIED", True), oidc_scopes=scopes,
        oidc_http_timeout=integer("OIDC_HTTP_TIMEOUT_SECONDS", 10, 2, 30),
        oidc_clock_skew=integer("OIDC_CLOCK_SKEW_SECONDS", 60, 0, 300),
    )
