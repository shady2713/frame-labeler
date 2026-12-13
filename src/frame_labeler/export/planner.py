"""Dual-mode snapshot export planner, entity-frame lock, streaming reader, and atomic publisher."""

from __future__ import annotations

import csv
import errno
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal, TypeVar

from frame_labeler.config import BYTES_PER_GB, DEFAULT_MIN_FREE_DISK_GB, Config, utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import TILE_COUNTS, get_setting, set_setting
from frame_labeler.scheduler.state_machine import LowDiskSpaceError, TaskNotFoundError

SPLIT_ALGORITHM_VERSION = "video-sha256-mod10-v1"
EXPORT_DURABILITY_SETTING_KEY = "_export_durability_status"
_FSYNC_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code
    for code in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EROFS", None),
    )
    if code is not None
)
DEFAULT_PAGE_SIZE = 500
LABEL_FIELDS = ("file_name", "split", "video_id", "partial_coverage")
SOURCE_FIELDS = (
    "file_name",
    "video_id",
    "source_video_path",
    "video_sha256",
    "target_t_ms",
    "actual_pts_ms",
    "width",
    "height",
    "hit_targets",
    "model_nodes",
    "parser_versions",
)
REVIEW_FIELDS = ("file_name", "target_id", "target_name", "view_index", "reason")
CANONICAL_FILE_NAME_RE = re.compile(r"([0-9a-f]{8})_([1-9][0-9]*)_t(0|[1-9][0-9]*)\.jpg")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

XYWH = tuple[float, float, float, float]
T = TypeVar("T")
logger = logging.getLogger(__name__)


class ExportMode(str, Enum):
    CVAT_PREANNOTATION = "CVAT_PREANNOTATION"
    STRICT_COMPLETE = "STRICT_COMPLETE"


class SplitMode(str, Enum):
    NONE = "NONE"
    VIDEO_HASH_80_20 = "VIDEO_HASH_80_20"


class JudgmentStatus(str, Enum):
    PRESENT = "PRESENT"
    ABSENT = "ABSENT"
    UNJUDGED = "UNJUDGED"
    FILTERED_ONLY = "FILTERED_ONLY"


class ExportIntegrityError(ValueError):
    """Raised when snapshot data or staged artifacts violate export contract invariants."""

    error_code = "EXPORT_INTEGRITY_ERROR"


@dataclass(frozen=True)
class ExportTarget:
    target_id: str
    name: str


@dataclass(frozen=True)
class ExportVideo:
    video_id: str
    source_path: str
    sha256: str


@dataclass(frozen=True)
class ExportBox:
    target_id: str
    xywh: XYWH


@dataclass(frozen=True)
class ExportJudgment:
    """Single planned view judgment for one target."""

    target_id: str
    view_index: int
    status: JudgmentStatus
    reason: str | None = None


@dataclass(frozen=True)
class ExportFrameInput:
    frame_id: int
    video_id: str
    target_t_ms: int
    actual_pts_ms: int | None
    width: int
    height: int
    image_path: Path
    judgments: tuple[ExportJudgment, ...] = ()
    boxes: tuple[ExportBox, ...] = ()
    planned_views: int = 1
    deleted_by_user: bool = False
    model_nodes: tuple[str, ...] = ()
    parser_versions: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExportOptions:
    mode: ExportMode = ExportMode.CVAT_PREANNOTATION
    omit_zero_hit: bool = True
    split_mode: SplitMode = SplitMode.NONE
    target_ids: tuple[str, ...] | None = None
    prefer_hardlinks: bool = True
    page_size: int = DEFAULT_PAGE_SIZE

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", ExportMode(self.mode))
        object.__setattr__(self, "split_mode", SplitMode(self.split_mode))
        if type(self.omit_zero_hit) is not bool:
            raise ValueError("omit_zero_hit must be a boolean")
        if type(self.prefer_hardlinks) is not bool:
            raise ValueError("prefer_hardlinks must be a boolean")
        if type(self.page_size) is not int or self.page_size < 1:
            raise ValueError("page_size must be a positive integer")
        if self.target_ids is not None:
            cleaned = tuple(dict.fromkeys(str(tid) for tid in self.target_ids))
            object.__setattr__(self, "target_ids", cleaned)


@dataclass(frozen=True)
class ExportFrame:
    frame: ExportFrameInput
    video: ExportVideo
    file_name: str
    split: str
    labels: dict[str, str]
    gaps: tuple[ExportJudgment, ...] = ()
    has_gaps: bool | None = None
    has_partial_coverage: bool | None = None

    def __post_init__(self) -> None:
        if self.has_gaps is None:
            object.__setattr__(self, "has_gaps", bool(self.gaps))
        if self.has_partial_coverage is None:
            object.__setattr__(
                self,
                "has_partial_coverage",
                any(self.labels[gap.target_id] == "1" for gap in self.gaps),
            )

    @property
    def partial_coverage(self) -> bool:
        return bool(self.has_partial_coverage)


@dataclass(frozen=True)
class ExportPlan:
    task_id: str
    task_name: str
    task_mode: str
    options: ExportOptions
    targets: tuple[ExportTarget, ...]
    omitted_targets: tuple[ExportTarget, ...]
    frames: tuple[ExportFrame, ...]
    deleted_frame_count: int
    frozen_params: Mapping[str, Any] = field(default_factory=dict)
    streamed_incomplete_review_path: Path | None = None

    @property
    def subsets(self) -> tuple[str, ...]:
        return (
            ("train", "val")
            if self.options.split_mode == SplitMode.VIDEO_HASH_80_20
            else ("all",)
        )

    @property
    def selected_targets(self) -> tuple[ExportTarget, ...]:
        return (*self.targets, *self.omitted_targets)


