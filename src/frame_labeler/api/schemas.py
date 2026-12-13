"""Pydantic v2 request and response schemas for frame-labeler API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

TileMode = Literal["FULL", "GRID_2X2", "GRID_3X3"]
CoordSpace = Literal["normalized", "pixels"]


class GuardrailOverrides(BaseModel):
    min_box_px: float = Field(default=8.0, ge=0.0, le=4096.0)
    max_box_coverage: float = Field(default=0.95, gt=0.0, le=1.0)
    full_tile_coverage: float = Field(default=0.95, ge=0.0, le=1.0)
    nms_iou: float = Field(default=0.50, gt=0.0, le=1.0)


class TaskEstimateRequest(BaseModel):
    video_paths: list[str] = Field(min_length=1)
    target_ids: list[str] = Field(min_length=1)
    frame_interval_sec: float = Field(default=2.0, ge=1.0, le=3600.0)
    tile_mode: TileMode = "FULL"
    batch_size: int = Field(default=8, ge=1, le=200)


class TaskSampleTestRequest(BaseModel):
    video_paths: list[str] = Field(min_length=1)
    target_ids: list[str] = Field(min_length=1)
    endpoint_ids: list[str] = Field(min_length=1)
    frame_interval_sec: float = Field(default=2.0, ge=1.0, le=3600.0)
    sample_count: int = Field(default=5, ge=1, le=10)
    tile_mode: TileMode = "FULL"
    tile_overlap: float = Field(default=0.15, ge=0.0, le=0.4)
    batch_size: int = Field(default=8, ge=1, le=200)
    allow_mixed_endpoints: bool = False
    coord_space: CoordSpace = "normalized"
    blank_filter: dict[str, Any] | None = None
    guardrails: GuardrailOverrides | None = None


class TaskCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    video_paths: list[str] = Field(min_length=1)
    target_ids: list[str] = Field(min_length=1)
    endpoint_ids: list[str] = Field(min_length=1)
    frame_interval_sec: float = Field(default=2.0, ge=1.0, le=3600.0)
    tile_mode: TileMode = "FULL"
    tile_overlap: float = Field(default=0.15, ge=0.0, le=0.4)
    batch_size: int = Field(default=8, ge=1, le=200)
    allow_mixed_endpoints: bool = False
    coord_space: CoordSpace = "normalized"
    blank_filter: dict[str, Any] | None = None
    dedup: dict[str, Any] | None = None
    guardrails: GuardrailOverrides | None = None
    max_retries: int | None = Field(default=None, ge=0, le=10)
    endpoint_cooldown_sec: int | None = Field(default=None, ge=1, le=3600)
    auto_start: bool = False


class TaskAppendTargetsRequest(BaseModel):
    target_ids: list[str] = Field(min_length=1)


class TaskRerunEndpointRequest(BaseModel):
    endpoint_id: str = Field(min_length=1, max_length=128)
