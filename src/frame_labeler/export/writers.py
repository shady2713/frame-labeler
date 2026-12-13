"""Export writers: hardlink/copy images, CSV/JSON/README/manifest, permissions, and self-check."""

from __future__ import annotations

import csv
import errno
import hashlib
import json
import os
import re
import shutil
import zlib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO
from zipfile import BadZipFile

from PIL import Image

from frame_labeler.export.planner import (
    CANONICAL_FILE_NAME_RE,
    LABEL_FIELDS,
    REVIEW_FIELDS,
    SOURCE_FIELDS,
    SPLIT_ALGORITHM_VERSION,
    ExportMode,
    ExportPlan,
    ExportTarget,
    SplitMode,
    compute_video_split,
    frame_file_name,
    is_valid_int,
    require_contract,
    require_unique,
    validate_targets,
)

HARDLINK_FALLBACK_ERRNOS = frozenset(
    {
        errno.EXDEV,
        errno.EPERM,
        errno.EACCES,
        errno.ENOSYS,
        errno.ENOTSUP,
        errno.EMLINK,
    }
)

_SELF_CHECK_ERRORS = (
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


def json_compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def write_text_fsync(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def write_json_fsync(path: Path, value: object) -> None:
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    write_text_fsync(path, payload)


def write_csv_fsync(path: Path, fields: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(fields)
        writer.writerows(rows)
        stream.flush()
        os.fsync(stream.fileno())


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def file_sha256(stream: BinaryIO) -> bytes:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.digest()


def image_size_jpeg(path: Path | BinaryIO, *, jpeg: bool = True) -> tuple[int, int]:
    with Image.open(path) as image:
        require_contract(not jpeg or image.format == "JPEG", "Exported images must be JPEG")
        image.load()
        return image.size


def link_or_copy_image(source: Path, destination: Path, prefer_hardlinks: bool) -> None:
    """Link immutable source frame on same filesystem; fall back to copy2 on EXDEV/unsupported."""
    if prefer_hardlinks:
        try:
            os.link(source, destination)
            return
        except OSError as exc:
            if exc.errno not in HARDLINK_FALLBACK_ERRNOS:
                raise
    shutil.copy2(source, destination)
    fd = os.open(destination, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_images(images_dir: Path, plan: ExportPlan) -> None:
    """Materialize immutable source JPEGs once per exported frame."""
    images_dir.mkdir(mode=0o755)
    for item in plan.frames:
        link_or_copy_image(
            item.frame.image_path,
            images_dir / item.file_name,
            plan.options.prefer_hardlinks,
        )


def write_metadata(pack_dir: Path, plan: ExportPlan) -> str:
    """Write class_map.json, labels/sources/incomplete CSVs, and README.txt."""
    targets = plan.targets
    write_json_fsync(
        pack_dir / "class_map.json",
        {
            "exported_classes": [
                {
                    "yolo_class_id": index,
                    "coco_category_id": index + 1,
                    "target_id": target.target_id,
                    "name": target.name,
                }
                for index, target in enumerate(targets)
            ],
            "omitted_zero_hit_targets": [
                {"target_id": target.target_id, "name": target.name}
                for target in plan.omitted_targets
            ],
            "split_algorithm_version": SPLIT_ALGORITHM_VERSION,
            "split_mode": SplitMode(plan.options.split_mode).value,
            "mode": ExportMode(plan.options.mode).value,
            "omit_zero_hit": plan.options.omit_zero_hit,
        },
    )

    write_csv_fsync(
        pack_dir / "labels.csv",
        (*LABEL_FIELDS, *(target.name for target in targets)),
        (
            (
                item.file_name,
                item.split,
                item.video.video_id,
                int(item.partial_coverage),
                *(item.labels[target.target_id] for target in targets),
            )
            for item in plan.frames
        ),
    )

    write_csv_fsync(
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
                json_compact(
                    [t.target_id for t in targets if item.labels[t.target_id] == "1"]
                ),
                json_compact(list(item.frame.model_nodes)),
                json_compact(list(item.frame.parser_versions)),
            )
            for item in plan.frames
        ),
    )

    if plan.options.mode == ExportMode.CVAT_PREANNOTATION:
        review_dest = pack_dir / "incomplete_review.csv"
        streamed_src = plan.streamed_incomplete_review_path
        if streamed_src is not None and streamed_src.is_file():
            if streamed_src.resolve() != review_dest.resolve():
                shutil.copyfile(streamed_src, review_dest)
                fd = os.open(review_dest, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        else:
            target_names = {
                target.target_id: target.name
                for target in (*targets, *plan.omitted_targets)
            }
            write_csv_fsync(
                review_dest,
                REVIEW_FIELDS,
                (
                    (
                        item.file_name,
                        gap.target_id,
                        target_names[gap.target_id],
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
    lines: list[str] = []
    if plan.task_mode == "DETECTION":
        lines.append("CVAT 往返状态 UNVERIFIED（仅静态校验，待目标实例导入再导出）")
    else:
        lines.append("任务模式 CLASSIFICATION（纯图像级多标签导出，不含检测框与 COCO/YOLO 产物）")

    lines.extend(
        [
            f"任务 ID {plan.task_id}（{plan.task_name}）",
            f"任务模式 {plan.task_mode}",
            f"导出模式 {ExportMode(plan.options.mode).value}",
            f"导出帧数 {len(plan.frames)}",
            f"覆盖不完整帧数 {sum(bool(item.has_gaps) for item in plan.frames)}",
            f"人工删除帧数 {plan.deleted_frame_count}",
            f"忽略零命中目标 {plan.options.omit_zero_hit}",
            f"分片模式 {SplitMode(plan.options.split_mode).value}（{SPLIT_ALGORITHM_VERSION}）",
            "分片帧数 " + ", ".join(f"{split}={counts[split]}" for split in plan.subsets),
        ]
    )

    if plan.task_mode == "DETECTION":
        lines.extend(
            [
                "annotations_coco.json 对应 images/ 内全部图像。",
                "导入 COCO 时先用 images/ 建立图像任务，再上传 annotations_coco.json。",
                "YOLO 可使用 yolo/，或上传 cvat_yolo_ultralytics.zip"
                "（Ultralytics YOLO Detection 1.0）。",
            ]
        )

    lines.extend(
        [
            "labels.csv 的 partial_coverage 表示至少一个命中目标仍存在未完成视图。",
            "sources.csv 的 hit_targets 保存目标 ID，actual_pts_ms 留空表示 PTS 未知。",
        ]
    )

    if plan.options.mode == ExportMode.CVAT_PREANNOTATION:
        if plan.task_mode == "DETECTION":
            lines.append(
                "预标注包保留已有有效框。请按 incomplete_review.csv 复核未覆盖的目标及视图。"
            )
        else:
            lines.append(
                "预标注包保留已有命中标签。请按 incomplete_review.csv 复核未覆盖的目标及视图。"
            )
    else:
        lines.append(
            "严格包保证所选目标 × 计划视图的模型覆盖。用于训练前仍需人工复核或 CVAT 精修。"
        )

    if plan.subsets != ("all",):
        if plan.task_mode == "DETECTION":
            lines.extend(
                f"annotations_coco_{split}.json 对应 labels.csv 中 split={split} 的 images/ 子集。"
                for split in plan.subsets
            )
        if len({item.video.video_id for item in plan.frames}) == 1:
            lines.append("单视频全部进入 train。")
    elif plan.task_mode == "DETECTION":
        lines.append("YOLO 的 train.txt 列出 images/train/ 中的整包图像，CSV 分片为 all。")

    for target in targets:
        hits = sum(item.labels[target.target_id] == "1" for item in plan.frames)
        if plan.task_mode == "DETECTION":
            lines.append(
                f"类别 {target.name} 命中帧数 {hits}，框数 {box_counts[target.target_id]}"
            )
        else:
            lines.append(f"类别 {target.name} 命中帧数 {hits}")

    lines.append(
        "模型节点 "
        + json_compact(sorted({node for item in plan.frames for node in item.frame.model_nodes}))
    )
    lines.append(
        "解析器版本 "
        + json_compact(
            sorted({ver for item in plan.frames for ver in item.frame.parser_versions})
        )
    )

    if plan.frozen_params:
        fp = plan.frozen_params
        lines.append("冻结推理与过滤参数:")
        if "frame_interval_sec" in fp:
            lines.append(f"  抽帧间隔(frame_interval_sec): {fp['frame_interval_sec']}s")
        if "tile_mode" in fp:
            overlap_str = (
                f", tile_overlap={fp['tile_overlap']}" if "tile_overlap" in fp else ""
            )
            lines.append(f"  切片模式(tile_mode): {fp['tile_mode']}{overlap_str}")
        if "batch_size" in fp:
            lines.append(f"  单批目标数(batch_size): {fp['batch_size']}")
        if "coord_space" in fp:
            lines.append(f"  坐标空间(coord_space): {fp['coord_space']}")
        if "max_retries" in fp or "endpoint_cooldown_sec" in fp:
            retry_parts: list[str] = []
            if "max_retries" in fp:
                retry_parts.append(f"max_retries={fp['max_retries']}")
            if "endpoint_cooldown_sec" in fp:
                retry_parts.append(f"endpoint_cooldown_sec={fp['endpoint_cooldown_sec']}s")
            lines.append("  调度重试与冷却: " + ", ".join(retry_parts))
        raw_blank = fp.get("blank_filter")
        if isinstance(raw_blank, Mapping) and raw_blank:
            blank_parts = [f"{k}={v}" for k, v in raw_blank.items()]
            lines.append("  坏帧过滤(blank_filter): " + ", ".join(blank_parts))
        raw_dedup = fp.get("dedup")
        if isinstance(raw_dedup, Mapping) and raw_dedup:
            dedup_parts = [f"{k}={v}" for k, v in raw_dedup.items()]
            lines.append("  帧去重(dedup): " + ", ".join(dedup_parts))
        raw_gr = fp.get("guardrails")
        if isinstance(raw_gr, Mapping) and raw_gr:
            gr_parts = [f"{k}={v}" for k, v in raw_gr.items()]
            lines.append("  检测框护栏与 NMS(guardrails): " + ", ".join(gr_parts))

    readme_text = "\n".join(lines) + "\n"
    write_text_fsync(pack_dir / "README.txt", readme_text)
    return readme_text


def build_export_manifest(
    *,
    export_id: str,
    created_at: str,
    export_dir: Path,
    plan: ExportPlan,
) -> dict[str, Any]:
    counts = Counter(item.split for item in plan.frames)
    split_counts = {subset: int(counts[subset]) for subset in plan.subsets}
    is_detection = plan.task_mode == "DETECTION"
    is_split = plan.options.split_mode == SplitMode.VIDEO_HASH_80_20
    has_incomplete_csv = plan.options.mode == ExportMode.CVAT_PREANNOTATION

    exported_ids = {target.target_id for target in plan.targets}
    box_count = (
        sum(
            1
            for item in plan.frames
            for box in item.frame.boxes
            if box.target_id in exported_ids
        )
        if is_detection
        else 0
    )

    artifacts: dict[str, str | None] = {
        "images_dir": str(export_dir / "images"),
        "labels_csv": str(export_dir / "labels.csv"),
        "sources_csv": str(export_dir / "sources.csv"),
        "incomplete_review_csv": (
            str(export_dir / "incomplete_review.csv") if has_incomplete_csv else None
        ),
        "class_map_json": str(export_dir / "class_map.json"),
        "readme_txt": str(export_dir / "README.txt"),
        "annotations_coco_json": (
            str(export_dir / "annotations_coco.json") if is_detection else None
        ),
        "annotations_coco_train_json": (
            str(export_dir / "annotations_coco_train.json")
            if is_detection and is_split
            else None
        ),
        "annotations_coco_val_json": (
            str(export_dir / "annotations_coco_val.json")
            if is_detection and is_split
            else None
        ),
        "yolo_dir": str(export_dir / "yolo") if is_detection else None,
        "cvat_yolo_ultralytics_zip": (
            str(export_dir / "cvat_yolo_ultralytics.zip") if is_detection else None
        ),
    }

    return {
        "export_id": export_id,
        "task_id": plan.task_id,
        "task_name": plan.task_name,
        "task_mode": plan.task_mode,
        "created_at": created_at,
        "mode": ExportMode(plan.options.mode).value,
        "split_mode": SplitMode(plan.options.split_mode).value,
        "split_algorithm_version": SPLIT_ALGORITHM_VERSION,
        "omit_zero_hit": plan.options.omit_zero_hit,
        "selected_target_ids": [target.target_id for target in plan.selected_targets],
        "exported_target_count": len(plan.targets),
        "omitted_target_count": len(plan.omitted_targets),
        "frame_count": len(plan.frames),
        "incomplete_frame_count": sum(bool(item.has_gaps) for item in plan.frames),
        "deleted_frame_count": plan.deleted_frame_count,
        "split_counts": split_counts,
        "box_count": box_count,
        "cvat_roundtrip": "UNVERIFIED" if is_detection else "NOT_APPLICABLE",
        "export_dir": str(export_dir),
        "artifacts": artifacts,
    }


def write_manifest(pack_dir: Path, manifest: dict[str, Any]) -> Path:
    manifest_path = pack_dir / "export_manifest.json"
    write_json_fsync(manifest_path, manifest)
    return manifest_path


def apply_export_permissions(pack_dir: Path) -> None:
    """Set exported metadata files to 0o444 and directories to 0o755 without touching images."""
    images_root = (pack_dir / "images").resolve()
    yolo_images_root = (pack_dir / "yolo" / "images").resolve()

    def _is_image_tree(path: Path) -> bool:
        resolved = path.resolve()
        return (
            resolved == images_root
            or images_root in resolved.parents
            or resolved == yolo_images_root
            or yolo_images_root in resolved.parents
        )

    for root, dirnames, filenames in os.walk(pack_dir):
        root_path = Path(root)
        os.chmod(root_path, 0o755)
        for dirname in dirnames:
            dir_path = root_path / dirname
            if not dir_path.is_symlink():
                os.chmod(dir_path, 0o755)
        if _is_image_tree(root_path):
            # Never alter permissions on linked/copied immutable frame images.
            continue
        for filename in filenames:
            file_path = root_path / filename
            if not file_path.is_symlink():
                os.chmod(file_path, 0o444)


def _read_csv_rows(path: Path, columns: Sequence[str]) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        require_contract(
            next(reader, None) == list(columns),
            f"{path.name} columns differ from contract",
        )
        rows: list[dict[str, str]] = []
        for row in reader:
            require_contract(
                len(row) == len(columns),
                f"{path.name}:{reader.line_num} invalid row width",
            )
            rows.append(dict(zip(columns, row)))
    return rows


def _read_frame_rows(
    path: Path, columns: Sequence[str], names: set[str]
) -> dict[str, dict[str, str]]:
    rows = _read_csv_rows(path, columns)
    ids = require_unique((row["file_name"] for row in rows), f"{path.name} file_name")
    require_contract(ids == names, f"{path.name} frame set differs from images/")
    return {row["file_name"]: row for row in rows}


def _read_and_validate_class_map(
    pack_dir: Path,
) -> tuple[dict[str, Any], list[ExportTarget], list[ExportTarget]]:
    mapping = read_json(pack_dir / "class_map.json")
    require_contract(
        isinstance(mapping, dict)
        and isinstance(mapping.get("exported_classes"), list)
        and isinstance(mapping.get("omitted_zero_hit_targets"), list),
        "class_map.json requires arrays for exported and omitted classes",
    )
    exported: list[ExportTarget] = []
    for index, entry in enumerate(mapping["exported_classes"]):
        require_contract(
            is_valid_int(entry["yolo_class_id"])
            and entry["yolo_class_id"] == index
            and is_valid_int(entry["coco_category_id"])
            and entry["coco_category_id"] == index + 1,
            "class_map.json ID sequences must start at 0 for YOLO and 1 for COCO",
        )
        exported.append(ExportTarget(entry["target_id"], entry["name"]))
    omitted = [
        ExportTarget(item["target_id"], item["name"])
        for item in mapping["omitted_zero_hit_targets"]
    ]
    validate_targets(exported + omitted)
    require_contract(
        mapping["split_algorithm_version"] == SPLIT_ALGORITHM_VERSION
        and type(mapping["omit_zero_hit"]) is bool
        and (mapping["omit_zero_hit"] or not omitted),
        "class_map.json split version or omit_zero_hit metadata is inconsistent",
    )
    return mapping, exported, omitted


def _validate_csvs(
    pack_dir: Path,
    mapping: dict[str, Any],
    targets: list[ExportTarget],
    omitted: list[ExportTarget],
    sizes: dict[str, tuple[int, int]],
    coco_boxes: dict[str, list[tuple[int, tuple[float, float, float, float]]]] | None,
) -> tuple[SplitMode, dict[str, str]]:
    labels = _read_frame_rows(
        pack_dir / "labels.csv",
        (*LABEL_FIELDS, *(target.name for target in targets)),
        set(sizes),
    )
    sources = _read_frame_rows(pack_dir / "sources.csv", SOURCE_FIELDS, set(sizes))
    mode = ExportMode(mapping["mode"])
    split_mode = SplitMode(mapping["split_mode"])

    review_path = pack_dir / "incomplete_review.csv"
    reviewed: dict[str, set[str]] = {name: set() for name in sizes}
    all_targets = {target.target_id: target.name for target in targets + omitted}

    if mode == ExportMode.CVAT_PREANNOTATION:
        seen_view_masks: dict[tuple[str, str], int] = {}
        expected_width = len(REVIEW_FIELDS)
        with review_path.open(encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            require_contract(
                next(reader, None) == list(REVIEW_FIELDS),
                f"{review_path.name} columns differ from contract",
            )
            for row in reader:
                require_contract(
                    len(row) == expected_width,
                    f"{review_path.name}:{reader.line_num} invalid row width",
                )
                file_name, target_id, target_name, raw_view_index, reason = row
                view_index = int(raw_view_index)
                require_contract(
                    file_name in sizes
                    and target_id in all_targets
                    and all_targets[target_id] == target_name
                    and bool(reason)
                    and view_index >= 0,
                    "Invalid incomplete_review.csv entry",
                )
                mask_key = (file_name, target_id)
                bit = 1 << view_index
                prev_mask = seen_view_masks.get(mask_key, 0)
                require_contract(
                    (prev_mask & bit) == 0,
                    f"Duplicate incomplete_review.csv frame/target/view "
                    f"{(file_name, target_id, view_index)!r}",
                )
                seen_view_masks[mask_key] = prev_mask | bit
                reviewed[file_name].add(target_id)
    else:
        require_contract(
            not review_path.exists(),
            "Strict packs cannot contain incomplete_review.csv",
        )

    videos: dict[str, tuple[str, str]] = {}
    seen_hits: set[int] = set()
    splits: dict[str, str] = {}
    video_count = len({row["video_id"] for row in sources.values()})

    for name, (width, height) in sizes.items():
        label, source = labels[name], sources[name]
        match = CANONICAL_FILE_NAME_RE.fullmatch(name)
        require_contract(match is not None, f"Invalid canonical frame name {name}")
        assert match is not None

        video_id = source["video_id"]
        sha = source["video_sha256"]
        video_path = source["source_video_path"]
        target_ms = int(source["target_t_ms"])
        require_contract(
            frame_file_name(sha, int(match[2]), target_ms) == name
            and label["video_id"] == video_id
            and bool(video_id)
            and bool(video_path),
            f"sources.csv video identity or target time differs for {name}",
        )
        require_contract(
            videos.setdefault(video_id, (sha, video_path)) == (sha, video_path),
            f"sources.csv inconsistent video provenance for {video_id}",
        )
        require_contract(
            (int(source["width"]), int(source["height"])) == (width, height)
            and (
                source["actual_pts_ms"] == ""
                or bool(re.fullmatch(r"-?\d+", source["actual_pts_ms"]))
            ),
            f"sources.csv invalid image size or PTS for {name}",
        )
        for field_name in ("model_nodes", "parser_versions"):
            values = json.loads(source[field_name])
            require_contract(
                isinstance(values, list) and all(isinstance(v, str) for v in values),
                f"sources.csv invalid {field_name} for {name}",
            )

        split = splits[name] = compute_video_split(sha, video_count, split_mode)
        require_contract(label["split"] == split, f"labels.csv incorrect split for {name}")

        hits: list[int] = []
        partial = False
        for index, target in enumerate(targets, 1):
            value = label[target.name]
            has_gap = target.target_id in reviewed[name]
            require_contract(
                value in ("0", "1", "")
                and (value != "" or has_gap)
                and (value != "0" or not has_gap),
                f"labels.csv invalid {target.name} judgment for {name}",
            )
            if value == "1":
                hits.append(index)
                partial |= has_gap

        require_contract(
            label["partial_coverage"] == str(int(partial)),
            f"labels.csv inconsistent partial_coverage for {name}",
        )
        require_contract(bool(hits), f"labels.csv frame {name} has no PRESENT targets")
        if coco_boxes is not None:
            require_contract(
                set(hits) == {category for category, _ in coco_boxes[name]},
                f"labels.csv PRESENT targets and COCO boxes differ for {name}",
            )
        require_contract(
            json.loads(source["hit_targets"])
            == [targets[index - 1].target_id for index in hits],
            f"sources.csv hit_targets differs from labels.csv for {name}",
        )
        seen_hits.update(hits)

    require_unique(
        (int(CANONICAL_FILE_NAME_RE.fullmatch(name)[2]) for name in sizes),  # type: ignore[index]
        "global frame ID",
    )
    if mapping["omit_zero_hit"]:
        expected_indices = set(range(1, len(targets) + 1))
        require_contract(
            seen_hits == expected_indices,
            "class_map.json has an exported zero-hit target",
        )
    return split_mode, splits


def verify_export_pack(pack_dir: Path, *, task_mode: str = "DETECTION") -> dict[str, Any]:
    """Run full pre-publish static contract verification over a staged or published pack."""
    from frame_labeler.export.coco import verify_coco_artifacts
    from frame_labeler.export.yolo import verify_yolo_artifacts

    pack_dir = Path(pack_dir)
    try:
        require_contract(
            task_mode in ("DETECTION", "CLASSIFICATION"),
            f"Unsupported task_mode {task_mode!r}",
        )
        images_dir = pack_dir / "images"
        image_paths = {path.name: path for path in images_dir.iterdir()}
        require_contract(
            all(
                not path.is_symlink()
                and path.is_file()
                and bool(CANONICAL_FILE_NAME_RE.fullmatch(path.name))
                for path in image_paths.values()
            ),
            "images/ contains an invalid frame name or entry",
        )
        sizes = {name: image_size_jpeg(path) for name, path in image_paths.items()}
        mapping, targets, omitted = _read_and_validate_class_map(pack_dir)

        if task_mode == "DETECTION":
            expected_coco_categories = {
                index: target.name for index, target in enumerate(targets, 1)
            }
            split_mode_hint = SplitMode(mapping["split_mode"])
            # Validate full COCO first to cross-check against CSVs, then validate splits & YOLO.
            from frame_labeler.export.coco import read_and_validate_coco

            coco = read_and_validate_coco(pack_dir / "annotations_coco.json", strict=True)
            require_contract(
                coco.sizes == sizes,
                "COCO frame names or dimensions differ from images/",
            )
            require_contract(
                coco.categories == expected_coco_categories,
                "COCO categories differ from class_map.json",
            )
            split_mode, assignments = _validate_csvs(
                pack_dir, mapping, targets, omitted, sizes, coco.boxes
            )
            require_contract(split_mode == split_mode_hint, "split_mode mismatch")

            subset_names: dict[str, set[str]] = (
                {"train": set(), "val": set()}
                if split_mode == SplitMode.VIDEO_HASH_80_20
                else {"train": set()}
            )
            for name, split in assignments.items():
                subset_names["train" if split == "all" else split].add(name)

            verify_coco_artifacts(
                pack_dir,
                expected_sizes=sizes,
                expected_categories=expected_coco_categories,
                split_mode=split_mode,
                subset_file_names=subset_names,
                full_coco=coco,
            )
            verify_yolo_artifacts(
                pack_dir,
                image_paths=image_paths,
                expected_sizes=sizes,
                expected_categories={
                    index: target.name for index, target in enumerate(targets)
                },
                expected_coco_boxes=coco.boxes,
                assignments=assignments,
                split_mode=split_mode,
            )
            readme_text = (pack_dir / "README.txt").read_text(encoding="utf-8")
            require_contract(
                "UNVERIFIED" in readme_text,
                "README.txt must record the UNVERIFIED round-trip status",
            )
        else:
            _validate_csvs(pack_dir, mapping, targets, omitted, sizes, None)
            for forbidden in (
                "annotations_coco.json",
                "annotations_coco_train.json",
                "annotations_coco_val.json",
                "yolo",
                "cvat_yolo_ultralytics.zip",
            ):
                require_contract(
                    not (pack_dir / forbidden).exists(),
                    f"CLASSIFICATION export must not contain {forbidden}",
                )
            readme_text = (pack_dir / "README.txt").read_text(encoding="utf-8")
            require_contract(bool(readme_text.strip()), "README.txt cannot be empty")
    except _SELF_CHECK_ERRORS as exc:
        return {"ok": False, "errors": [str(exc)], "frame_count": 0}
    return {"ok": True, "errors": [], "frame_count": len(sizes)}