@dataclass(frozen=True)
class ExportResult:
    export_id: str
    export_dir: Path
    manifest: dict[str, Any]
    readme_text: str
    durability_confirmed: bool = True
    durability_warning: str | None = None
    publish_status: str = ""

    def __post_init__(self) -> None:
        if not self.publish_status:
            object.__setattr__(
                self,
                "publish_status",
                "PUBLISHED"
                if self.durability_confirmed
                else "PUBLISHED_UNCONFIRMED_DURABILITY",
            )


def require_contract(condition: bool, message: str) -> None:
    if not condition:
        raise ExportIntegrityError(message)


def require_unique(items: Iterable[T], description: str) -> set[T]:
    seen: set[T] = set()
    for item in items:
        require_contract(item not in seen, f"Duplicate {description} {item!r}")
        seen.add(item)
    return seen


def is_valid_int(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def safe_path_component(value: str) -> bool:
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and Path(value).name == value
        and "\0" not in value
    )


def validate_targets(targets: Sequence[ExportTarget]) -> None:
    require_unique((target.target_id for target in targets), "target ID")
    require_unique((target.name for target in targets), "target name")
    for target in targets:
        require_contract(
            isinstance(target.target_id, str)
            and bool(target.target_id.strip())
            and isinstance(target.name, str)
            and bool(target.name.strip())
            and target.name not in LABEL_FIELDS,
            f"Invalid target {target!r}",
        )


def validate_box(xywh: Sequence[float], size: tuple[int, int] | None, context: str) -> None:
    require_contract(
        isinstance(xywh, (list, tuple))
        and len(xywh) == 4
        and all(type(v) in (int, float) and math.isfinite(v) for v in xywh),
        f"{context} has invalid box {xywh!r}",
    )
    x, y, width, height = xywh
    require_contract(
        width > 0 and height > 0 and math.isfinite(width * height),
        f"{context} has empty or invalid box {xywh!r}",
    )
    if size is None:
        return
    img_w, img_h = size
    eps = 1e-9
    require_contract(
        0 <= x < img_w
        and 0 <= y < img_h
        and x + width <= img_w + eps
        and y + height <= img_h + eps,
        f"{context} has out-of-bounds box {xywh!r} for {size}",
    )


def frame_file_name(video_sha256: str, frame_id: int, target_t_ms: int) -> str:
    """Return canonical filename derived from video SHA-256 prefix, global frame ID, and time."""
    require_contract(
        isinstance(video_sha256, str) and bool(SHA256_RE.fullmatch(video_sha256)),
        f"Invalid video SHA-256 {video_sha256!r}",
    )
    require_contract(
        is_valid_int(frame_id, 1) and is_valid_int(target_t_ms),
        "Invalid frame ID or target time",
    )
    return f"{video_sha256[:8]}_{frame_id}_t{target_t_ms}.jpg"


def compute_video_split(video_sha256: str, video_count: int, split_mode: SplitMode) -> str:
    """Assign deterministic video-level split via video-sha256-mod10-v1."""
    if split_mode == SplitMode.NONE:
        return "all"
    return "train" if video_count == 1 or int(video_sha256[:8], 16) % 10 < 8 else "val"


def _adapt_db_judgment(
    target_id: str, view_index: int, db_status: str, reason: str | None
) -> ExportJudgment:
    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
    if db_status == "POSITIVE":
        return ExportJudgment(target_id, view_index, JudgmentStatus.PRESENT, clean_reason)
    if db_status == "NEGATIVE":
        require_contract(
            not (clean_reason or "").startswith("FILTERED_ONLY"),
            f"Filtered-only judgment cannot be NEGATIVE for ({target_id}, view {view_index})",
        )
        return ExportJudgment(target_id, view_index, JudgmentStatus.ABSENT, clean_reason)
    if db_status == "UNJUDGED":
        if clean_reason and clean_reason.startswith("FILTERED_ONLY"):
            return ExportJudgment(target_id, view_index, JudgmentStatus.FILTERED_ONLY, clean_reason)
        return ExportJudgment(
            target_id, view_index, JudgmentStatus.UNJUDGED, clean_reason or "UNJUDGED"
        )
    raise ExportIntegrityError(
        f"Unexpected judgment status {db_status!r} for ({target_id}, view {view_index})"
    )


