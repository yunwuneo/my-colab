"""Validated built-in and custom YAML preset storage."""
import yaml
from fastapi import HTTPException
from pydantic import TypeAdapter

from app.core.config import private_write
from app.drivers.registry import DRIVER_SLOT
from app.models.presets import Preset

LIST = TypeAdapter(list[Preset])


class PresetService:
    def __init__(self, settings):
        self.custom_path = settings.state_dir / "custom_presets.yaml"
        self.tokens = settings.tokens
        self.builtins = self.load(settings.root / "config" / "presets.yaml")
        self.custom = self.load(self.custom_path) if self.custom_path.exists() else {}
        if self.builtins.keys() & self.custom.keys():
            raise ValueError("custom presets collide with built-in IDs")

    @staticmethod
    def load(path):
        presets = LIST.validate_python(yaml.safe_load(path.read_text()))
        mapped = {preset.id: preset for preset in presets}
        if len(mapped) != len(presets):
            raise ValueError("duplicate preset ID")
        return mapped

    def get(self, preset_id):
        preset = self.builtins.get(preset_id) or self.custom.get(preset_id)
        if preset is None:
            raise HTTPException(404, "preset_not_found")
        return preset

    def describe(self, preset):
        return {
            **preset.model_dump(mode="json"),
            "slot": DRIVER_SLOT[preset.driver],
            "builtin": preset.id in self.builtins,
            "tokens_configured": {name: bool(self.tokens.get(name)) for name in preset.requires_tokens},
        }

    def list(self, *, driver=None, slot=None):
        return [
            self.describe(preset)
            for preset in (*self.builtins.values(), *self.custom.values())
            if (driver is None or preset.driver == driver) and (slot is None or DRIVER_SLOT[preset.driver] == slot)
        ]

    def set_custom(self, preset_id, preset=None, *, create=False):
        if preset_id in self.builtins:
            raise HTTPException(403, "builtin_preset_read_only")
        if create == (preset_id in self.custom):
            raise HTTPException(409 if create else 404, "preset_exists" if create else "preset_not_found")
        custom = self.custom.copy()
        if preset is None:
            del custom[preset_id]
        else:
            if preset_id != preset.id:
                raise HTTPException(422, "preset_id_mismatch")
            custom[preset_id] = preset
        data = [item.model_dump(mode="json", exclude_none=True) for item in custom.values()]
        private_write(self.custom_path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        self.custom = custom
