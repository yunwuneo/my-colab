"""REST request and lifecycle schemas."""
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field

from .presets import GPU, ID, SessionName, StrictModel

LogStream = Literal["bootstrap", "comfyui", "watchdog", "control"]


class LifecycleState(StrEnum):
    IDLE = "IDLE"
    ALLOCATING = "ALLOCATING"
    BOOTSTRAPPING = "BOOTSTRAPPING"
    DOWNLOADING = "DOWNLOADING"
    STARTING = "STARTING"
    READY = "READY"
    BUSY = "BUSY"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


class TunnelState(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"


class AuthState(StrEnum):
    OK = "OK"
    MISSING = "MISSING"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


class Login(StrictModel):
    password: str = Field(min_length=1, max_length=1024, repr=False)
    username: str | None = Field(default=None, max_length=128)


class StartOverrides(StrictModel):
    gpu_candidates: list[GPU] | None = Field(default=None, min_length=1, max_length=6)
    gpu: GPU | None = None
    high_mem: bool | None = None
    idle_seconds: int | None = Field(default=None, ge=1, le=86400)
    ttl_seconds: int | None = Field(default=None, ge=1, le=86400)


class StartRequest(StartOverrides):
    preset_id: ID
    name: SessionName | None = None
    overrides: StartOverrides | None = None


class StopRequest(StrictModel):
    force: bool = False
    flush_outputs: bool = True


class KeepaliveRequest(StrictModel):
    extend_seconds: int = Field(default=0, ge=0, le=86400)


class ReconnectRequest(StrictModel):
    force: bool = False


class OAuthFinish(StrictModel):
    flow_id: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=8192, repr=False)


class BatchDelete(StrictModel):
    ids: list[str] = Field(min_length=1, max_length=200)

    def artifact_ids(self):
        return list(dict.fromkeys(str(UUID(item)) for item in self.ids))
