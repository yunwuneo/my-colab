from .base import WorkloadDriver


class LlamaCppDriver(WorkloadDriver):
    id = "llama_cpp"
    slot = "text"
    runner = "llama_cpp"
    remote_service_port = 8190
    proxy_enabled = False
    health_path = "/health"
    log_stream = "llama"
    llama_slots_path = "/slots"
    default_idle_seconds = 480
    default_ttl_seconds = 7200

    def manifest(self, preset, gpu, ctx_size=None):
        config = preset.llama.model_dump(mode="json", exclude={"enable_thinking", "system_prompt", "default_sampling"})
        if ctx_size is not None:
            config["ctx_size"] = ctx_size
        if gpu == "CPU":
            config.update(n_gpu_layers=0, flash_attn="off", fit="off")
        return {"alias": preset.id, "models": [model.model_dump(mode="json", exclude_none=True) for model in preset.models],
                **config}