def resolve_frame_judgments(
    judgments: Sequence[ExportJudgment],
    planned_views: int,
    selected_ids: Sequence[str],
    *,
    context: str,
) -> tuple[dict[str, str], tuple[ExportJudgment, ...]]:
    """Aggregate complete planned grid (selected_targets x planned_views) with strict 3-state."""
    require_contract(is_valid_int(planned_views, 1), f"Invalid planned views for {context}")
    selected_set = set(selected_ids)
    records: dict[tuple[str, int], ExportJudgment] = {}

    for judgment in judgments:
        if judgment.target_id not in selected_set:
            continue
        key = (judgment.target_id, judgment.view_index)
        require_contract(
            key not in records
            and is_valid_int(judgment.view_index)
            and judgment.view_index < planned_views,
            f"Invalid view judgment {key} for {context}",
        )
        status = JudgmentStatus(judgment.status)
        require_contract(
            not (
                status == JudgmentStatus.ABSENT
                and (judgment.reason or "").startswith("FILTERED_ONLY")
            ),
            f"Filtered-only judgment cannot be ABSENT for view {key}",
        )
        records[key] = judgment

    labels: dict[str, str] = {}
    gaps: list[ExportJudgment] = []
    for target_id in selected_ids:
        present = False
        gap_start = len(gaps)
        for view in range(planned_views):
            entry = records.get((target_id, view))
            if entry is None:
                gaps.append(
                    ExportJudgment(target_id, view, JudgmentStatus.UNJUDGED, "MISSING_VIEW")
                )
                continue
            status = JudgmentStatus(entry.status)
            if status == JudgmentStatus.PRESENT:
                present = True
            elif status in (JudgmentStatus.UNJUDGED, JudgmentStatus.FILTERED_ONLY):
                reason = entry.reason or status.value
                if (
                    status == JudgmentStatus.FILTERED_ONLY
                    and entry.reason
                    and not reason.startswith("FILTERED_ONLY:")
                ):
                    reason = f"FILTERED_ONLY:{reason}"
                gaps.append(ExportJudgment(target_id, view, status, reason))
        labels[target_id] = "1" if present else ("" if len(gaps) > gap_start else "0")
    return labels, tuple(gaps)


@contextmanager
def acquire_export_lock(
    active_exports: dict[str, int],
    task_id: str,
    lock: threading.Lock,
):
    """Hold per-task entity-frame export lock so concurrent task deletion returns 409."""
    with lock:
        active_exports[task_id] = int(active_exports.get(task_id, 0)) + 1
    try:
        yield
    finally:
        with lock:
            remaining = int(active_exports.get(task_id, 0)) - 1
            if remaining <= 0:
                active_exports.pop(task_id, None)
            else:
                active_exports[task_id] = remaining


def check_export_disk_space(
    exports_dir: Path,
    min_free_disk_gb: float,
    *,
    enospc_active: bool = False,
) -> tuple[float, float]:
    """Verify free space on exports_dir filesystem meets min_free_disk_gb."""
    if enospc_active:
        raise LowDiskSpaceError("磁盘已满（ENOSPC），请清理空间后再执行导出")
    if exports_dir.is_symlink():
        raise ExportIntegrityError(f"导出根目录不能为符号链接: {exports_dir}")
    exports_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(exports_dir).free
    free_gb = free_bytes / BYTES_PER_GB
    min_bytes = float(min_free_disk_gb) * BYTES_PER_GB
    if free_bytes == 0 or free_bytes < min_bytes:
        raise LowDiskSpaceError(
            f"磁盘可用空间不足（当前 {free_gb:.2f} GB，阈值 {float(min_free_disk_gb):.2f} GB），"
            "无法执行导出"
        )
    return free_gb, float(min_free_disk_gb)


def _resolve_selected_targets(
    snapshot: Mapping[str, Any],
    requested_target_ids: Sequence[str] | None,
) -> tuple[ExportTarget, ...]:
    frozen_raw = snapshot.get("targets") or ()
    frozen_targets = [
        ExportTarget(target_id=str(item["target_id"]), name=str(item["name"]))
        for item in frozen_raw
    ]
    if not frozen_targets:
        raise ExportIntegrityError("任务冻结快照不包含任何目标类别")
    validate_targets(frozen_targets)

    if requested_target_ids is None:
        return tuple(frozen_targets)

    if not requested_target_ids:
        raise ValueError("至少需要选择 1 个导出目标")

    by_id = {target.target_id: target for target in frozen_targets}
    missing = [tid for tid in requested_target_ids if tid not in by_id]
    if missing:
        raise ValueError(f"请求导出的目标不在任务冻结快照中: {missing}")
    selected = tuple(by_id[tid] for tid in requested_target_ids)
    validate_targets(selected)
    return selected


