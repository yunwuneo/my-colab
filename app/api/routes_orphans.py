from fastapi import APIRouter, Request

from app.models.schemas import SlotName

router = APIRouter(prefix="/_colab/api/orphans")


@router.get("")
async def list_orphans(request: Request, refresh: bool = False):
    manager = request.app.state.manager
    return {"orphans": await manager.scan_orphans() if refresh else manager.orphans}


@router.post("/{endpoint}/probe")
async def probe(endpoint: str, request: Request):
    return await request.app.state.manager.probe(endpoint)


@router.post("/{endpoint}/adopt", status_code=202)
async def adopt(endpoint: str, request: Request, slot: SlotName | None = None):
    return await request.app.state.manager.adopt(endpoint, slot=slot)


@router.post("/{endpoint}/destroy")
async def destroy(endpoint: str, request: Request):
    return await request.app.state.manager.destroy(endpoint)
