from fastapi import APIRouter, Request

from app.models.schemas import AuthState, OAuthFinish
from app.services.colab_adapter import ColabError

router = APIRouter(prefix="/_colab/api")


@router.get("/colab-auth/status")
async def status(request: Request):
    state = request.app.state
    adc_present = state.adapter.credentials_status()
    whoami = None
    if adc_present:
        try:
            whoami = await state.adapter.whoami()
        except ColabError as exc:
            state.manager._auth_error(exc)
        else:
            state.manager.auth_state = AuthState.OK
    else:
        state.manager.auth_state = AuthState.MISSING
    return {"adc_present": adc_present, "auth_state": state.manager.auth_state, "whoami": whoami,
            "ssh_key_present": state.settings.ssh_key.with_suffix(".pub").is_file()}


@router.post("/colab-auth/start")
async def start(request: Request):
    return await request.app.state.oauth.start()


@router.post("/colab-auth/finish")
async def finish(request: Request, payload: OAuthFinish):
    state = request.app.state
    data = await state.oauth.finish(payload.flow_id, payload.code)
    state.manager.auth_state = AuthState.OK
    state.repo.audit("colab_oauth_finish")
    return data


@router.post("/system/ssh-key/ensure")
async def ensure_ssh_key(request: Request):
    return {"fingerprint": await request.app.state.adapter.ensure_ssh_key()}
