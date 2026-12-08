import json
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from app.core.security import INLINE, safe_filename
from app.models.schemas import BatchDelete
from app.services.output_syncer import public_artifact

router = APIRouter(prefix="/_colab/api/outputs")


def get_row(state, artifact_id):
    row = state.repo.get_artifact(str(artifact_id))
    if row is None:
        raise HTTPException(404, "artifact_not_found")
    return row


@router.get("")
async def outputs(request: Request, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                  session_id: UUID | None = None, kind: Literal["image", "video", "audio"] | None = None,
                  q: str | None = Query(None, max_length=200)):
    items, total = request.app.state.repo.list_artifacts(
        limit=limit, offset=offset, session_id=str(session_id) if session_id else None, kind=kind, query=q,
    )
    return {"items": [public_artifact(row) for row in items], "total": total, "limit": limit, "offset": offset}


@router.post("/sync")
async def sync(request: Request):
    try:
        return await request.app.state.syncer.sync()
    except (httpx.HTTPError, RuntimeError, ValueError):
        raise HTTPException(503, "output_sync_unavailable") from None


def artifact_path(state, relative):
    try:
        return state.syncer.local_path(relative)
    except ValueError:
        raise HTTPException(404, "artifact_file_missing") from None


def remove(state, row):
    paths = [artifact_path(state, row[key]) for key in ("path", "metadata_path") if row[key]]
    for path in paths:
        path.unlink(missing_ok=True)
    state.repo.delete_artifact(row["id"])


@router.post("/batch-delete")
async def batch_delete(request: Request, payload: BatchDelete):
    try:
        ids = payload.artifact_ids()
    except ValueError:
        raise HTTPException(422, "invalid_artifact_id") from None
    state = request.app.state
    deleted, missing = [], []
    for artifact_id in ids:
        row = state.repo.get_artifact(artifact_id)
        if row is None:
            missing.append(artifact_id)
        else:
            remove(state, row)
            deleted.append(artifact_id)
    return {"deleted": deleted, "missing": missing}


@router.get("/{artifact_id}")
async def detail(artifact_id: UUID, request: Request):
    state = request.app.state
    row = get_row(state, artifact_id)
    metadata = None
    if row["metadata_path"]:
        try:
            metadata = json.loads(state.syncer.local_path(row["metadata_path"]).read_text())
        except (OSError, ValueError):
            pass
    return public_artifact(row) | {"metadata": metadata}


@router.delete("/{artifact_id}")
async def delete(artifact_id: UUID, request: Request):
    state = request.app.state
    remove(state, get_row(state, artifact_id))
    return {"ok": True, "id": str(artifact_id)}


@router.get("/{artifact_id}/file")
async def file(artifact_id: UUID, request: Request, download: bool = False):
    state = request.app.state
    row = get_row(state, artifact_id)
    path = artifact_path(state, row["path"])
    if not path.is_file():
        raise HTTPException(404, "artifact_file_missing")
    ext = Path(row["filename"]).suffix.lower().lstrip(".")
    media = INLINE.get(ext, "application/octet-stream")
    disposition = "inline" if ext in INLINE and not download else "attachment"
    etag = f'"{row["sha256"]}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-store"}
    if any(tag.strip().removeprefix("W/") in {etag, "*"} for tag in request.headers.get("if-none-match", "").split(",")):
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type=media, filename=safe_filename(row["filename"]),
                        content_disposition_type=disposition, headers=headers)
