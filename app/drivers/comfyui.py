from .base import WorkloadDriver


class ComfyUIDriver(WorkloadDriver):
    id = "comfyui"
    runner = "comfyui"
    slot = "image"
    health_path = "/system_stats"
    log_stream = "comfyui"
    remote_service_port = 8188
    proxy_enabled = True
    supports_model_downloads = True
    queue_path = "/queue"

    def manifest(self, preset, gpu):
        data = preset.model_dump(mode="json", include={"custom_nodes", "models", "extra_comfy_args"}, exclude_none=True)
        if gpu == "CPU" and "--cpu" not in data["extra_comfy_args"]:
            data["extra_comfy_args"].append("--cpu")
        return data
