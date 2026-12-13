"""Global settings CRUD and whitelisted server directory browsing routes."""

from __future__ import annotations

import copy
import math
import os
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from frame_labeler.db.migrations import V1_SETTINGS
from frame_labeler.db.repositories import get_setting, set_setting
from frame_labeler.media.filters import BLANK_FILTER_PRESETS, DEDUP_PRESETS
from frame_labeler.security.paths import (
    PathAccessDenied,
    is_supported_video,
    normalize_roots,
    validate_path_in_roots,
)

router = APIRouter(prefix="/api", tags=["settings"])

SETTING_KEYS: tuple[str, ...] = (
    "allowed_video_roots",
    "min_free_disk_gb",
    "default_frame_interval_sec",
    "blank_filter",
    "dedup",
    "inference_defaults",
)

PresetName = Literal["loose", "standard", "strict", "custom"]
DedupScope = Literal["TASK", "GLOBAL"]
TileMode = Literal["FULL", "GRID_2X2", "GRID_3X3"]

BLANK_FILTER_THRESHOLD_KEYS: frozenset[str] = frozenset(
    BLANK_FILTER_PRESETS["standard"].keys()
)


def _strict_bool(value: Any) -> bool:
    if type(value) is not bool:
        raise ValueError("必须为布尔值")
    return value


def _strict_int(value: Any) -> int:
    if type(value) is not int:
        raise ValueError("必须为整数")
    return value


def _strict_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("必须为有限数值")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("必须为有限数值")
    return result


def _validate_roots_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("allowed_video_roots 必须是目录路径字符串列表")
    cleaned_list: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("目录白名单条目必须是字符串")
        raw = item.strip()
        if not raw or "\0" in raw:
            raise ValueError("目录白名单条目不能为空或包含非法空字符")
        if not os.path.isabs(raw):
            raise ValueError(f"目录白名单必须使用绝对路径: {raw}")
        if ".." in Path(raw).parts:
            raise ValueError(f"目录白名单禁止包含 '..': {raw}")
        normalized = os.path.normpath(raw)
        if normalized not in seen:
            seen.add(normalized)
            cleaned_list.append(normalized)
    return cleaned_list


class BlankFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    preset: PresetName = "standard"
    solid_std_max: float = Field(default=6.0, ge=0.0, le=255.0)
    solid_range_max: float = Field(default=18.0, ge=0.0, le=255.0)
    solid_block_std_max: float = Field(default=8.0, ge=0.0, le=255.0)
    black_mean_max: float = Field(default=15.0, ge=0.0, le=255.0)
    black_std_max: float = Field(default=12.0, ge=0.0, le=255.0)
    white_mean_min: float = Field(default=245.0, ge=0.0, le=255.0)
    white_std_max: float = Field(default=12.0, ge=0.0, le=255.0)
    version: str = Field(default="blank-v1", min_length=1, max_length=64)

    @field_validator("version", mode="before")
    @classmethod
    def _check_version(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("version 不能为空字符串")
        return v.strip()

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled(cls, v: Any) -> bool:
        return _strict_bool(v)

    @field_validator(
        "solid_std_max",
        "solid_range_max",
        "solid_block_std_max",
        "black_mean_max",
        "black_std_max",
        "white_mean_min",
        "white_std_max",
        mode="before",
    )
    @classmethod
    def _check_floats(cls, v: Any) -> float:
        return _strict_float(v)

    @model_validator(mode="after")
    def _check_bounds(self) -> "BlankFilterConfig":
        if self.black_mean_max >= self.white_mean_min:
            raise ValueError("black_mean_max 必须小于 white_mean_min")
        return self


class BlankFilterPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    preset: PresetName | None = None
    solid_std_max: float | None = Field(default=None, ge=0.0, le=255.0)
    solid_range_max: float | None = Field(default=None, ge=0.0, le=255.0)
    solid_block_std_max: float | None = Field(default=None, ge=0.0, le=255.0)
    black_mean_max: float | None = Field(default=None, ge=0.0, le=255.0)
    black_std_max: float | None = Field(default=None, ge=0.0, le=255.0)
    white_mean_min: float | None = Field(default=None, ge=0.0, le=255.0)
    white_std_max: float | None = Field(default=None, ge=0.0, le=255.0)
    version: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("version", mode="before")
    @classmethod
    def _check_version(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("version 不能为空字符串")
        return v.strip()

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled(cls, v: Any) -> bool | None:
        return None if v is None else _strict_bool(v)

    @field_validator(
        "solid_std_max",
        "solid_range_max",
        "solid_block_std_max",
        "black_mean_max",
        "black_std_max",
        "white_mean_min",
        "white_std_max",
        mode="before",
    )
    @classmethod
    def _check_floats(cls, v: Any) -> float | None:
        return None if v is None else _strict_float(v)

    @model_validator(mode="after")
    def _reject_explicit_nulls(self) -> "BlankFilterPatch":
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"blank_filter.{field_name} 不能为 null")
        return self


class DedupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    scope: DedupScope = "TASK"
    preset: PresetName = "standard"
    max_hamming: int = Field(default=6, ge=0, le=64)
    version: str = Field(default="dhash64-v1", min_length=1, max_length=64)

    @field_validator("version", mode="before")
    @classmethod
    def _check_version(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("version 不能为空字符串")
        return v.strip()

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled(cls, v: Any) -> bool:
        return _strict_bool(v)

    @field_validator("max_hamming", mode="before")
    @classmethod
    def _check_max_hamming(cls, v: Any) -> int:
        return _strict_int(v)


class DedupPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    scope: DedupScope | None = None
    preset: PresetName | None = None
    max_hamming: int | None = Field(default=None, ge=0, le=64)
    version: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("version", mode="before")
    @classmethod
    def _check_version(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("version 不能为空字符串")
        return v.strip()

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled(cls, v: Any) -> bool | None:
        return None if v is None else _strict_bool(v)

    @field_validator("max_hamming", mode="before")
    @classmethod
    def _check_max_hamming(cls, v: Any) -> int | None:
        return None if v is None else _strict_int(v)

    @model_validator(mode="after")
    def _reject_explicit_nulls(self) -> "DedupPatch":
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"dedup.{field_name} 不能为 null")
        return self


class InferenceDefaultsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_size: int = Field(default=8, ge=1, le=200)
    tile_mode: TileMode = "FULL"
    tile_overlap: float = Field(default=0.15, ge=0.0, le=0.4)
    nms_iou: float = Field(default=0.50, gt=0.0, le=1.0)
    min_box_px: int = Field(default=8, ge=0, le=4096)
    max_box_coverage: float = Field(default=0.95, gt=0.0, le=1.0)
    full_tile_coverage: float = Field(default=0.95, ge=0.0, le=1.0)
    max_retries: int = Field(default=2, ge=0, le=10)
    endpoint_cooldown_sec: int = Field(default=60, ge=1, le=3600)

    @field_validator(
        "batch_size", "min_box_px", "max_retries", "endpoint_cooldown_sec", mode="before"
    )
    @classmethod
    def _check_ints(cls, v: Any) -> int:
        return _strict_int(v)

    @field_validator(
        "tile_overlap", "nms_iou", "max_box_coverage", "full_tile_coverage", mode="before"
    )
    @classmethod
    def _check_floats(cls, v: Any) -> float:
        return _strict_float(v)


class InferenceDefaultsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_size: int | None = Field(default=None, ge=1, le=200)
    tile_mode: TileMode | None = None
    tile_overlap: float | None = Field(default=None, ge=0.0, le=0.4)
    nms_iou: float | None = Field(default=None, gt=0.0, le=1.0)
    min_box_px: int | None = Field(default=None, ge=0, le=4096)
    max_box_coverage: float | None = Field(default=None, gt=0.0, le=1.0)
    full_tile_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    endpoint_cooldown_sec: int | None = Field(default=None, ge=1, le=3600)

    @field_validator(
        "batch_size", "min_box_px", "max_retries", "endpoint_cooldown_sec", mode="before"
    )
    @classmethod
    def _check_ints(cls, v: Any) -> int | None:
        return None if v is None else _strict_int(v)

    @field_validator(
        "tile_overlap", "nms_iou", "max_box_coverage", "full_tile_coverage", mode="before"
    )
    @classmethod
    def _check_floats(cls, v: Any) -> float | None:
        return None if v is None else _strict_float(v)

    @model_validator(mode="after")
    def _reject_explicit_nulls(self) -> "InferenceDefaultsPatch":
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"inference_defaults.{field_name} 不能为 null")
        return self


class SettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_video_roots: list[str] | None = None
    min_free_disk_gb: float | None = Field(default=None, ge=0.0, le=100000.0)
    default_frame_interval_sec: float | None = Field(default=None, ge=1.0, le=3600.0)
    blank_filter: BlankFilterPatch | None = None
    dedup: DedupPatch | None = None
    inference_defaults: InferenceDefaultsPatch | None = None
    expected_values: dict[str, Any] | None = None

    @field_validator("allowed_video_roots", mode="before")
    @classmethod
    def _check_roots(cls, v: Any) -> list[str] | None:
        return None if v is None else _validate_roots_list(v)

    @field_validator("min_free_disk_gb", "default_frame_interval_sec", mode="before")
    @classmethod
    def _check_floats(cls, v: Any) -> float | None:
        return None if v is None else _strict_float(v)

    @field_validator("expected_values", mode="before")
    @classmethod
    def _check_expected_values(cls, v: Any) -> dict[str, Any] | None:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError("expected_values 必须为对象")
        nested_allowed: dict[str, frozenset[str]] = {
            "blank_filter": frozenset(BlankFilterConfig.model_fields.keys()),
            "dedup": frozenset(DedupConfig.model_fields.keys()),
            "inference_defaults": frozenset(InferenceDefaultsConfig.model_fields.keys()),
        }
        allowed_top = frozenset(SETTING_KEYS)
        for key, val in v.items():
            if not isinstance(key, str) or key not in allowed_top:
                raise ValueError(f"expected_values 包含不支持的设置项: {key}")
            if key in nested_allowed:
                if not isinstance(val, dict):
                    raise ValueError(f"expected_values.{key} 必须为对象")
                for subkey in val:
                    if not isinstance(subkey, str) or subkey not in nested_allowed[key]:
                        raise ValueError(f"expected_values.{key} 包含不支持的字段: {subkey}")
            elif key == "allowed_video_roots":
                if not isinstance(val, list) or any(not isinstance(item, str) for item in val):
                    raise ValueError("expected_values.allowed_video_roots 必须是字符串列表")
        return v

    @model_validator(mode="after")
    def _reject_explicit_nulls(self) -> "SettingsUpdateRequest":
        for field_name in self.model_fields_set:
            if field_name == "expected_values":
                continue
            if getattr(self, field_name) is None:
                raise ValueError(f"设置项 {field_name} 不能为 null")
        return self


def _settings_values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is bool and type(expected) is bool and actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        a_val = float(actual)
        e_val = float(expected)
        if not (math.isfinite(a_val) and math.isfinite(e_val)):
            return False
        return math.isclose(a_val, e_val, rel_tol=1e-9, abs_tol=1e-9)
    return actual == expected


def _find_settings_conflicts(
    current: dict[str, Any],
    expected_values: dict[str, Any],
) -> list[str]:
    conflicts: list[str] = []
    for key, expected in expected_values.items():
        actual = current.get(key)
        if isinstance(actual, dict) and isinstance(expected, dict):
            for subkey, sub_expected in expected.items():
                if not _settings_values_equal(actual.get(subkey), sub_expected):
                    conflicts.append(f"{key}.{subkey}")
        else:
            if not _settings_values_equal(actual, expected):
                conflicts.append(key)
    return conflicts


def _derive_blank_filter_preset(cfg: dict[str, Any]) -> str:
    for preset_name, thresholds in BLANK_FILTER_PRESETS.items():
        if all(
            key in cfg
            and isinstance(cfg[key], (int, float))
            and not isinstance(cfg[key], bool)
            and math.isclose(float(cfg[key]), float(expected), rel_tol=0.0, abs_tol=1e-9)
            for key, expected in thresholds.items()
        ):
            return preset_name
    return "custom"


def _derive_dedup_preset(cfg: dict[str, Any]) -> str:
    raw_hamming = cfg.get("max_hamming")
    if isinstance(raw_hamming, int) and not isinstance(raw_hamming, bool):
        for preset_name, expected in DEDUP_PRESETS.items():
            if raw_hamming == expected:
                return preset_name
    return "custom"


def _load_all_settings(conn: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in SETTING_KEYS:
        default_val = copy.deepcopy(V1_SETTINGS[key])
        stored = get_setting(conn, key, None)
        if isinstance(default_val, dict) and isinstance(stored, dict):
            result[key] = {**default_val, **stored}
        elif stored is not None:
            result[key] = stored
        else:
            result[key] = default_val
    if isinstance(result.get("blank_filter"), dict):
        result["blank_filter"]["preset"] = _derive_blank_filter_preset(result["blank_filter"])
    if isinstance(result.get("dedup"), dict):
        result["dedup"]["preset"] = _derive_dedup_preset(result["dedup"])
    return result


@router.get("/settings")
def read_settings(request: Request) -> dict[str, Any]:
    db = request.app.state.database
    with db.read_snapshot() as conn:
        return _load_all_settings(conn)


@router.put("/settings")
def update_settings(payload: SettingsUpdateRequest, request: Request) -> Any:
    db = request.app.state.database
    fields_set = payload.model_fields_set

    with db.write_tx() as conn:
        current = _load_all_settings(conn)
        if payload.expected_values:
            conflicts = _find_settings_conflicts(current, payload.expected_values)
            if conflicts:
                fields_str = ", ".join(conflicts)
                return JSONResponse(
                    {
                        "error_code": "CONFLICT",
                        "message": (
                            f"设置项已被其他操作修改（冲突字段: {fields_str}），"
                            "请刷新核对后再保存"
                        ),
                        "detail": {"conflicting_fields": conflicts},
                    },
                    status_code=409,
                )
        updates: dict[str, Any] = {}

        if "allowed_video_roots" in fields_set:
            config = getattr(request.app.state, "config", None)
            if config is not None and payload.allowed_video_roots:
                managed_dirs = (
                    config.tmp_dir.resolve(),
                    config.playground_tmp_dir.resolve(),
                    config.frames_dir.resolve(),
                    config.exports_dir.resolve(),
                )
                data_root = config.data_dir.resolve()
                for root_str in payload.allowed_video_roots:
                    root_resolved = Path(os.path.realpath(root_str))
                    if root_resolved == data_root:
                        raise HTTPException(
                            status_code=422,
                            detail=f"视频根目录白名单禁止指向应用数据目录: {root_str}",
                        )
                    for mdir in managed_dirs:
                        if (
                            root_resolved == mdir
                            or mdir in root_resolved.parents
                            or root_resolved in mdir.parents
                        ):
                            raise HTTPException(
                                status_code=422,
                                detail=(
                                    "视频根目录白名单禁止与应用自管目录重叠"
                                    f"（避免清理误删原视频）: {root_str}"
                                ),
                            )
            updates["allowed_video_roots"] = payload.allowed_video_roots
        if "min_free_disk_gb" in fields_set:
            updates["min_free_disk_gb"] = float(payload.min_free_disk_gb)  # type: ignore[arg-type]
        if "default_frame_interval_sec" in fields_set:
            updates["default_frame_interval_sec"] = float(
                payload.default_frame_interval_sec  # type: ignore[arg-type]
            )

        try:
            if "blank_filter" in fields_set and payload.blank_filter is not None:
                patch_data = payload.blank_filter.model_dump(exclude_unset=True)
                preset_name = patch_data.get("preset")
                preset_defaults: dict[str, Any] = {}
                if preset_name in BLANK_FILTER_PRESETS:
                    preset_defaults = dict(BLANK_FILTER_PRESETS[preset_name])
                merged = {
                    **current["blank_filter"],
                    **preset_defaults,
                    **patch_data,
                }
                validated_bf = BlankFilterConfig.model_validate(merged).model_dump()
                validated_bf["preset"] = _derive_blank_filter_preset(validated_bf)
                updates["blank_filter"] = validated_bf

            if "dedup" in fields_set and payload.dedup is not None:
                patch_data = payload.dedup.model_dump(exclude_unset=True)
                preset_name = patch_data.get("preset")
                preset_defaults = {}
                if preset_name in DEDUP_PRESETS:
                    preset_defaults = {"max_hamming": DEDUP_PRESETS[preset_name]}
                merged = {
                    **current["dedup"],
                    **preset_defaults,
                    **patch_data,
                }
                validated_dedup = DedupConfig.model_validate(merged).model_dump()
                validated_dedup["preset"] = _derive_dedup_preset(validated_dedup)
                updates["dedup"] = validated_dedup

            if "inference_defaults" in fields_set and payload.inference_defaults is not None:
                merged = {
                    **current["inference_defaults"],
                    **payload.inference_defaults.model_dump(exclude_unset=True),
                }
                updates["inference_defaults"] = InferenceDefaultsConfig.model_validate(
                    merged
                ).model_dump()
        except ValidationError as exc:
            details = [
                {key: item[key] for key in ("loc", "msg", "type")}
                for item in exc.errors()
            ]
            return JSONResponse(
                {
                    "error_code": "VALIDATION_ERROR",
                    "message": "设置参数校验失败",
                    "detail": details,
                },
                status_code=422,
            )

        for key, val in updates.items():
            set_setting(conn, key, val)

        return {**current, **updates}


def _is_within_any_root(real_candidate: str, roots: Sequence[str]) -> bool:
    for root in roots:
        try:
            if os.path.commonpath([real_candidate, root]) == root:
                return True
        except ValueError:
            continue
    return False


def _collect_directory_contents(
    real_dir: Path, roots: Sequence[str]
) -> tuple[int, int, set[str]]:
    """Return (direct_subdir_count, direct_video_count, unique_canonical_video_paths) safely."""
    direct_subdirs = 0
    direct_video_paths: set[str] = set()
    seen_files: set[str] = set()
    visited_dirs: set[tuple[int, int]] = set()
    stack: list[tuple[Path, bool]] = [(real_dir, True)]

    while stack:
        directory, is_top = stack.pop()
        try:
            st = os.stat(directory)
        except OSError:
            continue
        key = (st.st_dev, st.st_ino)
        if key in visited_dirs:
            continue
        visited_dirs.add(key)

        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue

        for entry in entries:
            candidate_real = os.path.realpath(entry.path)
            if not _is_within_any_root(candidate_real, roots):
                continue
            try:
                cand_st = os.stat(candidate_real)
            except OSError:
                continue
            candidate_path = Path(candidate_real)
            if stat.S_ISDIR(cand_st.st_mode):
                if is_top:
                    direct_subdirs += 1
                stack.append((candidate_path, False))
            elif stat.S_ISREG(cand_st.st_mode) and is_supported_video(candidate_path):
                if is_top:
                    direct_video_paths.add(candidate_real)
                seen_files.add(candidate_real)

    return direct_subdirs, len(direct_video_paths), seen_files


def _count_directory_contents(
    real_dir: Path, roots: Sequence[str]
) -> tuple[int, int, int]:
    """Return (direct_subdir_count, direct_video_count, recursive_video_count) safely."""
    direct_subdirs, direct_videos, seen_files = _collect_directory_contents(real_dir, roots)
    return direct_subdirs, direct_videos, len(seen_files)


@router.get("/fs/browse")
def browse_filesystem(
    request: Request,
    path: str | None = Query(default=None),
) -> dict[str, Any]:
    """Browse configured allowed_video_roots or list immediate subdirs & supported video files."""
    db = request.app.state.database
    with db.read_snapshot() as conn:
        allowed_roots = get_setting(conn, "allowed_video_roots", [])

    roots = normalize_roots(allowed_roots)
    if not roots:
        raise HTTPException(status_code=403, detail="未配置允许的视频根目录白名单")

    if path is None:
        root_items: list[dict[str, Any]] = []
        unique_videos: set[str] = set()
        for root in roots:
            root_path = Path(root)
            exists = root_path.exists()
            is_dir = root_path.is_dir()
            if is_dir:
                subdir_count, video_count, root_videos = _collect_directory_contents(
                    root_path, roots
                )
                recursive_count = len(root_videos)
                unique_videos.update(root_videos)
            else:
                subdir_count, video_count, recursive_count = 0, 0, 0
            root_items.append(
                {
                    "name": root_path.name or root,
                    "path": root,
                    "exists": exists,
                    "is_dir": is_dir,
                    "has_subdirs": subdir_count > 0,
                    "subdir_count": subdir_count,
                    "video_count": video_count,
                    "recursive_video_count": recursive_count,
                }
            )
        return {
            "path": None,
            "parent_path": None,
            "roots": root_items,
            "directories": [item for item in root_items if item["is_dir"]],
            "videos": [],
            "subdir_count": sum(1 for item in root_items if item["is_dir"]),
            "video_count": 0,
            "recursive_video_count": len(unique_videos),
        }

    if not path or "\0" in path:
        raise HTTPException(status_code=403, detail="路径非法")
    if ".." in Path(path).parts:
        raise HTTPException(status_code=403, detail="路径禁止包含 '..' 穿越片段")

    try:
        real_path = validate_path_in_roots(path, roots)
    except PathAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    if not real_path.exists():
        raise HTTPException(status_code=404, detail=f"目录不存在: {path}")
    if not real_path.is_dir():
        raise HTTPException(status_code=400, detail=f"目标路径不是目录: {path}")

    directories: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []

    try:
        entries = sorted(
            os.scandir(real_path),
            key=lambda entry: (entry.name.lower(), entry.name),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="无权读取目标目录") from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取目录: {exc}") from exc

    seen_video_indices: dict[str, int] = {}
    for entry in entries:
        candidate_real = os.path.realpath(entry.path)
        if not _is_within_any_root(candidate_real, roots):
            continue
        try:
            st = os.stat(candidate_real)
        except OSError:
            continue
        candidate_path = Path(candidate_real)
        if stat.S_ISDIR(st.st_mode):
            sub_dirs, sub_vids, sub_rec_vids = _count_directory_contents(candidate_path, roots)
            directories.append(
                {
                    "name": entry.name,
                    "path": candidate_real,
                    "has_subdirs": sub_dirs > 0,
                    "subdir_count": sub_dirs,
                    "video_count": sub_vids,
                    "recursive_video_count": sub_rec_vids,
                }
            )
        elif stat.S_ISREG(st.st_mode) and is_supported_video(candidate_path):
            existing_idx = seen_video_indices.get(candidate_real)
            if existing_idx is not None:
                if not entry.is_symlink():
                    videos[existing_idx]["name"] = entry.name
                continue
            seen_video_indices[candidate_real] = len(videos)
            videos.append(
                {
                    "name": entry.name,
                    "path": candidate_real,
                    "size_bytes": st.st_size,
                    "extension": candidate_path.suffix.lower(),
                }
            )

    parent = real_path.parent
    parent_str = str(parent)
    parent_path = (
        None
        if str(real_path) in roots
        or parent == real_path
        or not _is_within_any_root(parent_str, roots)
        else parent_str
    )
    _, _, recursive_video_count = _count_directory_contents(real_path, roots)

    return {
        "path": str(real_path),
        "parent_path": parent_path,
        "roots": roots,
        "directories": directories,
        "videos": videos,
        "subdir_count": len(directories),
        "video_count": len(videos),
        "recursive_video_count": recursive_video_count,
    }
