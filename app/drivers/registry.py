from .comfyui import ComfyUIDriver

DRIVERS = {driver.id: driver for driver in (ComfyUIDriver(),)}
