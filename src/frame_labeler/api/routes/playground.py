"""Isolated Model Playground HTTP API routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from frame_labeler.api.routes.system import is_disk_full, mark_enospc
from frame_labeler.playground.service import (
    DEFAULT_VIDEO_INTERVAL_SEC,
    DEFAULT_VIDEO_MAX_FRAMES,
    MAX_VIDEO_INTERVAL_SEC,
    MAX_VIDEO_MAX_FRAMES,
    MIN_VIDEO_INTERVAL_SEC,
    MIN_VIDEO_MAX_FRAMES,
    PlaygroundForbiddenError,
    PlaygroundNotFoundError,
    PlaygroundPayloadTooLargeError,
    PlaygroundService,
    PlaygroundSessionDeletingError,
    PlaygroundStorageQuotaError,
    PlaygroundTooManySessionsError,
    PlaygroundValidationError,
)

router = APIRouter(prefix="/api", tags=["playground"])


class PlaygroundTargetInput(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)


class PlaygroundGuardrails(BaseModel):
    min_box_px: float = Field(default=8.0, ge=0.0, le=4096.0)
    max_box_coverage: float = Field(default=0.95, gt=0.0, le=1.0)
    full_tile_coverage: float = Field(default=0.95, ge=0.0, le=1.0)
    nms_iou: float = Field(default=0.50, gt=0.0, le=1.0)


class PlaygroundRunRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    endpoint_ids: list[str] = Field(min_length=1)
    mode: Literal["FREE_PROMPT", "TARGET_SIMULATION"]
    prompt: str | None = None
    system_prompt: str | None = None
    targets: list[str | PlaygroundTargetInput] | None = None
    target_ids: list[str] | None = None
    tile_mode: Literal["FULL", "GRID_2X2", "GRID_3X3"] | None = None
    tile_overlap: float | None = Field(default=None, ge=0.0, le=0.4)
    coord_space: Literal["normalized", "pixels"] = "normalized"
    batch_size: int | None = Field(default=None, ge=1, le=200)
    guardrails: PlaygroundGuardrails | None = None
    frame_names: list[str] | None = None


def _get_playground_service(request: Request) -> PlaygroundService:
    service = getattr(request.app.state, "playground_service", None)
    if isinstance(service, PlaygroundService):
        return service

    config = request.app.state.config
    database = request.app.state.database
    limiter = getattr(request.app.state, "limiter_pool", None)
    secret_store = getattr(request.app.state, "secret_store", None)
    resolver = (
        secret_store.get_bound_api_key
        if secret_store is not None and hasattr(secret_store, "get_bound_api_key")
        else None
    )
    service = PlaygroundService(
        config=config,
        database=database,
        limiter=limiter,
        api_key_resolver=resolver,
    )
    request.app.state.playground_service = service
    return service


def _translate_playground_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PlaygroundValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, PlaygroundForbiddenError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, PlaygroundNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PlaygroundSessionDeletingError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, PlaygroundPayloadTooLargeError):
        return HTTPException(status_code=413, detail=str(exc))
    if isinstance(exc, PlaygroundTooManySessionsError):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, PlaygroundStorageQuotaError):
        return HTTPException(status_code=507, detail=str(exc))
    raise exc


@router.post("/playground/upload")
async def upload_playground_media(
    request: Request,
    file: UploadFile = File(...),
    interval_sec: float = Form(
        default=DEFAULT_VIDEO_INTERVAL_SEC,
        ge=MIN_VIDEO_INTERVAL_SEC,
        le=MAX_VIDEO_INTERVAL_SEC,
    ),
    max_frames: int = Form(
        default=DEFAULT_VIDEO_MAX_FRAMES,
        ge=MIN_VIDEO_MAX_FRAMES,
        le=MAX_VIDEO_MAX_FRAMES,
    ),
) -> Any:
    service = _get_playground_service(request)
    try:
        return await service.upload_media(
            file,
            interval_sec=interval_sec,
            max_frames=max_frames,
        )
    except OSError as exc:
        if is_disk_full(exc):
            mark_enospc(request.app.state)
            return JSONResponse(
                {
                    "error_code": "ENOSPC",
                    "message": "磁盘空间不足（ENOSPC）",
                    "detail": None,
                },
                status_code=507,
            )
        raise
    except Exception as exc:
        raise _translate_playground_error(exc) from exc
    finally:
        await file.close()


@router.post("/playground/run")
async def run_playground(
    payload: PlaygroundRunRequest,
    request: Request,
) -> dict[str, Any]:
    service = _get_playground_service(request)
    normalized_targets: list[str | dict[str, Any]] | None = None
    if payload.targets is not None:
        normalized_targets = [
            item.model_dump() if isinstance(item, PlaygroundTargetInput) else item
            for item in payload.targets
        ]
    try:
        return await service.run_inference(
            session_id=payload.session_id,
            endpoint_ids=payload.endpoint_ids,
            mode=payload.mode,
            prompt=payload.prompt,
            system_prompt=payload.system_prompt,
            targets=normalized_targets,
            target_ids=payload.target_ids,
            tile_mode=payload.tile_mode,
            tile_overlap=payload.tile_overlap,
            coord_space=payload.coord_space,
            batch_size=payload.batch_size,
            guardrails=(
                payload.guardrails.model_dump(exclude_unset=True)
                if payload.guardrails is not None
                else None
            ),
            frame_names=payload.frame_names,
        )
    except Exception as exc:
        raise _translate_playground_error(exc) from exc


@router.post("/playground/run/stream")
async def run_playground_stream(
    payload: PlaygroundRunRequest,
    request: Request,
) -> StreamingResponse:
    service = _get_playground_service(request)
    normalized_targets: list[str | dict[str, Any]] | None = None
    if payload.targets is not None:
        normalized_targets = [
            item.model_dump() if isinstance(item, PlaygroundTargetInput) else item
            for item in payload.targets
        ]
    try:
        event_stream = await service.open_inference_stream(
            session_id=payload.session_id,
            endpoint_ids=payload.endpoint_ids,
            mode=payload.mode,
            prompt=payload.prompt,
            system_prompt=payload.system_prompt,
            targets=normalized_targets,
            target_ids=payload.target_ids,
            tile_mode=payload.tile_mode,
            tile_overlap=payload.tile_overlap,
            coord_space=payload.coord_space,
            batch_size=payload.batch_size,
            guardrails=(
                payload.guardrails.model_dump(exclude_unset=True)
                if payload.guardrails is not None
                else None
            ),
            frame_names=payload.frame_names,
        )
    except Exception as exc:
        raise _translate_playground_error(exc) from exc

    async def _ndjson_body() -> AsyncIterator[bytes]:
        try:
            async for event in event_stream:
                if await request.is_disconnected():
                    break
                line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
                yield line.encode("utf-8")
        except (asyncio.CancelledError, GeneratorExit):
            raise
        finally:
            await event_stream.aclose()

    return StreamingResponse(
        _ndjson_body(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/playground/sessions/{session_id}/frames/{file_name:path}")
async def get_playground_frame(
    session_id: str,
    file_name: str,
    request: Request,
) -> Response:
    service = _get_playground_service(request)
    try:
        data = await service.read_frame_bytes(session_id, file_name)
    except Exception as exc:
        raise _translate_playground_error(exc) from exc
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/playground/sessions/{session_id}")
async def delete_playground_session(
    session_id: str,
    request: Request,
) -> dict[str, Any]:
    service = _get_playground_service(request)
    try:
        await service.delete_session(session_id)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail="清理测试会话目录失败，请稍后重试",
        ) from exc
    except Exception as exc:
        raise _translate_playground_error(exc) from exc
    return {"session_id": session_id, "deleted": True}
