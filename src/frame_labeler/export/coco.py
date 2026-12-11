"""COCO 1.0 JSON writer and strict contract verifier matching Phase 0 CVAT pack."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frame_labeler.export.planner import (
    XYWH,
    ExportPlan,
    SplitMode,
    is_valid_int,
    require_contract,
    require_unique,
    validate_box,
)
from frame_labeler.export.writers import read_json, write_json_fsync


@dataclass
class CocoDetections:
    categories: dict[int, str]
    sizes: dict[str, tuple[int, int] | None]
    boxes: dict[str, list[tuple[int, XYWH]]]


def write_coco(pack_dir: Path, plan: ExportPlan) -> list[Path]:
    """Write annotations_coco.json and, when split, train/val COCO subset files."""
    category_ids = {
        target.target_id: index for index, target in enumerate(plan.targets, 1)
    }
    dataset: dict[str, Any] = {
        "info": {"description": "frame-labeler detection export", "version": "1.0"},
        "licenses": [],
        "categories": [
            {"id": category_ids[target.target_id], "name": target.name}
            for target in plan.targets
        ],
        "images": [],
        "annotations": [],
    }
    split_ids: dict[str, set[int]] = {subset: set() for subset in plan.subsets}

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
                        "bbox": list(box.xywh),
                        "area": box.xywh[2] * box.xywh[3],
                        "iscrowd": 0,
                        "segmentation": [],
                    }
                )

    written: list[Path] = []
    full_path = pack_dir / "annotations_coco.json"
    write_json_fsync(full_path, dataset)
    written.append(full_path)

    if plan.subsets != ("all",):
        for subset, ids in split_ids.items():
            subset_path = pack_dir / f"annotations_coco_{subset}.json"
            write_json_fsync(
                subset_path,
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
            written.append(subset_path)
    return written


def read_and_validate_coco(path: Path, *, strict: bool = True) -> CocoDetections:
    dataset = read_json(path)
    require_contract(isinstance(dataset, dict), f"{path.name} must be a JSON object")
    if strict:
        require_contract(
            isinstance(dataset.get("info"), dict)
            and isinstance(dataset.get("licenses"), list),
            f"{path.name} requires COCO info and licenses",
        )

    categories: dict[int, str] = {}
    names: dict[int, str] = {}
    sizes: dict[str, tuple[int, int] | None] = {}
    boxes: dict[str, list[tuple[int, XYWH]]] = {}

    for collection in ("categories", "images", "annotations"):
        require_contract(
            isinstance(dataset.get(collection), list),
            f"{path.name} invalid {collection}",
        )
        require_unique(
            (entry["id"] for entry in dataset[collection]),
            f"{path.name} {collection} ID",
        )

    for entry in dataset["categories"]:
        require_contract(
            is_valid_int(entry["id"])
            and isinstance(entry["name"], str)
            and bool(entry["name"]),
            f"{path.name} invalid category {entry!r}",
        )
        categories[entry["id"]] = entry["name"]
    require_unique(categories.values(), f"{path.name} category name")

    for entry in dataset["images"]:
        image_id, name = entry["id"], entry["file_name"]
        size = (entry["width"], entry["height"])
        require_contract(
            isinstance(name, str) and bool(name) and name not in sizes,
            f"{path.name} invalid or duplicate file_name {name!r}",
        )
        require_contract(
            is_valid_int(image_id) and all(is_valid_int(v, 1) for v in size),
            f"{path.name} invalid image ID or dimensions for {name}",
        )
        names[image_id] = name
        sizes[name] = size
        boxes[name] = []

    for entry in dataset["annotations"]:
        category, image_id = entry["category_id"], entry["image_id"]
        require_contract(
            is_valid_int(entry["id"])
            and is_valid_int(category)
            and category in categories
            and is_valid_int(image_id)
            and image_id in names,
            f"{path.name} invalid annotation IDs",
        )
        name = names[image_id]
        xywh = entry["bbox"]
        validate_box(xywh, sizes[name] if strict else None, f"{path.name} {name}")
        if strict:
            require_contract(
                type(entry["area"]) in (int, float)
                and entry["area"] == xywh[2] * xywh[3]
                and entry["iscrowd"] == 0
                and entry["segmentation"] == [],
                f"{path.name} invalid area, iscrowd or segmentation for {name}",
            )
        boxes[name].append((category, (xywh[0], xywh[1], xywh[2], xywh[3])))

    return CocoDetections(categories=categories, sizes=sizes, boxes=boxes)


def verify_coco_artifacts(
    pack_dir: Path,
    *,
    expected_sizes: dict[str, tuple[int, int]],
    expected_categories: dict[int, str],
    split_mode: SplitMode,
    subset_file_names: dict[str, set[str]],
    full_coco: CocoDetections | None = None,
) -> CocoDetections:
    """Verify annotations_coco.json and subset COCO files match images/ and split rules."""
    coco = (
        full_coco
        if full_coco is not None
        else read_and_validate_coco(pack_dir / "annotations_coco.json", strict=True)
    )
    require_contract(
        coco.sizes == expected_sizes,
        "COCO frame names or dimensions differ from images/",
    )
    require_contract(
        coco.categories == expected_categories,
        "COCO categories differ from class_map.json",
    )

    for subset in ("train", "val"):
        subset_path = pack_dir / f"annotations_coco_{subset}.json"
        if split_mode == SplitMode.NONE:
            require_contract(
                not subset_path.exists(),
                f"{subset_path.name} exists for NONE split mode",
            )
            continue
        names = subset_file_names[subset]
        expected_subset = CocoDetections(
            categories=coco.categories,
            sizes={name: expected_sizes[name] for name in names},
            boxes={name: coco.boxes[name] for name in names},
        )
        require_contract(
            read_and_validate_coco(subset_path, strict=True) == expected_subset,
            f"{subset_path.name} differs from full COCO subset",
        )
    return coco