def _extract_frozen_task_params(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Extract non-secret frozen task processing parameters via strict allowlist."""
    params: dict[str, Any] = {}
    for key in (
        "frame_interval_sec",
        "tile_mode",
        "tile_overlap",
        "batch_size",
        "coord_space",
        "max_retries",
        "endpoint_cooldown_sec",
    ):
        if key in snapshot and snapshot[key] is not None:
            params[key] = snapshot[key]

    raw_blank = snapshot.get("blank_filter")
    if isinstance(raw_blank, Mapping):
        blank_allow = (
            "enabled",
            "preset",
            "solid_std_max",
            "solid_range_max",
            "solid_block_std_max",
            "black_mean_max",
            "black_std_max",
            "white_mean_min",
            "white_std_max",
            "version",
        )
        blank_out = {k: raw_blank[k] for k in blank_allow if k in raw_blank}
        if blank_out:
            params["blank_filter"] = blank_out

    raw_dedup = snapshot.get("dedup")
    if isinstance(raw_dedup, Mapping):
        dedup_allow = ("enabled", "scope", "preset", "max_hamming", "version")
        dedup_out = {k: raw_dedup[k] for k in dedup_allow if k in raw_dedup}
        if dedup_out:
            params["dedup"] = dedup_out

    raw_guardrails = snapshot.get("guardrails")
    if isinstance(raw_guardrails, Mapping):
        gr_allow = (
            "min_box_px",
            "max_box_coverage",
            "full_frame_coverage",
            "full_tile_coverage",
            "nms_iou",
        )
        gr_out = {k: raw_guardrails[k] for k in gr_allow if k in raw_guardrails}
        if gr_out:
            params["guardrails"] = gr_out

    return params


def _build_endpoint_lookup(
    conn: sqlite3.Connection, snapshot: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, str]]:
    names: dict[str, str] = {}
    parsers: dict[str, str] = {}
    for row in conn.execute("SELECT endpoint_id, name, parser_profile FROM endpoints").fetchall():
        eid = str(row["endpoint_id"])
        if row["name"]:
            names[eid] = str(row["name"])
        if row["parser_profile"]:
            parsers[eid] = str(row["parser_profile"])
    for ep in snapshot.get("endpoints") or ():
        if not isinstance(ep, Mapping) or not ep.get("endpoint_id"):
            continue
        eid = str(ep["endpoint_id"])
        if ep.get("name"):
            names[eid] = str(ep["name"])
        if ep.get("parser_profile"):
            parsers[eid] = str(ep["parser_profile"])
    return names, parsers


def build_export_plan_from_snapshot(
    conn: sqlite3.Connection,
    config: Config,
    task_id: str,
    options: ExportOptions = ExportOptions(),
    *,
    on_page: Callable[[int, list[int]], None] | None = None,
    incomplete_review_path: Path | None = None,
) -> ExportPlan:
    """Stream RETAINED non-deleted frames in pages from ONE pinned WAL snapshot."""
    if not safe_path_component(task_id):
        raise TaskNotFoundError(f"任务不存在: {task_id}")

    task_row = conn.execute(
        "SELECT task_id, name, status, snapshot_json FROM tasks WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    if task_row is None:
        raise TaskNotFoundError(f"任务不存在: {task_id}")

    snapshot = json.loads(task_row["snapshot_json"]) if task_row["snapshot_json"] else {}
    task_name = str(task_row["name"])
    task_mode = str(snapshot.get("mode", "DETECTION"))
    require_contract(
        task_mode in ("DETECTION", "CLASSIFICATION"),
        f"Unsupported task mode {task_mode!r}",
    )

    tile_mode = str(snapshot.get("tile_mode", "FULL"))
    planned_views = TILE_COUNTS.get(tile_mode)
    require_contract(planned_views is not None, f"Unsupported tile_mode {tile_mode!r}")
    assert planned_views is not None

    selected_targets = _resolve_selected_targets(snapshot, options.target_ids)
    selected_ids = tuple(target.target_id for target in selected_targets)
    selected_id_set = set(selected_ids)
    selected_target_names = {target.target_id: target.name for target in selected_targets}

    endpoint_names, endpoint_parsers = _build_endpoint_lookup(conn, snapshot)

    deleted_frame_count = int(
        conn.execute(
            """
            SELECT COUNT(*)
            FROM frames
            WHERE task_id = ?
              AND preprocess_status = 'RETAINED'
              AND deleted_by_user = 1
            """,
            (task_id,),
        ).fetchone()[0]
    )

    video_rows = conn.execute(
        "SELECT video_id, source_path, sha256 FROM videos WHERE task_id = ?",
        (task_id,),
    ).fetchall()
    videos_by_id: dict[str, ExportVideo] = {
        str(row["video_id"]): ExportVideo(
            video_id=str(row["video_id"]),
            source_path=str(row["source_path"] or ""),
            sha256=str(row["sha256"] or ""),
        )
        for row in video_rows
    }

    if config.frames_dir.is_symlink():
        raise ExportIntegrityError(f"帧根目录不能为符号链接: {config.frames_dir}")
    frames_root = config.frames_dir.resolve()
    raw_task_frames_dir = config.frames_dir / task_id
    if raw_task_frames_dir.is_symlink():
        raise ExportIntegrityError(f"任务帧目录不能为符号链接: {task_id}")
    task_frames_dir = raw_task_frames_dir.resolve()
    if (
        os.path.commonpath([str(task_frames_dir), str(frames_root)]) != str(frames_root)
        or task_frames_dir == frames_root
    ):
        raise ExportIntegrityError(f"非法的任务帧目录路径: {task_id}")

    stream_review_path: Path | None = (
        Path(incomplete_review_path)
        if incomplete_review_path is not None and options.mode == ExportMode.CVAT_PREANNOTATION
        else None
    )
    review_stream: Any = None
    review_writer: Any = None
    stream_succeeded = False
    if stream_review_path is not None:
        stream_review_path.parent.mkdir(parents=True, exist_ok=True)
        review_stream = stream_review_path.open("w", encoding="utf-8", newline="")
        review_writer = csv.writer(review_stream, lineterminator="\n")
        review_writer.writerow(REVIEW_FIELDS)

    eligible: list[
        tuple[
            ExportFrameInput,
            ExportVideo,
            str,
            dict[str, str],
            tuple[ExportJudgment, ...],
            bool,
            bool,
        ]
    ] = []
    hit_ids: set[str] = set()

    try:
        last_frame_id = 0
        page_index = 0
        while True:
            frame_rows = conn.execute(
                """
                SELECT frame_id, video_id, file_name, target_t_ms, actual_pts_ms, width, height
                FROM frames
                WHERE task_id = ?
                  AND preprocess_status = 'RETAINED'
                  AND deleted_by_user = 0
                  AND frame_id > ?
                ORDER BY frame_id ASC
                LIMIT ?
                """,
                (task_id, last_frame_id, options.page_size),
            ).fetchall()
            if not frame_rows:
                break

            page_frame_ids = [int(row["frame_id"]) for row in frame_rows]
            last_frame_id = page_frame_ids[-1]
            if on_page is not None:
                on_page(page_index, page_frame_ids)
            page_index += 1

            placeholders = ",".join("?" for _ in page_frame_ids)

            # Stream active batches strictly via is_active = 1 for provenance (nodes/parsers).
            nodes_by_frame: dict[int, set[str]] = {}
            parsers_by_frame: dict[int, set[str]] = {}
            batch_cursor = conn.execute(
                f"""
                SELECT frame_id, endpoint_id, actual_model, actual_parser_profile, status
                FROM frame_batches
                WHERE task_id = ?
                  AND is_active = 1
                  AND frame_id IN ({placeholders})
                ORDER BY frame_id ASC, tile_index ASC, batch_index ASC
                """,
                (task_id, *page_frame_ids),
            )
            try:
                for brow in batch_cursor:
                    fid = int(brow["frame_id"])
                    ep_id = str(brow["endpoint_id"]) if brow["endpoint_id"] is not None else None
                    actual_model = str(brow["actual_model"]) if brow["actual_model"] else None
                    actual_parser = (
                        str(brow["actual_parser_profile"])
                        if brow["actual_parser_profile"]
                        else None
                    )
                    if ep_id is not None:
                        nodes_by_frame.setdefault(fid, set()).add(endpoint_names.get(ep_id, ep_id))
                    elif actual_model is not None:
                        nodes_by_frame.setdefault(fid, set()).add(actual_model)
                    if actual_parser is not None:
                        parsers_by_frame.setdefault(fid, set()).add(actual_parser)
                    elif (
                        ep_id is not None
                        and brow["status"] == "SUCCEEDED"
                        and ep_id in endpoint_parsers
                    ):
                        parsers_by_frame.setdefault(fid, set()).add(endpoint_parsers[ep_id])
            finally:
                batch_cursor.close()

            # Stream valid non-suppressed detections STRICTLY joined with active batches.
            boxes_by_frame: dict[int, list[ExportBox]] = {}
            if task_mode == "DETECTION":
                det_cursor = conn.execute(
                    f"""
                    SELECT d.frame_id, d.target_id, d.x, d.y, d.w, d.h
                    FROM detections d
                    JOIN frame_batches fb ON fb.batch_id = d.batch_id AND fb.is_active = 1
                    WHERE d.task_id = ?
                      AND d.frame_id IN ({placeholders})
                      AND d.filtered_reason IS NULL
                      AND d.suppressed_by IS NULL
                    ORDER BY d.frame_id ASC, d.detection_id ASC
                    """,
                    (task_id, *page_frame_ids),
                )
                try:
                    for drow in det_cursor:
                        tid = str(drow["target_id"])
                        if tid not in selected_id_set:
                            continue
                        boxes_by_frame.setdefault(int(drow["frame_id"]), []).append(
                            ExportBox(
                                target_id=tid,
                                xywh=(
                                    float(drow["x"]),
                                    float(drow["y"]),
                                    float(drow["w"]),
                                    float(drow["h"]),
                                ),
                            )
                        )
                finally:
                    det_cursor.close()

            # Stream judgments in lockstep by frame_id and aggregate per frame without retaining
            # raw per-view ExportJudgment grids across frames/pages.
            judgment_cursor = conn.execute(
                f"""
                SELECT j.frame_id, j.tile_index, j.target_id, j.status, j.reason
                FROM target_view_judgments j
                JOIN frame_batches fb ON fb.batch_id = j.batch_id AND fb.is_active = 1
                WHERE j.task_id = ?
                  AND j.frame_id IN ({placeholders})
                ORDER BY j.frame_id ASC, j.target_id ASC, j.tile_index ASC
                """,
                (task_id, *page_frame_ids),
            )
            try:
                next_jrow = judgment_cursor.fetchone()
                for frow in frame_rows:
                    fid = int(frow["frame_id"])
                    frame_judgments: list[ExportJudgment] = []
                    while next_jrow is not None and int(next_jrow["frame_id"]) < fid:
                        next_jrow = judgment_cursor.fetchone()
                    while next_jrow is not None and int(next_jrow["frame_id"]) == fid:
                        tid = str(next_jrow["target_id"])
                        if tid in selected_id_set:
                            frame_judgments.append(
                                _adapt_db_judgment(
                                    tid,
                                    int(next_jrow["tile_index"]),
                                    str(next_jrow["status"]),
                                    next_jrow["reason"],
                                )
                            )
                        next_jrow = judgment_cursor.fetchone()

                    labels, gaps = resolve_frame_judgments(
                        frame_judgments,
                        planned_views,
                        selected_ids,
                        context=f"frame {fid}",
                    )
                    frame_judgments.clear()

                    frame_boxes_raw = boxes_by_frame.pop(fid, ())
                    frame_nodes = nodes_by_frame.pop(fid, ())
                    frame_parsers = parsers_by_frame.pop(fid, ())

                    hits = {tid for tid, value in labels.items() if value == "1"}
                    if not hits:
                        continue
                    if options.mode == ExportMode.STRICT_COMPLETE and gaps:
                        continue

                    video_id = str(frow["video_id"])
                    video = videos_by_id.get(video_id)
                    require_contract(
                        video is not None and bool(video.source_path) and bool(video.video_id),
                        f"frame {fid} has missing video metadata for {video_id!r}",
                    )
                    assert video is not None

                    target_t_ms = int(frow["target_t_ms"])
                    canonical_name = frame_file_name(video.sha256, fid, target_t_ms)
                    db_file_name = str(frow["file_name"])
                    require_contract(
                        safe_path_component(db_file_name) and db_file_name == canonical_name,
                        f"frame {fid} file_name {db_file_name!r} differs from canonical "
                        f"{canonical_name!r}",
                    )

                    width = frow["width"]
                    height = frow["height"]
                    actual_pts_ms = frow["actual_pts_ms"]
                    require_contract(
                        is_valid_int(width, 1)
                        and is_valid_int(height, 1)
                        and (actual_pts_ms is None or type(actual_pts_ms) is int),
                        f"{canonical_name} has invalid dimensions or PTS",
                    )

                    image_path = task_frames_dir / canonical_name
                    require_contract(
                        not image_path.is_symlink()
                        and image_path.is_file()
                        and os.path.commonpath([str(image_path.resolve()), str(task_frames_dir)])
                        == str(task_frames_dir),
                        f"保留帧物理文件缺失或不可读: {canonical_name}",
                    )

                    frame_boxes = tuple(frame_boxes_raw)
                    if task_mode == "DETECTION":
                        for box in frame_boxes:
                            validate_box(box.xywh, (width, height), canonical_name)
                        require_contract(
                            {box.target_id for box in frame_boxes} == hits,
                            f"{canonical_name} must have legal active boxes "
                            "for its PRESENT targets",
                        )

                    frame_has_gaps = bool(gaps)
                    frame_partial = any(labels[gap.target_id] == "1" for gap in gaps)
                    if review_writer is not None:
                        if gaps:
                            review_writer.writerows(
                                (
                                    canonical_name,
                                    gap.target_id,
                                    selected_target_names[gap.target_id],
                                    gap.view_index,
                                    gap.reason,
                                )
                                for gap in gaps
                            )
                        stored_gaps: tuple[ExportJudgment, ...] = ()
                    else:
                        stored_gaps = gaps

                    frame_input = ExportFrameInput(
                        frame_id=fid,
                        video_id=video_id,
                        target_t_ms=target_t_ms,
                        actual_pts_ms=actual_pts_ms,
                        width=width,
                        height=height,
                        image_path=image_path,
                        judgments=(),
                        boxes=frame_boxes,
                        planned_views=planned_views,
                        deleted_by_user=False,
                        model_nodes=tuple(sorted(frame_nodes)),
                        parser_versions=tuple(sorted(frame_parsers)),
                    )
                    hit_ids.update(hits)
                    eligible.append(
                        (
                            frame_input,
                            video,
                            canonical_name,
                            labels,
                            stored_gaps,
                            frame_has_gaps,
                            frame_partial,
                        )
                    )
            finally:
                judgment_cursor.close()

        if review_stream is not None:
            review_stream.flush()
            os.fsync(review_stream.fileno())
            stream_succeeded = True
    finally:
        if review_stream is not None:
            review_stream.close()
            if not stream_succeeded and stream_review_path is not None:
                try:
                    stream_review_path.unlink(missing_ok=True)
                except OSError:
                    pass

    exported_targets = tuple(
        target
        for target in selected_targets
        if not options.omit_zero_hit or target.target_id in hit_ids
    )
    omitted_targets = tuple(
        target for target in selected_targets if target not in exported_targets
    )
    exported_video_count = len({frame.video_id for frame, *_ in eligible})
    export_frames = tuple(
        ExportFrame(
            frame=frame,
            video=video,
            file_name=name,
            split=compute_video_split(video.sha256, exported_video_count, options.split_mode),
            labels=labels,
            gaps=gaps,
            has_gaps=frame_has_gaps,
            has_partial_coverage=frame_partial,
        )
        for frame, video, name, labels, gaps, frame_has_gaps, frame_partial in eligible
    )

    return ExportPlan(
        task_id=task_id,
        task_name=task_name,
        task_mode=task_mode,
        options=options,
        targets=exported_targets,
        omitted_targets=omitted_targets,
        frames=export_frames,
        deleted_frame_count=deleted_frame_count,
        frozen_params=_extract_frozen_task_params(snapshot),
        streamed_incomplete_review_path=stream_review_path,
    )


def _handle_rmtree_error(func: Any, path: str, exc_info: Any) -> None:
    try:
        parent = os.path.dirname(path)
        if parent and os.path.isdir(parent) and not os.path.islink(parent):
            os.chmod(parent, 0o755)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o755)
        # Never chmod regular files: images/ holds hardlinks to immutable 0o444 source frames,
        # and unlinking on Linux only requires write/exec permission on the parent directory.
        func(path)
    except OSError:
        pass


def _cleanup_staging_dir(staging_dir: Path) -> None:
    if staging_dir.is_symlink():
        staging_dir.unlink(missing_ok=True)
    elif staging_dir.exists():
        shutil.rmtree(staging_dir, onerror=_handle_rmtree_error)


def _fsync_directory(
    directory: Path,
) -> tuple[Literal["SYNCED", "UNSUPPORTED", "FAILED"], str | None]:
    """Fsync a directory and report SYNCED only when both open and fsync succeed."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError as exc:
        return ("FAILED", f"打开目录失败 ({directory}): {exc}")
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno in _FSYNC_UNSUPPORTED_ERRNOS:
            return ("UNSUPPORTED", f"文件系统不支持目录 fsync ({directory}): {exc}")
        return ("FAILED", f"目录 fsync 失败 ({directory}): {exc}")
    finally:
        os.close(fd)
    return ("SYNCED", None)


def load_export_durability_records(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Read persisted per-export durability records from internal settings storage."""
    raw = get_setting(conn, EXPORT_DURABILITY_SETTING_KEY, None)
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for export_id, entry in raw.items():
        if isinstance(export_id, str) and isinstance(entry, Mapping):
            result[export_id] = dict(entry)
    return result


def save_export_durability_record(
    database: Database,
    *,
    export_id: str,
    publish_status: str,
    durability_confirmed: bool,
    durability_warning: str | None,
) -> None:
    """Persist per-export durability status lazily under an internal settings key."""
    with database.write_tx() as conn:
        records = load_export_durability_records(conn)
        records[export_id] = {
            "publish_status": publish_status,
            "durability_confirmed": bool(durability_confirmed),
            "durability_warning": durability_warning,
            "updated_at": utc_now(),
        }
        set_setting(conn, EXPORT_DURABILITY_SETTING_KEY, records)


def _normalize_fsync_outcome(
    sync_dir: Path,
) -> tuple[Literal["SYNCED", "UNSUPPORTED", "FAILED"], str | None]:
    try:
        raw = _fsync_directory(sync_dir)
    except OSError as exc:
        if exc.errno in _FSYNC_UNSUPPORTED_ERRNOS:
            return ("UNSUPPORTED", f"文件系统不支持目录 fsync ({sync_dir}): {exc}")
        return ("FAILED", f"目录 fsync 失败 ({sync_dir}): {exc}")
    if raw is None:
        return ("SYNCED", None)
    if isinstance(raw, tuple) and len(raw) == 2:
        status_raw, reason_raw = raw
        if status_raw == "SYNCED":
            return ("SYNCED", None)
        if status_raw == "UNSUPPORTED":
            return ("UNSUPPORTED", str(reason_raw) if reason_raw else str(sync_dir))
        return ("FAILED", str(reason_raw) if reason_raw else str(sync_dir))
    return ("FAILED", f"目录 fsync 返回未知状态 ({sync_dir}): {raw!r}")


def run_task_export(
    *,
    config: Config,
    database: Database,
    task_id: str,
    active_exports: dict[str, int],
    export_lock: threading.Lock,
    options: ExportOptions = ExportOptions(),
    enospc_active: bool = False,
    on_snapshot_page: Callable[[int, list[int]], None] | None = None,
    on_before_publish: Callable[[Path, ExportPlan], None] | None = None,
) -> ExportResult:
    """Execute protected single-snapshot export with staging self-check and atomic publish."""
    from frame_labeler.export.coco import write_coco
    from frame_labeler.export.writers import (
        apply_export_permissions,
        build_export_manifest,
        verify_export_pack,
        write_images,
        write_manifest,
        write_metadata,
    )
    from frame_labeler.export.yolo import write_yolo, write_yolo_zip

    if enospc_active:
        raise LowDiskSpaceError("磁盘已满（ENOSPC），请清理空间后再执行导出")
    if not safe_path_component(task_id):
        raise TaskNotFoundError(f"任务不存在: {task_id}")

    exports_dir = config.exports_dir
    if exports_dir.is_symlink():
        raise ExportIntegrityError(f"导出根目录不能为符号链接: {exports_dir}")
    exports_dir.mkdir(parents=True, exist_ok=True)

    def _decrement_active_export() -> None:
        with export_lock:
            remaining = int(active_exports.get(task_id, 0)) - 1
            if remaining <= 0:
                active_exports.pop(task_id, None)
            else:
                active_exports[task_id] = remaining

    # Hold export_lock across BOTH incrementing active_exports[task_id] AND
    # entering/pinning database.read_snapshot() so export snapshot pinning and
    # DELETE /api/tasks/{task_id} have a strict total order.
    with export_lock:
        active_exports[task_id] = int(active_exports.get(task_id, 0)) + 1
        try:
            snapshot_cm = database.read_snapshot()
            conn = snapshot_cm.__enter__()
        except BaseException:
            remaining = int(active_exports.get(task_id, 0)) - 1
            if remaining <= 0:
                active_exports.pop(task_id, None)
            else:
                active_exports[task_id] = remaining
            raise

    now_dt = datetime.now(timezone.utc)
    created_at = utc_now()
    timestamp = now_dt.strftime("%Y%m%d-%H%M%S")
    short_id = uuid.uuid4().hex[:8]
    export_id = f"export-{timestamp}-{short_id}"
    staging_dir = exports_dir / f".staging-{export_id}"
    final_dir = exports_dir / export_id

    published = False
    staging_created = False
    durability_confirmed = True
    durability_warning: str | None = None
    publish_status = "PUBLISHED"
    try:
        try:
            try:
                min_free_disk_gb = float(
                    get_setting(conn, "min_free_disk_gb", DEFAULT_MIN_FREE_DISK_GB)
                )
                check_export_disk_space(
                    exports_dir, min_free_disk_gb, enospc_active=enospc_active
                )
                incomplete_review_path: Path | None = None
                if options.mode == ExportMode.CVAT_PREANNOTATION:
                    staging_dir.mkdir(mode=0o755, parents=False, exist_ok=False)
                    staging_created = True
                    incomplete_review_path = staging_dir / "incomplete_review.csv"
                plan = build_export_plan_from_snapshot(
                    conn,
                    config,
                    task_id,
                    options,
                    on_page=on_snapshot_page,
                    incomplete_review_path=incomplete_review_path,
                )
            except BaseException:
                if not snapshot_cm.__exit__(*sys.exc_info()):
                    raise
            else:
                snapshot_cm.__exit__(None, None, None)

            if not staging_created:
                staging_dir.mkdir(mode=0o755, parents=False, exist_ok=False)
                staging_created = True

            write_images(staging_dir / "images", plan)
            if plan.task_mode == "DETECTION":
                write_coco(staging_dir, plan)
                write_yolo(staging_dir / "yolo", plan, staging_dir / "images")
                write_yolo_zip(
                    staging_dir / "yolo",
                    staging_dir / "cvat_yolo_ultralytics.zip",
                )

            readme_text = write_metadata(staging_dir, plan)
            manifest = build_export_manifest(
                export_id=export_id,
                created_at=created_at,
                export_dir=final_dir,
                plan=plan,
            )
            write_manifest(staging_dir, manifest)

            if on_before_publish is not None:
                on_before_publish(staging_dir, plan)

            report = verify_export_pack(staging_dir, task_mode=plan.task_mode)
            require_contract(
                bool(report["ok"]),
                "Export self-check failed: " + "; ".join(report["errors"]),
            )

            apply_export_permissions(staging_dir)

            if final_dir.exists() or final_dir.is_symlink():
                raise FileExistsError(final_dir)

            os.replace(staging_dir, final_dir)
            published = True

            walk_errors: list[str] = []
            dirs_to_sync: list[Path] = []
            try:
                for root, _, _ in os.walk(
                    final_dir,
                    topdown=False,
                    onerror=lambda exc: walk_errors.append(str(exc)),
                ):
                    dirs_to_sync.append(Path(root))
            except OSError as exc:
                walk_errors.append(str(exc))
            if final_dir not in dirs_to_sync:
                dirs_to_sync.append(final_dir)
            dirs_to_sync.append(exports_dir)

            failed_reasons: list[str] = list(walk_errors)
            unsupported_reasons: list[str] = []
            for sync_dir in dirs_to_sync:
                sync_status, sync_reason = _normalize_fsync_outcome(sync_dir)
                if sync_status == "FAILED":
                    failed_reasons.append(sync_reason or str(sync_dir))
                elif sync_status == "UNSUPPORTED":
                    unsupported_reasons.append(sync_reason or str(sync_dir))

            if failed_reasons:
                durability_confirmed = False
                publish_status = "PUBLISHED_UNCONFIRMED_DURABILITY"
                durability_warning = (
                    "导出目录已发布，但目录持久化同步失败（durability 未确认）: "
                    f"{failed_reasons[0]}"
                )
                logger.warning(
                    "Export %s published at %s but directory fsync failed: %s",
                    export_id,
                    final_dir,
                    "; ".join(failed_reasons),
                )
            elif unsupported_reasons:
                durability_confirmed = False
                publish_status = "PUBLISHED_UNCONFIRMED_DURABILITY"
                durability_warning = (
                    "导出目录已发布，但当前文件系统不支持目录 fsync 持久化确认"
                    f"（durability 未确认）: {unsupported_reasons[0]}"
                )
                logger.warning(
                    "Export %s published at %s but directory fsync is unsupported: %s",
                    export_id,
                    final_dir,
                    "; ".join(unsupported_reasons),
                )
            else:
                durability_confirmed = True
                publish_status = "PUBLISHED"
                durability_warning = None

            try:
                save_export_durability_record(
                    database,
                    export_id=export_id,
                    publish_status=publish_status,
                    durability_confirmed=durability_confirmed,
                    durability_warning=durability_warning,
                )
            except (OSError, sqlite3.Error) as exc:
                logger.warning(
                    "Export %s published at %s but failed to persist durability status: %s",
                    export_id,
                    final_dir,
                    exc,
                )
        finally:
            if not published and staging_created:
                _cleanup_staging_dir(staging_dir)
    finally:
        _decrement_active_export()

    return ExportResult(
        export_id=export_id,
        export_dir=final_dir,
        manifest=manifest,
        readme_text=readme_text,
        durability_confirmed=durability_confirmed,
        durability_warning=durability_warning,
        publish_status=publish_status,
    )


def list_task_exports(
    exports_dir: Path,
    task_id: str,
    *,
    durability_records: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """List published exports for task_id (newest first), ignoring .staging-* directories."""
    if not safe_path_component(task_id):
        return []
    if not exports_dir.exists() or exports_dir.is_symlink() or not exports_dir.is_dir():
        return []

    items: list[dict[str, Any]] = []
    for entry in exports_dir.iterdir():
        if (
            entry.is_symlink()
            or not entry.is_dir()
            or entry.name.startswith(".staging-")
            or not entry.name.startswith("export-")
        ):
            continue
        manifest_path = entry / "export_manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get("task_id") != task_id:
            continue

        readme_text = ""
        readme_path = entry / "README.txt"
        if not readme_path.is_symlink() and readme_path.is_file():
            try:
                readme_text = readme_path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                readme_text = ""

        export_id = str(manifest.get("export_id") or entry.name)
        durability = (
            durability_records.get(export_id)
            if durability_records is not None
            else None
        )
        if isinstance(durability, Mapping):
            publish_status = str(
                durability.get("publish_status") or "PUBLISHED_UNKNOWN_DURABILITY"
            )
            durability_confirmed = durability.get("durability_confirmed")
            durability_warning = durability.get("durability_warning")
        else:
            publish_status = "PUBLISHED_UNKNOWN_DURABILITY"
            durability_confirmed = None
            durability_warning = None

        items.append(
            {
                **manifest,
                "readme_text": readme_text,
                "publish_status": publish_status,
                "durability_confirmed": durability_confirmed,
                "durability_warning": durability_warning,
            }
        )

    items.sort(
        key=lambda item: (str(item.get("created_at", "")), str(item.get("export_id", ""))),
        reverse=True,
    )
    return items
