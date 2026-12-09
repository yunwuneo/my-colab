from fastapi import APIRouter, Request

from app.models.presets import DriverName, Preset
from app.models.schemas import SlotName

router = APIRouter(prefix="/_colab/api/presets")


@router.get("")
async def list_presets(request: Request, driver: DriverName | None = None, slot: SlotName | None = None):
    return {"presets": request.app.state.presets.list(driver=driver, slot=slot)}


@router.post("", status_code=201)
async def create(payload: Preset, request: Request):
    service = request.app.state.presets
    service.set_custom(payload.id, payload, create=True)
    return service.describe(payload)


@router.put("/{preset_id}")
async def update(preset_id: str, payload: Preset, request: Request):
    service = request.app.state.presets
    service.set_custom(preset_id, payload)
    return service.describe(payload)


@router.delete("/{preset_id}")
async def delete(preset_id: str, request: Request):
    request.app.state.presets.set_custom(preset_id)
    return {"ok": True, "id": preset_id}
