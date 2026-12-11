"""Build and audit the phase 0 detection pack without importing frame_labeler.

Phase 2 can pass its frozen snapshot to prepare_export, then call the individual
writers in its staging directory or use write_export_pack for a local pack.
"""

from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import zlib
from collections import Counter, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import BinaryIO, TypeVar
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from PIL import Image, ImageDraw

DEFAULT_SPEC = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/phase0_cvat/sample_spec.json"
)
SPLIT_ALGORITHM_VERSION = "video-sha256-mod10-v1"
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
FILE_NAME = re.compile(r"([0-9a-f]{8})_([1-9][0-9]*)_t(0|[1-9][0-9]*)\.jpg")
SHA256 = re.compile(r"[0-9a-f]{64}")
XYWH = tuple[float, float, float, float]
T = TypeVar("T")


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


@dataclass(frozen=True)
class Target:
    target_id: str
    name: str


@dataclass(frozen=True)
class Video:
    video_id: str
    source_path: str
    sha256: str


@dataclass(frozen=True)
class Box:
    target_id: str
    xywh: XYWH


@dataclass(frozen=True)
class Judgment:
    """One planned view. Adapt POSITIVE/NEGATIVE to PRESENT/ABSENT at input."""

    target_id: str
    view_index: int
    status: JudgmentStatus
    reason: str | None = None


@dataclass(frozen=True)
class Frame:
    frame_id: int
    video_id: str
    target_t_ms: int
    actual_pts_ms: int | None
    width: int
    height: int
    image_path: Path
    judgments: tuple[Judgment, ...]
    boxes: tuple[Box, ...]
    planned_views: int = 1
    deleted_by_user: bool = False
    model_nodes: tuple[str, ...] = ()
    parser_versions: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExportConfig:
    mode: ExportMode = ExportMode.CVAT_PREANNOTATION
    omit_zero_hit: bool = True
    split_mode: SplitMode = SplitMode.NONE
    prefer_hardlinks: bool = True


@dataclass(frozen=True)
class ExportFrame:
    frame: Frame
    video: Video
    file_name: str
    split: str
    labels: dict[str, str]
    gaps: tuple[Judgment, ...]

    @property
    def partial_coverage(self) -> bool:
        return any(self.labels[gap.target_id] == "1" for gap in self.gaps)


@dataclass(frozen=True)
class ExportPlan:
    config: ExportConfig
    targets: tuple[Target, ...]
    omitted_targets: tuple[Target, ...]
    frames: tuple[ExportFrame, ...]
    deleted_frame_count: int

    @property
    def subsets(self) -> tuple[str, ...]:
        return (
            ("train", "val")
            if self.config.split_mode == SplitMode.VIDEO_HASH_80_20
            else ("all",)
        )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _unique(items: Iterable[T], description: str) -> set[T]:
    seen = set()
    for item in items:
        _require(item not in seen, f"Duplicate {description} {item!r}")
        seen.add(item)
    return seen


def _valid_targets(targets: Sequence[Target]) -> None:
    _unique((target.target_id for target in targets), "target ID")
    _unique((target.name for target in targets), "target name")
    for target in targets:
        _require(
            isinstance(target.target_id, str)
            and bool(target.target_id.strip())
            and isinstance(target.name, str)
            and bool(target.name.strip())
            and target.name not in LABEL_FIELDS,
            f"Invalid target {target!r}",
        )


