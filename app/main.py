"""FastAPI control-plane entry point."""
from contextlib import AsyncExitStack, asynccontextmanager
import sys

from fastapi import FastAPI, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from app.api import (
    routes_auth, routes_chat, routes_control, routes_oauth, routes_orphans,
    routes_outputs, routes_presets, routes_proxy,
)
from app.core.config import ConfigError, Settings
from app.core.events import EventBus
from app.core.logging import configure_logging, redact
from app.core.oidc import OIDCClient
from app.db.database import Database
from app.db.repositories import Repositories
from app.middleware.auth_asgi import AuthMiddleware
from app.services.chat_service import ChatService
from app.services.colab_adapter import ColabAdapter, ColabError
from app.services.colab_oauth import ColabOAuth
from app.services.output_syncer import OutputSyncer
from app.services.preset_service import PresetService
from app.services.proxy_service import ProxyService
from app.services.rate_limiter import LoginLimiter
from app.services.session_manager import SessionManager
from app.services.tunnel_manager import TunnelManager
from app.services.watchdog_ctrl import WatchdogController



def create_app(settings: Settings | None = None):
    try:
        settings = settings or Settings.load()
    except (ConfigError, OSError) as exc:
        print(f"my-colab configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    redact.register(settings.password_hash, settings.session_secret.decode(errors="ignore"), settings.lms_private_key,
                    settings.oidc_client_secret,
                    *settings.tokens.values(), static=True)
    repo = Repositories(Database(settings.state_dir / "my_colab.db"))
    presets = PresetService(settings)
    bus = EventBus()

    @asynccontextmanager
    async def lifespan(app):
        state = app.state
        state.logs = configure_logging()
        adapter = ColabAdapter(settings)
        tunnel = TunnelManager(settings, adapter, bus)
        syncer = OutputSyncer(settings, repo, bus)
        manager = SessionManager(settings, repo, presets, adapter, tunnel, syncer, bus)
        state.adapter, state.syncer, state.manager = adapter, syncer, manager
        state.proxy = ProxyService(settings, manager)
        state.oauth = ColabOAuth(settings, adapter)
        state.chat = chat = ChatService(settings, repo, presets, manager)
        manager.slots["text"].pre_cleanup_hook = chat.abort_active
        watchdog = WatchdogController(manager, state.logs, chat_service=chat)
        async with AsyncExitStack() as cleanup:
            if state.oidc is not None:
                cleanup.push_async_callback(state.oidc.close)
            cleanup.push_async_callback(adapter.reload)
            cleanup.push_async_callback(state.proxy.close)
            cleanup.push_async_callback(manager.shutdown)
            cleanup.push_async_callback(watchdog.close)
            cleanup.push_async_callback(chat.close)
            cleanup.push_async_callback(chat.abort_active, reason="server_shutdown", timeout=3.0)
            await chat.startup()
            await manager.startup()
            watchdog.start()
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.settings, app.state.repo, app.state.presets = settings, repo, presets
    app.state.events, app.state.limiter = bus, LoginLimiter(settings)
    app.state.oidc_limiter = LoginLimiter(settings, window_seconds=900, per_ip_limit=20, global_limit=60)
    app.state.oidc = OIDCClient(settings) if settings.oidc_enabled else None
    app.add_middleware(AuthMiddleware, settings=settings, repositories=repo)

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, exc: RequestValidationError):
        fields = [{"loc": issue["loc"], "type": issue["type"]} for issue in exc.errors()]
        return JSONResponse({"error": "validation_error", "detail": fields}, 422)

    @app.exception_handler(ColabError)
    async def colab_error(_request: Request, exc: ColabError):
        status = exc.status if exc.status in {400, 404, 409, 412, 429, 503, 504} else 502
        return JSONResponse({"error": exc.code, "upstream_status": exc.status}, status)

    for module in (routes_auth, routes_control, routes_orphans, routes_presets, routes_outputs, routes_oauth, routes_chat):
        app.include_router(module.router)

    @app.get("/_colab")
    async def static_redirect():
        return RedirectResponse("/_colab/", 307)

    @app.websocket("/_colab")
    @app.websocket("/_colab/{path:path}")
    async def no_control_websocket(websocket: WebSocket):
        await websocket.close(code=1008)

    static = settings.root / "app" / "static"
    if static.is_dir() and (static / "index.html").is_file():
        app.mount("/_colab", StaticFiles(directory=static, html=True), name="control-static")
    else:
        @app.get("/_colab/")
        async def placeholder():
            return HTMLResponse('<!doctype html><html lang="en"><title>my-colab</title>'
                                '<body><p>my-colab control plane is running.</p></body></html>')

        if static.is_dir():
            app.mount("/_colab", StaticFiles(directory=static), name="control-static")
        else:
            @app.api_route("/_colab/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE",
                                                           "OPTIONS"], include_in_schema=False)
            async def missing_control_path(path: str):
                raise HTTPException(404, "not_found")
    app.include_router(routes_proxy.router)
    return app


def __getattr__(name):
    if name == "app":
        return create_app()
    raise AttributeError(name)
