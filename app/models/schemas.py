"""REST request and lifecycle schemas."""
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field

from .presets import GPU, ID, LlamaSampling, SessionName, StrictModel

SlotName = Literal["image", "text"]
LogStream = Literal["bootstrap", "comfyui", "llama", "watchdog", "control"]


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
    ctx_size: int | None = Field(default=None, ge=512, le=131072)


class StartRequest(StartOverrides):
    slot: SlotName | None = None
    preset_id: ID
    name: SessionName | None = None
    overrides: StartOverrides | None = None


class StopRequest(StrictModel):
    slot: SlotName | None = None
    force: bool = False
    flush_outputs: bool = True


class KeepaliveRequest(StrictModel):
    slot: SlotName | None = None
    extend_seconds: int = Field(default=0, ge=0, le=86400)


class ReconnectRequest(StrictModel):
    slot: SlotName | None = None
    force: bool = False


class ModelDownloadCreate(StrictModel):
    url: str = Field(min_length=1, max_length=4096, repr=False)
    path: str = Field(min_length=3, max_length=512)
    overwrite: bool = False
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    size_bytes: int | None = Field(default=None, gt=0, le=2**50)


class OAuthFinish(StrictModel):
    flow_id: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=8192, repr=False)


class BatchDelete(StrictModel):
    ids: list[str] = Field(min_length=1, max_length=200)

    def artifact_ids(self):
        return list(dict.fromkeys(str(UUID(item)) for item in self.ids))


class ChatConversationSettings(StrictModel):
    preset_id: ID | None = None
    system_prompt: str | None = Field(default=None, max_length=32768)
    sampling: LlamaSampling | None = None
    enable_thinking: bool | None = None


class ChatConversationCreate(ChatConversationSettings):
    title: str | None = Field(default=None, min_length=1, max_length=160)


class ChatConversationUpdate(ChatConversationCreate):
    title_locked: bool | None = None
    pinned: bool | None = None
    archived: bool | None = None


class ChatGenerationSettings(ChatConversationSettings):
    system_prompt_override: str | None = Field(default=None, max_length=32768)


class ChatGenerateRequest(ChatGenerationSettings):
    content: str = Field(min_length=1, max_length=200_000)


class ChatEditRequest(ChatGenerateRequest):
    pass


class ChatRegenerateRequest(ChatGenerationSettings):
    pass
