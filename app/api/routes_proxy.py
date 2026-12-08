from fastapi import APIRouter, Request, WebSocket

router = APIRouter()


@router.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                  include_in_schema=False)
async def proxy_http(path: str, request: Request):
    return await request.app.state.proxy.http(request)


@router.websocket("/{path:path}")
async def proxy_websocket(path: str, websocket: WebSocket):
    await websocket.app.state.proxy.websocket(websocket)