def _integer(value: int, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _validate_box(xywh: XYWH, size: tuple[int, int] | None, context: str) -> None:
    _require(
        isinstance(xywh, (list, tuple))
        and len(xywh) == 4
        and all(type(v) in (int, float) and math.isfinite(v) for v in xywh),
        f"{context} has invalid box {xywh!r}",
    )
    x, y, width, height = xywh
    _require(
        width > 0 and height > 0 and math.isfinite(width * height),
        f"{context} has empty or invalid box {xywh!r}",
    )
    if size is None:
        return
    img_w, img_h = size
    eps = 1e-9
    _require(
        0 <= x <= img_w
        and 0 <= y <= img_h
        and x + width <= img_w + eps
        and y + height <= img_h + eps,
        f"{context} has out-of-bounds box {xywh!r} for {size}",
    )


def frame_file_name(video_sha256: str, frame_id: int, target_t_ms: int) -> str:
    """Return the canonical name derived from target time and the global frame ID."""
    _require(
        bool(SHA256.fullmatch(video_sha256)), f"Invalid video SHA-256 {video_sha256!r}"
    )
    _require(
        _integer(frame_id, 1) and _integer(target_t_ms),
        "Invalid frame ID or target time",
    )
    return f"{video_sha256[:8]}_{frame_id}_t{target_t_ms}.jpg"


def _video_split(video_sha256: str, video_count: int, mode: SplitMode) -> str:
    if mode == SplitMode.NONE:
        return "all"
    return "train" if video_count == 1 or int(video_sha256[:8], 16) % 10 < 8 else "val"


def _resolve_frame(
    frame: Frame,
    selected_ids: Sequence[str],
) -> tuple[dict[str, str], tuple[Judgment, ...]]:
    records = {}
    _require(
        _integer(frame.planned_views, 1),
        f"Invalid planned views for frame {frame.frame_id}",
    )
    for judgment in frame.judgments:
        if judgment.target_id not in selected_ids:
            continue
        key = (judgment.target_id, judgment.view_index)
        _require(
            key not in records
            and _integer(judgment.view_index)
            and judgment.view_index < frame.planned_views,
            f"Invalid view judgment {key}",
        )
        _require(
            not (
                judgment.status == JudgmentStatus.ABSENT
                and (judgment.reason or "").startswith("FILTERED_ONLY")
            ),
            f"Filtered-only judgment cannot be ABSENT for view {key}",
        )
        records[key] = judgment

    labels, gaps = {}, []
    for target_id in selected_ids:
        present = False
        gap_count = len(gaps)
        for view in range(frame.planned_views):
            judgment = records.get((target_id, view))
            if judgment is None:
                gaps.append(
                    Judgment(target_id, view, JudgmentStatus.UNJUDGED, "MISSING_VIEW")
                )
                continue
            status = JudgmentStatus(judgment.status)
            if status == JudgmentStatus.PRESENT:
                present = True
            elif status in (JudgmentStatus.UNJUDGED, JudgmentStatus.FILTERED_ONLY):
                reason = judgment.reason or status.value
                if (
                    status == JudgmentStatus.FILTERED_ONLY
                    and judgment.reason
                    and not reason.startswith("FILTERED_ONLY:")
                ):
                    reason = f"FILTERED_ONLY:{reason}"
                gaps.append(Judgment(target_id, view, status, reason))
        labels[target_id] = "1" if present else ("" if len(gaps) > gap_count else "0")
    return labels, tuple(gaps)


def prepare_export(
    targets: Iterable[Target],
    videos: Iterable[Video],
    frames: Iterable[Frame],
    config: ExportConfig = ExportConfig(),
) -> ExportPlan:
    """Select frames, order classes by selected-target order and assign video splits."""
    targets = tuple(targets)
    videos = tuple(videos)
    _valid_targets(targets)
    _unique((video.video_id for video in videos), "video ID")
    videos_by_id = {video.video_id: video for video in videos}
    frames = sorted(frames, key=lambda frame: frame.frame_id)
    _unique((frame.frame_id for frame in frames), "global frame ID")
    mode, split_mode = ExportMode(config.mode), SplitMode(config.split_mode)
    selected_ids = tuple(target.target_id for target in targets)

    eligible = []
    hit_ids = set()
    for frame in frames:
        if frame.deleted_by_user:
            continue
        labels, gaps = _resolve_frame(frame, selected_ids)
        hits = {target_id for target_id, value in labels.items() if value == "1"}
        if not hits or (mode == ExportMode.STRICT_COMPLETE and gaps):
            continue
        video = videos_by_id[frame.video_id]
        name = frame_file_name(video.sha256, frame.frame_id, frame.target_t_ms)
        _require(
            bool(video.source_path) and bool(video.video_id),
            f"{name} has no video metadata",
        )
        _require(
            _integer(frame.width, 1)
            and _integer(frame.height, 1)
            and (frame.actual_pts_ms is None or type(frame.actual_pts_ms) is int),
            f"{name} has invalid dimensions or PTS",
        )
        selected_boxes = [box for box in frame.boxes if box.target_id in labels]
        for box in selected_boxes:
            _validate_box(box.xywh, (frame.width, frame.height), name)
        _require(
            {box.target_id for box in selected_boxes} == hits,
            f"{name} must have legal boxes for exactly its PRESENT targets",
        )
        hit_ids.update(hits)
        eligible.append((frame, video, name, labels, gaps))

    exported = tuple(
        t for t in targets if not config.omit_zero_hit or t.target_id in hit_ids
    )
    video_count = len({frame.video_id for frame, *_ in eligible})
    return ExportPlan(
        config,
        exported,
        tuple(t for t in targets if t not in exported),
        tuple(
            ExportFrame(
                frame,
                video,
                name,
                _video_split(video.sha256, video_count, split_mode),
                labels,
                gaps,
            )
            for frame, video, name, labels, gaps in eligible
        ),
        sum(frame.deleted_by_user for frame in frames),
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _write_json(path: Path, value: object) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_csv(path: Path, fields: Sequence[str], rows: Iterable[Sequence]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(fields)
        writer.writerows(rows)


def _copy_image(source: Path, destination: Path, prefer_hardlinks: bool) -> None:
    if prefer_hardlinks:
        try:
            os.link(source, destination)
            return
        except OSError as exc:
            if exc.errno not in (
                errno.EXDEV,
                errno.EPERM,
                errno.EACCES,
                errno.ENOSYS,
                errno.ENOTSUP,
                errno.EMLINK,
            ):
                raise
    shutil.copy2(source, destination)


def write_images(images_dir: Path, plan: ExportPlan) -> None:
    """Materialize the immutable source JPEGs."""
    images_dir.mkdir()
    for item in plan.frames:
        _copy_image(
            item.frame.image_path,
            images_dir / item.file_name,
            plan.config.prefer_hardlinks,
        )


def write_coco(pack_dir: Path, plan: ExportPlan) -> None:
    """Write the full COCO index and, when enabled, both split indexes."""
    category_ids = {
        target.target_id: index for index, target in enumerate(plan.targets, 1)
    }
    dataset = {
        "info": {"description": "frame-labeler detection export", "version": "1.0"},
        "licenses": [],
        "categories": [
            {"id": category_ids[t.target_id], "name": t.name} for t in plan.targets
        ],
        "images": [],
        "annotations": [],
    }
    split_ids = {split: set() for split in plan.subsets}
    for item in plan.frames:
        frame = item.frame
        split_ids[item.split].add(frame.frame_id)
        dataset["images"].append(
            {
                "id": frame.frame_id,
                "file_name": item.file_name,
                "width": frame.width,
                "height": frame.height,
            }
        )
        for box in frame.boxes:
            if box.target_id in category_ids:
                dataset["annotations"].append(
                    {
                        "id": len(dataset["annotations"]) + 1,
                        "image_id": frame.frame_id,
                        "category_id": category_ids[box.target_id],
                        "bbox": box.xywh,
                        "area": box.xywh[2] * box.xywh[3],
                        "iscrowd": 0,
                        "segmentation": [],
                    }
                )
    _write_json(pack_dir / "annotations_coco.json", dataset)
    if plan.subsets != ("all",):
        for subset, ids in split_ids.items():
            _write_json(
                pack_dir / f"annotations_coco_{subset}.json",
                {
                    **dataset,
                    "images": [
                        image for image in dataset["images"] if image["id"] in ids
                    ],
                    "annotations": [
                        ann for ann in dataset["annotations"] if ann["image_id"] in ids
                    ],
                },
            )


def _yolo_image_path(file_name: str, split: str) -> PurePosixPath:
    # The CVAT importer expects an images/<subset>/ prefix even without a split.
    return PurePosixPath("images", "train" if split == "all" else split, file_name)


def _yolo_label_path(image_path: PurePosixPath) -> PurePosixPath:
    parts = list(image_path.parts)
    _require(
        "images" in parts[:-1], f"YOLO image path has no images directory: {image_path}"
    )
    parts[parts.index("images")] = "labels"
    return PurePosixPath(*parts).with_suffix(".txt")


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def write_yolo(yolo_dir: Path, plan: ExportPlan, images_dir: Path) -> None:
    """Write the YOLO tree and relative subset manifests using the COCO source images."""
    class_ids = {target.target_id: index for index, target in enumerate(plan.targets)}
    manifests: dict[str, list[str]] = {subset: [] for subset in plan.subsets}
    yolo_dir.mkdir()
    (yolo_dir / "images").mkdir()
    (yolo_dir / "labels").mkdir()
    for item in plan.frames:
        frame = item.frame
        image_path = _yolo_image_path(item.file_name, item.split)
        label_path = _yolo_label_path(image_path)
        manifests[item.split].append(f"./{image_path.as_posix()}")
        (yolo_dir / image_path.parent).mkdir(parents=True, exist_ok=True)
        (yolo_dir / label_path.parent).mkdir(parents=True, exist_ok=True)
        _copy_image(
            images_dir / item.file_name,
            yolo_dir / image_path,
            plan.config.prefer_hardlinks,
        )
        rows = []
        for box in frame.boxes:
            if box.target_id in class_ids:
                x, y, w, h = box.xywh
                coords = (
                    (x + w / 2) / frame.width,
                    (y + h / 2) / frame.height,
                    w / frame.width,
                    h / frame.height,
                )
                rows.append(
                    f"{class_ids[box.target_id]} "
                    + " ".join(f"{v:.17g}" for v in coords)
                )
        _write_text(yolo_dir / label_path, "".join(f"{row}\n" for row in rows))

    yaml = ["path: ./"]
    for subset, paths in manifests.items():
        key = "train" if subset == "all" else subset
        yaml.append(f"{key}: {key}.txt")
        _write_text(yolo_dir / f"{key}.txt", "".join(f"{path}\n" for path in paths))
    yaml.append(f"nc: {len(class_ids)}")
    yaml.append("names:" if class_ids else "names: {}")
    yaml.extend(
        f"  {index}: {_yaml_quote(target.name)}" for index, target in enumerate(plan.targets)
    )
    _write_text(yolo_dir / "data.yaml", "\n".join(yaml) + "\n")


def _is_yaml_illegal_char(ch: str) -> bool:
    code = ord(ch)
    return (
        code == 0x7F
        or 0x80 <= code <= 0x9F
        or code in (0x2028, 0x2029, 0xFFFE, 0xFFFF)
    )


def _yaml_quote(value: str) -> str:
    """Emit a double-quoted YAML scalar safe against PyYAML/YAML 1.1+ illegal characters."""
    escaped = _json(value)
    return "".join(f"\\u{ord(ch):04x}" if _is_yaml_illegal_char(ch) else ch for ch in escaped)


def _split_lines_lf(text: str) -> list[str]:
    """Split text strictly on LF/CRLF/CR so Unicode line separators never break YAML lines."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def write_yolo_zip(yolo_dir: Path, zip_path: Path) -> None:
    """Archive the exact YOLO tree relative to its root."""
    with ZipFile(zip_path, "x", compression=ZIP_DEFLATED) as archive:
        for path in sorted(yolo_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(yolo_dir).as_posix())


def write_metadata(pack_dir: Path, plan: ExportPlan) -> None:
    """Write class mapping, judgment/review CSVs, provenance and the pack README."""
    targets = plan.targets
    _write_json(
        pack_dir / "class_map.json",
        {
            "exported_classes": [
                {
                    "yolo_class_id": i,
                    "coco_category_id": i + 1,
                    "target_id": target.target_id,
                    "name": target.name,
                }
                for i, target in enumerate(targets)
            ],
            "omitted_zero_hit_targets": [
                {"target_id": target.target_id, "name": target.name}
                for target in plan.omitted_targets
            ],
            "split_algorithm_version": SPLIT_ALGORITHM_VERSION,
            "split_mode": SplitMode(plan.config.split_mode).value,
            "mode": ExportMode(plan.config.mode).value,
            "omit_zero_hit": plan.config.omit_zero_hit,
        },
    )
    _write_csv(
        pack_dir / "labels.csv",
        (*LABEL_FIELDS, *(t.name for t in targets)),
        (
            (
                item.file_name,
                item.split,
                item.video.video_id,
                int(item.partial_coverage),
                *(item.labels[t.target_id] for t in targets),
            )
            for item in plan.frames
        ),
    )
    _write_csv(
        pack_dir / "sources.csv",
        SOURCE_FIELDS,
        (
            (
                item.file_name,
                item.video.video_id,
                item.video.source_path,
                item.video.sha256,
                item.frame.target_t_ms,
                item.frame.actual_pts_ms,
                item.frame.width,
                item.frame.height,
                _json(
                    [t.target_id for t in targets if item.labels[t.target_id] == "1"]
                ),
                _json(item.frame.model_nodes),
                _json(item.frame.parser_versions),
            )
            for item in plan.frames
        ),
    )
    if plan.config.mode == ExportMode.CVAT_PREANNOTATION:
        names = {t.target_id: t.name for t in (*targets, *plan.omitted_targets)}
        _write_csv(
            pack_dir / "incomplete_review.csv",
            REVIEW_FIELDS,
            (
                (
                    item.file_name,
                    gap.target_id,
                    names[gap.target_id],
                    gap.view_index,
                    gap.reason,
                )
                for item in plan.frames
                for gap in item.gaps
            ),
        )

    counts = Counter(item.split for item in plan.frames)
    box_counts = Counter(
        box.target_id for item in plan.frames for box in item.frame.boxes
    )
    lines = [
        "CVAT 往返状态 UNVERIFIED（仅静态校验，待目标实例导入再导出）",
        f"导出模式 {ExportMode(plan.config.mode).value}",
        f"导出帧数 {len(plan.frames)}",
        f"覆盖不完整帧数 {sum(bool(item.gaps) for item in plan.frames)}",
        f"人工删除帧数 {plan.deleted_frame_count}",
        f"忽略零命中目标 {plan.config.omit_zero_hit}",
        f"分片模式 {SplitMode(plan.config.split_mode).value}（{SPLIT_ALGORITHM_VERSION}）",
        "分片帧数 " + ", ".join(f"{split}={counts[split]}" for split in plan.subsets),
        "annotations_coco.json 对应 images/ 内全部图像。",
        "导入 COCO 时先用 images/ 建立图像任务，再上传 annotations_coco.json。",
        "YOLO 可使用 yolo/，或上传 cvat_yolo_ultralytics.zip（Ultralytics YOLO Detection 1.0）。",
        "labels.csv 的 partial_coverage 表示至少一个命中目标仍存在未完成视图。",
        "sources.csv 的 hit_targets 保存目标 ID，actual_pts_ms 留空表示 PTS 未知。",
    ]
    if plan.config.mode == ExportMode.CVAT_PREANNOTATION:
        lines.append(
            "预标注包保留已有有效框。请按 incomplete_review.csv 复核未覆盖的目标及视图。"
        )
    else:
        lines.append(
            "严格包保证所选目标 × 计划视图的模型覆盖。用于训练前仍需人工复核或 CVAT 精修。"
        )
    if plan.subsets != ("all",):
        lines.extend(
            f"annotations_coco_{split}.json 对应 labels.csv 中 split={split} 的 images/ 子集。"
            for split in plan.subsets
        )
        if len({item.video.video_id for item in plan.frames}) == 1:
            lines.append("单视频全部进入 train。")
    else:
        lines.append(
            "YOLO 的 train.txt 列出 images/train/ 中的整包图像，CSV 分片为 all。"
        )
    for target in targets:
        hits = sum(item.labels[target.target_id] == "1" for item in plan.frames)
        lines.append(
            f"类别 {target.name} 命中帧数 {hits}，框数 {box_counts[target.target_id]}"
        )
    lines.append(
        "模型节点 "
        + _json(sorted({node for f in plan.frames for node in f.frame.model_nodes}))
    )
    lines.append(
        "解析器版本 "
        + _json(sorted({v for f in plan.frames for v in f.frame.parser_versions}))
    )
    _write_text(pack_dir / "README.txt", "\n".join(lines) + "\n")


def write_export_pack(pack_dir: Path, plan: ExportPlan) -> Path:
    """Stage and check a new pack before publishing it to a previously unused path."""
    pack_dir = Path(pack_dir)
    if pack_dir.exists() or pack_dir.is_symlink():
        raise FileExistsError(pack_dir)
    pack_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=pack_dir.parent) as temp:
        stage = Path(temp) / "pack"
        stage.mkdir()
        write_images(stage / "images", plan)
        write_coco(stage, plan)
        write_yolo(stage / "yolo", plan, stage / "images")
        write_yolo_zip(stage / "yolo", stage / "cvat_yolo_ultralytics.zip")
        write_metadata(stage, plan)
        report = verify_cvat_pack_static(stage)
        _require(report["ok"], "Static checks failed: " + ", ".join(report["errors"]))
        if pack_dir.exists() or pack_dir.is_symlink():
            raise FileExistsError(pack_dir)
        stage.rename(pack_dir)
    return pack_dir


@dataclass
class _Detections:
    categories: dict[int, str]
    sizes: dict[str, tuple[int, int] | None]
    boxes: dict[str, list[tuple[int, XYWH]]]


def _read_coco(path: Path, *, strict: bool = False) -> _Detections:
    dataset = _read_json(path)
    if strict:
        _require(
            isinstance(dataset["info"], dict) and isinstance(dataset["licenses"], list),
            f"{path.name} requires COCO info and licenses",
        )
    categories, names, sizes, boxes = {}, {}, {}, {}
    for collection in ("categories", "images", "annotations"):
        _require(
            isinstance(dataset[collection], list), f"{path.name} invalid {collection}"
        )
        _unique(
            (entry["id"] for entry in dataset[collection]),
            f"{path.name} {collection} ID",
        )
    for entry in dataset["categories"]:
        _require(
            _integer(entry["id"])
            and isinstance(entry["name"], str)
            and bool(entry["name"]),
            f"{path.name} invalid category {entry!r}",
        )
        categories[entry["id"]] = entry["name"]
    _unique(categories.values(), f"{path.name} category name")
    for entry in dataset["images"]:
        image_id, name = entry["id"], entry["file_name"]
        size = (entry["width"], entry["height"])
        _require(
            isinstance(name, str) and bool(name) and name not in sizes,
            f"{path.name} invalid or duplicate file_name {name!r}",
        )
        _require(
            _integer(image_id) and all(_integer(v, 1) for v in size),
            f"{path.name} invalid image ID or dimensions for {name}",
        )
        names[image_id], sizes[name], boxes[name] = name, size, []
    for entry in dataset["annotations"]:
        category, image_id = entry["category_id"], entry["image_id"]
        _require(
            _integer(entry["id"])
            and _integer(category)
            and category in categories
            and _integer(image_id)
            and image_id in names,
            f"{path.name} invalid annotation IDs",
        )
        name, xywh = names[image_id], entry["bbox"]
        _validate_box(xywh, sizes[name] if strict else None, f"{path.name} {name}")
        if strict:
            _require(
                type(entry["area"]) in (int, float)
                and entry["area"] == xywh[2] * xywh[3]
                and entry["iscrowd"] == 0
                and entry["segmentation"] == [],
                f"{path.name} invalid area, iscrowd or segmentation for {name}",
            )
        boxes[name].append((category, tuple(xywh)))
    return _Detections(categories, sizes, boxes)


def _safe_posix_path(value: str) -> PurePosixPath:
    value = value.removeprefix("./")
    _require(
        bool(value)
        and "\\" not in value
        and "\0" not in value
        and all(part not in ("", ".", "..") for part in value.split("/"))
        and not re.match(r"^[a-zA-Z]:", value),
        f"Unsafe YOLO path {value!r}",
    )
    return PurePosixPath(value)


def _yaml_scalar(value: str) -> str:
    if value.startswith('"'):
        return json.loads(value)
    if value.startswith("'"):
        _require(value.endswith("'"), f"Invalid YAML scalar {value!r}")
        return value[1:-1].replace("''", "'")
    return value


def _read_yolo_yaml(text: str) -> tuple[dict[str, str], dict[int, str]]:
    """Read CVAT's scalar keys and block names mapping/sequence without a YAML dependency."""
    _require(
        not any(_is_yaml_illegal_char(ch) for ch in text),
        "YOLO data.yaml contains unescaped YAML-illegal control or line-separator characters",
    )
    options, names = {}, {}
    reading_names = False
    for line in _split_lines_lf(text):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        # Skip comments outside quoted strings, including quotes escaped inside names.
        line = re.sub(
            r"""("(?:\\.|[^"\\])*"|'(?:''|[^'])*')|\s+#.*$""",
            lambda match: match[1] or "",
            line,
        ).rstrip()
        if reading_names and (line[0].isspace() or line.startswith("- ")):
            entry = line.strip()
            if entry.startswith("- "):
                index, name = len(names), _yaml_scalar(entry[2:].strip())
            else:
                key, name = entry.split(":", 1)
                index, name = int(_yaml_scalar(key.strip())), _yaml_scalar(name.strip())
            _require(index not in names, f"Duplicate YOLO class index {index}")
            names[index] = name
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        _require(key not in options, f"Duplicate YOLO YAML key {key}")
        options[key] = _yaml_scalar(value)
        reading_names = key == "names" and not value
        if key == "names" and value:
            items = json.loads(value)
            _require(isinstance(items, (dict, list)), "Invalid flow-style YOLO names")
            entries = items.items() if isinstance(items, dict) else enumerate(items)
            for index, name in entries:
                index = int(index)
                _require(index not in names, f"Duplicate YOLO class index {index}")
                names[index] = name
    _require(
        "names" in options
        and set(names) == set(range(len(names)))
        and all(isinstance(name, str) and bool(name) for name in names.values()),
        "YOLO names must have consecutive 0-based class indexes and nonempty names",
    )
    _unique(names.values(), "YOLO class name")
    if "nc" in options:
        _require(int(options["nc"]) == len(names), "YOLO nc differs from names count")
    return options, names


def _archive_files(archive: ZipFile) -> set[PurePosixPath]:
    members, files = [], set()
    for entry in archive.infolist():
        raw_path = entry.orig_filename.removesuffix("/")
        path = _safe_posix_path(raw_path)
        _require(
            path.as_posix() == raw_path, f"Noncanonical ZIP member {entry.filename!r}"
        )
        members.append(path)
        if not entry.is_dir():
            files.add(path)
    _unique(members, "ZIP member")
    return files


def _image_size(path: Path | BinaryIO, *, jpeg: bool = True) -> tuple[int, int]:
    with Image.open(path) as image:
        _require(not jpeg or image.format == "JPEG", "Exported images must be JPEG")
        image.load()
        return image.size


def _yolo_boxes(
    text: str,
    categories: dict[int, str],
    size: tuple[int, int],
    label_path: PurePosixPath,
    *,
    strict: bool,
) -> list[tuple[int, XYWH]]:
    boxes = []
    width, height = size
    for row in _split_lines_lf(text):
        if not row.strip():
            continue
        parts = row.split()
        _require(len(parts) == 5, f"{label_path} requires five detection columns")
        cls = int(parts[0])
        cx, cy, bw, bh = map(float, parts[1:])
        _require(
            cls in categories
            and all(0 <= v <= 1 for v in (cx, cy, bw, bh))
            and bw > 0
            and bh > 0,
            f"{label_path} has invalid YOLO class or normalized box",
        )
        # Derived corners can differ by a few ULPs at the image boundary.
        if strict:
            _require(
                cx - bw / 2 >= -1e-12
                and cy - bh / 2 >= -1e-12
                and cx + bw / 2 <= 1 + 1e-12
                and cy + bh / 2 <= 1 + 1e-12,
                f"{label_path} has a YOLO box extending beyond the image",
            )
        boxes.append(
            (
                cls,
                (
                    (cx - bw / 2) * width,
                    (cy - bh / 2) * height,
                    bw * width,
                    bh * height,
                ),
            )
        )
    return boxes


def _read_yolo(
    files: set[PurePosixPath],
    read_text: Callable[[PurePosixPath], str],
    read_size: Callable[[PurePosixPath], tuple[int, int]],
    expected_sizes: dict[str, tuple[int, int] | None],
    splits: dict[str, set[PurePosixPath]] | None = None,
) -> _Detections:
    options, categories = _read_yolo_yaml(read_text(PurePosixPath("data.yaml")))
    root_value = options.get("path", "./")
    root = (
        PurePosixPath() if root_value in (".", "./") else _safe_posix_path(root_value)
    )
    images = {
        path
        for path in files
        if "images" in path.parts[:-1]
        and path.suffix.lower()
        in (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff")
    }
    listed, manifests = [], set()
    subset_keys = {"train", "val", "test"} & options.keys()
    _require(
        splits is None or subset_keys == splits.keys(),
        "YOLO YAML subsets differ from labels.csv splits",
    )
    for subset in ("train", "val", "test"):
        if subset not in options:
            continue
        reference = root / _safe_posix_path(options[subset])
        if reference.suffix == ".txt":
            manifests.add(reference)
            paths = [
                root / _safe_posix_path(line.strip())
                for line in _split_lines_lf(read_text(reference))
                if line.strip()
            ]
        else:
            paths = sorted(path for path in images if path.is_relative_to(reference))
        if splits is not None:
            _require(
                reference == PurePosixPath(f"{subset}.txt")
                and set(paths) == splits[subset],
                f"YOLO {subset} manifest differs from labels.csv",
            )
        listed.extend(paths)
    if subset_keys or splits is not None:
        image_paths = _unique(listed, "YOLO manifest image")
        _require(images <= image_paths, "YOLO contains images outside its manifests")
    else:
        image_paths = images

    sizes, boxes = {}, {}
    label_paths = {_yolo_label_path(path) for path in image_paths}
    _unique((path.name for path in image_paths), "YOLO image basename")
    _require(len(label_paths) == len(image_paths), "YOLO images share a label path")
    actual_labels = {
        p for p in files if p.suffix == ".txt" and "labels" in p.parts[:-1]
    }
    _require(actual_labels <= label_paths, "YOLO contains orphan label files")
    if splits is not None:
        _require(
            image_paths == images
            and label_paths == actual_labels
            and files
            == images | label_paths | manifests | {PurePosixPath("data.yaml")},
            "YOLO images, labels, manifests or data.yaml do not match the pack layout",
        )
    for path in sorted(image_paths):
        size = read_size(path) if path in images else expected_sizes.get(path.name)
        sizes[path.name] = size
        label = _yolo_label_path(path)
        boxes[path.name] = (
            _yolo_boxes(
                read_text(label), categories, size, label, strict=splits is not None
            )
            if size is not None and label in files
            else []
        )
    return _Detections(categories, sizes, boxes)


def _rows(path: Path, columns: Sequence[str]) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        _require(
            next(reader, None) == list(columns),
            f"{path.name} columns differ from contract",
        )
        rows = []
        for row in reader:
            _require(
                len(row) == len(columns),
                f"{path.name}:{reader.line_num} invalid row width",
            )
            rows.append(dict(zip(columns, row)))
    return rows


def _frame_rows(
    path: Path,
    columns: Sequence[str],
    names: set[str],
) -> dict[str, dict[str, str]]:
    rows = _rows(path, columns)
    ids = _unique((row["file_name"] for row in rows), f"{path.name} file_name")
    _require(ids == names, f"{path.name} frame set differs from images/")
    return {row["file_name"]: row for row in rows}


def _read_class_map(pack_dir: Path) -> tuple[dict, list[Target], list[Target]]:
    mapping = _read_json(pack_dir / "class_map.json")
    _require(
        isinstance(mapping["exported_classes"], list)
        and isinstance(mapping["omitted_zero_hit_targets"], list),
        "class_map.json requires arrays for exported and omitted classes",
    )
    exported = []
    for index, entry in enumerate(mapping["exported_classes"]):
        _require(
            type(entry["yolo_class_id"]) is int
            and entry["yolo_class_id"] == index
            and type(entry["coco_category_id"]) is int
            and entry["coco_category_id"] == index + 1,
            "class_map.json ID sequences must start at 0 for YOLO and 1 for COCO",
        )
        exported.append(Target(entry["target_id"], entry["name"]))
    omitted = [
        Target(t["target_id"], t["name"]) for t in mapping["omitted_zero_hit_targets"]
    ]
    _valid_targets(exported + omitted)
    _require(
        mapping["split_algorithm_version"] == SPLIT_ALGORITHM_VERSION
        and type(mapping["omit_zero_hit"]) is bool
        and (mapping["omit_zero_hit"] or not omitted),
        "class_map.json split version or omit_zero_hit metadata is inconsistent",
    )
    return mapping, exported, omitted


def _validate_csvs(
    pack_dir: Path,
    mapping: dict,
    targets: list[Target],
    omitted: list[Target],
    coco: _Detections,
) -> tuple[SplitMode, dict[str, str]]:
    sizes = coco.sizes
    labels = _frame_rows(
        pack_dir / "labels.csv", (*LABEL_FIELDS, *(t.name for t in targets)), set(sizes)
    )
    sources = _frame_rows(pack_dir / "sources.csv", SOURCE_FIELDS, set(sizes))
    mode, split_mode = ExportMode(mapping["mode"]), SplitMode(mapping["split_mode"])
    review_path = pack_dir / "incomplete_review.csv"
    reviewed: dict[str, set[str]] = {name: set() for name in sizes}
    all_targets = {target.target_id: target.name for target in targets + omitted}
    if mode == ExportMode.CVAT_PREANNOTATION:
        review_rows = _rows(review_path, REVIEW_FIELDS)
        _unique(
            (
                (row["file_name"], row["target_id"], int(row["view_index"]))
                for row in review_rows
            ),
            "incomplete_review.csv frame/target/view",
        )
        for row in review_rows:
            _require(
                row["file_name"] in sizes
                and row["target_id"] in all_targets
                and all_targets[row["target_id"]] == row["target_name"]
                and bool(row["reason"])
                and int(row["view_index"]) >= 0,
                "Invalid incomplete_review.csv entry",
            )
            reviewed[row["file_name"]].add(row["target_id"])
    else:
        _require(
            not review_path.exists(),
            "Strict packs cannot contain incomplete_review.csv",
        )

    videos, seen_hits, splits = {}, set(), {}
    video_count = len({row["video_id"] for row in sources.values()})
    for name, (width, height) in sizes.items():
        label, source = labels[name], sources[name]
        match = FILE_NAME.fullmatch(name)
        _require(match is not None, f"Invalid canonical frame name {name}")
        video_id, sha, video_path = (
            source["video_id"],
            source["video_sha256"],
            source["source_video_path"],
        )
        target_ms = int(source["target_t_ms"])
        _require(
            frame_file_name(sha, int(match[2]), target_ms) == name
            and label["video_id"] == video_id
            and bool(video_id)
            and bool(video_path),
            f"sources.csv video identity or target time differs for {name}",
        )
        _require(
            videos.setdefault(video_id, (sha, video_path)) == (sha, video_path),
            f"sources.csv inconsistent video provenance for {video_id}",
        )
        _require(
            (int(source["width"]), int(source["height"])) == (width, height)
            and (
                source["actual_pts_ms"] == ""
                or re.fullmatch(r"-?\d+", source["actual_pts_ms"])
            ),
            f"sources.csv invalid image size or PTS for {name}",
        )
        for field in ("model_nodes", "parser_versions"):
            values = json.loads(source[field])
            _require(
                isinstance(values, list) and all(isinstance(v, str) for v in values),
                f"sources.csv invalid {field} for {name}",
            )
        split = splits[name] = _video_split(sha, video_count, split_mode)
        _require(label["split"] == split, f"labels.csv incorrect split for {name}")
        hits, partial = [], False
        for index, target in enumerate(targets, 1):
            value = label[target.name]
            has_gap = target.target_id in reviewed[name]
            _require(
                value in ("0", "1", "")
                and (value != "" or has_gap)
                and (value != "0" or not has_gap),
                f"labels.csv invalid {target.name} judgment for {name}",
            )
            if value == "1":
                hits.append(index)
                partial |= has_gap
        _require(
            label["partial_coverage"] == str(int(partial)),
            f"labels.csv inconsistent partial_coverage for {name}",
        )
        _require(
            bool(hits) and set(hits) == {category for category, _ in coco.boxes[name]},
            f"labels.csv PRESENT targets and COCO boxes differ for {name}",
        )
        _require(
            json.loads(source["hit_targets"])
            == [targets[index - 1].target_id for index in hits],
            f"sources.csv hit_targets differs from labels.csv for {name}",
        )
        seen_hits.update(hits)
    _unique((int(FILE_NAME.fullmatch(name)[2]) for name in sizes), "global frame ID")
    if mapping["omit_zero_hit"]:
        _require(
            seen_hits == set(coco.categories),
            "class_map.json has an exported zero-hit target",
        )
    return split_mode, splits


def _digest(stream: BinaryIO) -> bytes:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.digest()


def _same_boxes(
    expected: list[tuple[int, XYWH]],
    actual: list[tuple[int, XYWH]],
    tolerance: float,
) -> bool:
    """Find a one-to-one match, including when same-class boxes overlap."""
    if Counter(category for category, _ in expected) != Counter(
        category for category, _ in actual
    ):
        return False
    if Counter(expected) == Counter(actual):
        return True
    candidates = [
        [
            j
            for j, (other, coords) in enumerate(actual)
            if category == other
            and max(abs(a - b) for a, b in zip(box, coords)) <= tolerance
        ]
        for category, box in expected
    ]
    owned, assigned = {}, {}
    # Augment existing matches so ambiguous nearby boxes do not depend on input order.
    for index in sorted(range(len(expected)), key=lambda i: len(candidates[i])):
        pending, visited = deque([index]), {}
        while pending:
            owner = pending.popleft()
            for candidate in candidates[owner]:
                if candidate in visited:
                    continue
                visited[candidate] = owner
                if candidate in owned:
                    pending.append(owned[candidate])
                    continue
                while candidate is not None:
                    owner = visited[candidate]
                    previous = assigned.get(owner)
                    assigned[owner], owned[candidate] = candidate, owner
                    candidate = previous
                pending.clear()
                break
        if index not in assigned:
            return False
    return True


_CHECK_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    OverflowError,
    csv.Error,
    BadZipFile,
    RuntimeError,
    EOFError,
    NotImplementedError,
    Image.DecompressionBombError,
    zlib.error,
)


def verify_cvat_pack_static(pack_dir: Path) -> dict:
    """Return a JSON-serializable report with ok, errors and checked frame count."""
    pack_dir = Path(pack_dir)
    try:
        images_dir = pack_dir / "images"
        image_paths = {path.name: path for path in images_dir.iterdir()}
        _require(
            all(
                path.is_file()
                and not path.is_symlink()
                and FILE_NAME.fullmatch(path.name)
                for path in image_paths.values()
            ),
            "images/ contains an invalid frame name or entry",
        )
        sizes = {name: _image_size(path) for name, path in image_paths.items()}
        mapping, targets, omitted = _read_class_map(pack_dir)
        coco = _read_coco(pack_dir / "annotations_coco.json", strict=True)
        _require(
            coco.sizes == sizes, "COCO frame names or dimensions differ from images/"
        )
        _require(
            coco.categories == {i: target.name for i, target in enumerate(targets, 1)},
            "COCO categories differ from class_map.json",
        )
        split_mode, assignments = _validate_csvs(
            pack_dir, mapping, targets, omitted, coco
        )
        subsets = (
            {"train": set(), "val": set()}
            if split_mode == SplitMode.VIDEO_HASH_80_20
            else {"train": set()}
        )
        for name, split in assignments.items():
            subsets["train" if split == "all" else split].add(
                _yolo_image_path(name, split)
            )
        for subset in ("train", "val"):
            path = pack_dir / f"annotations_coco_{subset}.json"
            if split_mode == SplitMode.NONE:
                _require(not path.exists(), f"{path.name} exists for NONE split mode")
                continue
            names = {item.name for item in subsets[subset]}
            expected = _Detections(
                coco.categories,
                {n: sizes[n] for n in names},
                {n: coco.boxes[n] for n in names},
            )
            _require(
                _read_coco(path, strict=True) == expected,
                f"{path.name} differs from full COCO subset",
            )

        yolo_dir = pack_dir / "yolo"
        files = {
            PurePosixPath(p.relative_to(yolo_dir).as_posix())
            for p in yolo_dir.rglob("*")
            if p.is_file()
        }
        yolo = _read_yolo(
            files,
            lambda p: (yolo_dir / p).read_text(encoding="utf-8"),
            lambda p: _image_size(yolo_dir / p),
            sizes,
            subsets,
        )
        _require(yolo.sizes == sizes, "YOLO dimensions differ from images/")
        _require(
            yolo.categories == {i: target.name for i, target in enumerate(targets)},
            "YOLO data.yaml categories differ from class_map.json",
        )
        for name, split in assignments.items():
            converted = [(category + 1, box) for category, box in yolo.boxes[name]]
            _require(
                _same_boxes(coco.boxes[name], converted, 1e-6),
                f"YOLO and COCO boxes differ for {name}",
            )
            with (
                image_paths[name].open("rb") as original,
                (yolo_dir / _yolo_image_path(name, split)).open("rb") as copy,
            ):
                _require(
                    _digest(original) == _digest(copy),
                    f"YOLO image differs from images/{name}",
                )
        with ZipFile(pack_dir / "cvat_yolo_ultralytics.zip") as archive:
            _require(
                _archive_files(archive) == files, "YOLO ZIP file set differs from yolo/"
            )
            for path in sorted(files):
                with (
                    archive.open(path.as_posix()) as member,
                    (yolo_dir / path).open("rb") as original,
                ):
                    _require(
                        _digest(member) == _digest(original),
                        f"YOLO ZIP content differs for {path}",
                    )
        _require(
            "UNVERIFIED" in (pack_dir / "README.txt").read_text(encoding="utf-8"),
            "README.txt must record the UNVERIFIED round-trip status",
        )
    except _CHECK_ERRORS as exc:
        return {"ok": False, "errors": [str(exc)], "frame_count": 0}
    return {"ok": True, "errors": [], "frame_count": len(sizes)}


def _read_roundtrip_yolo(path: Path, expected: _Detections) -> _Detections:
    with ZipFile(path) as archive:

        def read_size(image_path: PurePosixPath) -> tuple[int, int]:
            with archive.open(image_path.as_posix()) as stream:
                return _image_size(stream, jpeg=False)

        return _read_yolo(
            _archive_files(archive),
            lambda p: archive.read(p.as_posix()).decode("utf-8"),
            read_size,
            expected.sizes,
        )


def compare_cvat_roundtrip(
    expected_pack_dir: Path,
    reexported_path: Path,
    tolerance_px: float = 1.0,
) -> dict:
    """Compare category IDs/names and unordered boxes componentwise in pixels.

    For a YOLO export without embedded JPEGs, the archive manifests supply names
    and the original pack supplies the pixel dimensions.
    """
    expected_pack_dir, reexported_path = Path(expected_pack_dir), Path(reexported_path)
    suffix = reexported_path.suffix.lower()
    report = {
        "ok": False,
        "format": {".zip": "YOLO", ".json": "COCO"}.get(suffix),
        "tolerance_px": tolerance_px if math.isfinite(tolerance_px) else None,
        "errors": [],
        "category_mismatches": [],
        "missing_files": [],
        "unexpected_files": [],
        "frames": {},
    }
    try:
        _require(
            math.isfinite(tolerance_px) and tolerance_px >= 0, "Invalid pixel tolerance"
        )
        expected = _read_coco(expected_pack_dir / "annotations_coco.json", strict=True)
        if suffix == ".json":
            actual = _read_coco(reexported_path)
        elif suffix == ".zip":
            actual = _read_roundtrip_yolo(reexported_path, expected)
            expected.categories = {
                category - 1: name for category, name in expected.categories.items()
            }
            expected.boxes = {
                name: [(category - 1, box) for category, box in boxes]
                for name, boxes in expected.boxes.items()
            }
        else:
            raise ValueError("Expected a CVAT COCO .json or Ultralytics YOLO .zip")
    except _CHECK_ERRORS as exc:
        report["errors"].append(str(exc))
        return report

    for category in sorted(expected.categories.keys() | actual.categories.keys()):
        before, after = (
            expected.categories.get(category),
            actual.categories.get(category),
        )
        if before != after:
            report["category_mismatches"].append(
                {"id": category, "expected": before, "actual": after}
            )
    report["missing_files"] = sorted(expected.sizes.keys() - actual.sizes.keys())
    report["unexpected_files"] = sorted(actual.sizes.keys() - expected.sizes.keys())
    mismatched_categories = {entry["id"] for entry in report["category_mismatches"]}
    # A YOLO round-trip includes floating-point normalization and denormalization.
    tolerance = tolerance_px + 1e-9 if suffix == ".zip" else tolerance_px
    for name in sorted(expected.sizes.keys() | actual.sizes.keys()):
        before, after = expected.boxes.get(name, []), actual.boxes.get(name, [])
        issues = []
        if name not in actual.sizes:
            issues.append("missing_file")
        elif name not in expected.sizes:
            issues.append("unexpected_file")
        else:
            if expected.sizes[name] != actual.sizes[name]:
                issues.append("image_dimensions")
            if len(before) != len(after):
                issues.append("box_count")
            elif Counter(c for c, _ in before) != Counter(c for c, _ in after):
                issues.append("box_categories")
            elif not _same_boxes(before, after, tolerance):
                issues.append("coordinates")
            if any(
                category in mismatched_categories for category, _ in (*before, *after)
            ):
                issues.append("category_mapping")
        frame_report = {
            "ok": not issues,
            "expected_box_count": len(before),
            "actual_box_count": len(after),
            "issues": issues,
        }
        if issues:
            frame_report.update(expected_boxes=before, actual_boxes=after)
        report["frames"][name] = frame_report
    report["ok"] = not report["category_mismatches"] and all(
        frame["ok"] for frame in report["frames"].values()
    )
    return report


def generate_sample_pack(
    pack_dir: Path,
    config: ExportConfig = ExportConfig(),
    spec_path: Path = DEFAULT_SPEC,
) -> Path:
    """Create synthetic source JPEGs from a UTF-8 sample spec, then write the pack."""
    spec = _read_json(Path(spec_path))
    targets = [Target(**target) for target in spec["targets"]]
    videos = [Video(**video) for video in spec["videos"]]
    with tempfile.TemporaryDirectory(prefix="phase0-cvat-") as temp:
        frames = []
        for index, record in enumerate(spec["frames"]):
            data = record.copy()
            data["judgments"] = tuple(Judgment(**j) for j in data.pop("judgments"))
            data["boxes"] = tuple(
                Box(b["target_id"], tuple(b["xywh"])) for b in data.pop("boxes")
            )
            data["model_nodes"] = tuple(data.pop("model_nodes", ()))
            data["parser_versions"] = tuple(data.pop("parser_versions", ()))
            image_path = Path(temp) / f"{index}.jpg"
            frame = Frame(image_path=image_path, **data)
            with Image.new(
                "RGB", (frame.width, frame.height), (35 + index % 40 * 4, 60, 80)
            ) as image:
                draw = ImageDraw.Draw(image)
                for box in frame.boxes:
                    x, y, w, h = box.xywh
                    draw.rectangle(
                        (x, y, max(x, x + w - 1), max(y, y + h - 1)),
                        fill=(200, 150, 65),
                    )
                image.save(image_path, format="JPEG", quality=90)
            frames.append(frame)
        return write_export_pack(
            pack_dir, prepare_export(targets, videos, frames, config)
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser(
        "generate", help="Generate and statically check a new sample pack"
    )
    generate.add_argument("pack_dir", type=Path)
    generate.add_argument("--spec", type=Path, default=DEFAULT_SPEC)
    generate.add_argument(
        "--mode",
        type=ExportMode,
        choices=list(ExportMode),
        default=ExportMode.CVAT_PREANNOTATION,
        metavar="{CVAT_PREANNOTATION,STRICT_COMPLETE}",
    )
    generate.add_argument(
        "--split-mode",
        type=SplitMode,
        choices=list(SplitMode),
        default=SplitMode.NONE,
        metavar="{NONE,VIDEO_HASH_80_20}",
    )
    generate.add_argument("--keep-zero-hit", action="store_true")
    generate.add_argument("--copy-images", action="store_true")
    verify = commands.add_parser(
        "verify", help="Check a local pack against the static contract"
    )
    verify.add_argument("pack_dir", type=Path)
    compare = commands.add_parser(
        "compare", help="Compare a CVAT COCO JSON or YOLO ZIP in pixel coordinates"
    )
    compare.add_argument("pack_dir", type=Path)
    compare.add_argument("reexported_path", type=Path)
    compare.add_argument("--tolerance-px", type=float, default=1.0)
    args = parser.parse_args(argv)
    if args.command == "generate":
        config = ExportConfig(
            args.mode, not args.keep_zero_hit, args.split_mode, not args.copy_images
        )
        try:
            path = generate_sample_pack(args.pack_dir, config, args.spec)
        except _CHECK_ERRORS as exc:
            report = {"ok": False, "errors": [str(exc)]}
        else:
            report = {"ok": True, "pack_dir": str(path), "cvat_roundtrip": "UNVERIFIED"}
    elif args.command == "verify":
        report = verify_cvat_pack_static(args.pack_dir)
    else:
        report = compare_cvat_roundtrip(
            args.pack_dir, args.reexported_path, args.tolerance_px
        )
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
