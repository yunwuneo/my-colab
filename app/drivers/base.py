"""Workload-specific behavior used by the lifecycle manager."""
from abc import ABC, abstractmethod


class WorkloadDriver(ABC):
    id: str
    runner: str
    slot: str = "image"
    health_path: str | None = None
    log_stream: str | None = None
    llama_slots_path: str | None = None
    default_idle_seconds: int | None = None
    default_ttl_seconds: int | None = None
    remote_service_port: int | None = None
    proxy_enabled: bool = False
    supports_model_downloads: bool = False
    pre_stop_hook_name: str | None = None
    watch_log_paths: tuple[str, ...] = ()
    queue_path: str | None = None

    @abstractmethod
    def manifest(self, preset, gpu: str) -> dict:
        """Return the worker protocol manifest for a validated preset."""
