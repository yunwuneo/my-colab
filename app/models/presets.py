"""Schemas for built-in and locally maintained workload presets."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from worker.bootstrap_comfyui import COMFY_ARGS, download_host, git_ref, github_repo, model_path

GPU = Literal["T4", "L4", "G4", "A100", "H100", "CPU"]
TokenName = Literal["HF_TOKEN", "CIVITAI_TOKEN"]
ID = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
SessionName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CustomNode(StrictModel):
    repo: str = Field(max_length=256)
    ref: str | None = None

    _repo = field_validator("repo")(github_repo)

    @field_validator("ref")
    @classmethod
    def validate_ref(cls, value):
        return git_ref(value) if value is not None else value


class ModelDownload(StrictModel):
    url: str = Field(max_length=4096)
    path: str = Field(max_length=512)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    size_bytes: int | None = Field(default=None, gt=0, le=2**50)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        download_host(value)
        return value

    @field_validator("path")
    @classmethod
    def validate_path(cls, value):
        model_path(value)
        return value


class Preset(StrictModel):
    id: ID
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    driver: Literal["comfyui"] = "comfyui"
    gpu_candidates: list[GPU] = Field(default_factory=lambda: ["T4"], min_length=1, max_length=6)
    high_mem: bool = False
    idle_seconds: int | None = Field(default=None, ge=1, le=86400)
    ttl_seconds: int | None = Field(default=None, ge=1, le=86400)
    requires_tokens: list[TokenName] = Field(default_factory=list, max_length=2)
    custom_nodes: list[CustomNode] = Field(default_factory=list, max_length=32)
    models: list[ModelDownload] = Field(default_factory=list, max_length=80)
    extra_comfy_args: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("extra_comfy_args")
    @classmethod
    def validate_args(cls, values):
        if any(value not in COMFY_ARGS for value in values):
            raise ValueError("unsupported ComfyUI argument")
        return values

    @model_validator(mode="after")
    def unique_entries(self):
        groups = (self.gpu_candidates, self.requires_tokens, self.extra_comfy_args,
                  [item.path for item in self.models],
                  [node.repo.rsplit("/", 1)[1].removesuffix(".git").lower() for node in self.custom_nodes])
        if any(len(set(group)) != len(group) for group in groups):
            raise ValueError("duplicate preset entries")
        return self
