"""Schemas for built-in and locally maintained workload presets."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from worker.bootstrap_comfyui import COMFY_ARGS, download_host, git_ref, github_repo, model_path

from worker.bootstrap_llama import LLAMA_EXTRA_ARGS, llama_model_path, primary_model_path

DriverName = Literal["comfyui", "llama_cpp"]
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
        try:
            model_path(value)
        except ValueError:
            llama_model_path(value)
        return value


class LlamaSampling(StrictModel):
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    top_p: float | None = Field(default=None, gt=0.0, le=1.0, allow_inf_nan=False)
    top_k: int | None = Field(default=None, ge=0, le=500)
    min_p: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    repeat_penalty: float | None = Field(default=None, ge=0.5, le=2.0, allow_inf_nan=False)
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0, allow_inf_nan=False)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, ge=1, le=131072)
    stop: list[Annotated[str, Field(min_length=1, max_length=128)]] | None = Field(default=None, max_length=8)


class LlamaConfig(StrictModel):
    ctx_size: int = Field(default=16384, ge=512, le=131072)
    n_gpu_layers: int = Field(default=-1, ge=-1, le=999)
    parallel: int = Field(default=1, ge=1, le=4)
    batch_size: int | None = Field(default=None, ge=32, le=16384)
    ubatch_size: int | None = Field(default=None, ge=32, le=8192)
    flash_attn: Literal["on", "off", "auto"] = "on"
    cache_type_k: Literal["f16", "q8_0", "q4_0", "bf16"] = "q8_0"
    cache_type_v: Literal["f16", "q8_0", "q4_0", "bf16"] = "q8_0"
    fit: Literal["on", "off"] = "on"
    jinja: bool = True
    reasoning_format: Literal["deepseek", "deepseek-legacy", "auto", "none"] = "deepseek"
    enable_thinking: bool | None = None
    reasoning_budget: int | None = Field(default=None, ge=-1, le=65536)
    primary_model: str | None = Field(default=None, max_length=512)
    chat_template: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    system_prompt: str = Field(default="", max_length=32768)
    default_sampling: LlamaSampling = Field(default_factory=LlamaSampling)
    extra_llama_args: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("extra_llama_args")
    @classmethod
    def validate_args(cls, values):
        if set(values) - LLAMA_EXTRA_ARGS or len(set(values)) != len(values):
            raise ValueError("unsupported or duplicate llama argument")
        return values


class Preset(StrictModel):
    id: ID
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    driver: DriverName = "comfyui"
    gpu_candidates: list[GPU] = Field(default_factory=lambda: ["T4"], min_length=1, max_length=6)
    high_mem: bool = False
    idle_seconds: int | None = Field(default=None, ge=1, le=86400)
    ttl_seconds: int | None = Field(default=None, ge=1, le=86400)
    requires_tokens: list[TokenName] = Field(default_factory=list, max_length=2)
    custom_nodes: list[CustomNode] = Field(default_factory=list, max_length=32)
    models: list[ModelDownload] = Field(default_factory=list, max_length=80)
    extra_comfy_args: list[str] = Field(default_factory=list, max_length=32)

    llama: LlamaConfig | None = None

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

    @model_validator(mode="after")
    def validate_driver(self):
        if self.driver == "comfyui":
            if self.llama is not None:
                raise ValueError("ComfyUI presets cannot configure llama-server")
            for model in self.models:
                model_path(model.path)
        else:
            if self.custom_nodes or self.extra_comfy_args:
                raise ValueError("llama presets cannot configure ComfyUI")
            if self.llama is None:
                self.llama = LlamaConfig()
            primary = primary_model_path([model.path for model in self.models], self.llama.primary_model)
            self.llama = self.llama.model_copy(update={"primary_model": primary})
        return self
