from .comfyui import ComfyUIDriver
from .llama_cpp import LlamaCppDriver

DRIVERS = {driver.id: driver for driver in (ComfyUIDriver(), LlamaCppDriver())}
SLOTS = ("image", "text")
DRIVER_SLOT = {"comfyui": "image", "llama_cpp": "text"}
SLOT_DEFAULT_DRIVER = {"image": "comfyui", "text": "llama_cpp"}
SLOT_DEFAULT_PRESET = {"image": "pure-comfyui", "text": "qwen3-8b-abliterated"}
SLOT_PREFIX = {"image": "my-colab-img-", "text": "my-colab-txt-"}
