"""Ultralytics YOLO 1.0 directory & CVAT ZIP writer and verifier matching Phase 0 contract."""

from __future__ import annotations

import json
import os
import re
from collections import Counter, deque
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile

from frame_labeler.export.planner import (
    XYWH,
    ExportPlan,
    SplitMode,
    require_contract,
    require_unique,
)
from frame_labeler.export.writers import (
    file_sha256,
    image_size_jpeg,
    json_compact,
    link_or_copy_image,
    write_text_fsync,
)

_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"})


def _is_yaml_illegal_char(ch: str) -> bool:
    code = ord(ch)
    return (
        code == 0x7F
        or 0x80 <= code <= 0x9F
        or code in (0x2028, 0x2029, 0xFFFE, 0xFFFF)
    )


def _yaml_quote(value: str) -> str:
    """Encode a YAML double-quoted scalar escaping all YAML 1.1/1.2 illegal characters."""
    encoded = json_compact(value)
    return "".join(
        f"\\u{ord(ch):04x}" if _is_yaml_illegal_char(ch) else ch
        for ch in encoded
    )


def _split_lines_lf(text: str) -> list[str]:
    """Split text on standard CR/LF line breaks only (never Unicode U+0085/U+2028/U+2029)."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def yolo_image_path(file_name: str, split: str) -> PurePosixPath:
    """CVAT Ultralytics YOLO 1.0 expects images/<subset>/ even when split_mode is NONE."""
    return PurePosixPath("images", "train" if split == "all" else split, file_name)


def yolo_label_path(image_path: PurePosixPath) -> PurePosixPath:
    parts = list(image_path.parts)
    require_contract(
        "images" in parts[:-1],
        f"YOLO image path has no images directory: {image_path}",
    )
    parts[parts.index("images")] = "labels"
    return PurePosixPath(*parts).with_suffix(".txt")


def write_yolo(yolo_dir: Path, plan: ExportPlan, images_dir: Path) -> None:
    """Write Ultralytics YOLO tree, relative subset manifests, and UTF-8 data.yaml."""
    class_ids = {target.target_id: index for index, target in enumerate(plan.targets)}
    manifests: dict[str, list[str]] = {subset: [] for subset in plan.subsets}
    yolo_dir.mkdir(mode=0o755)
    (yolo_dir / "images").mkdir(mode=0o755)
    (yolo_dir / "labels").mkdir(mode=0o755)

    for item in plan.frames:
        frame = item.frame
        image_rel = yolo_image_path(item.file_name, item.split)
        label_rel = yolo_label_path(image_rel)
        manifests[item.split].append(f"./{image_rel.as_posix()}")

        (yolo_dir / image_rel.parent).mkdir(mode=0o755, parents=True, exist_ok=True)
        (yolo_dir / label_rel.parent).mkdir(mode=0o755, parents=True, exist_ok=True)
        link_or_copy_image(
            images_dir / item.file_name,
            yolo_dir / image_rel,
            plan.options.prefer_hardlinks,
        )

        rows: list[str] = []
        for box in frame.boxes:
            if box.target_id in class_ids:
                x, y, w, h = box.xywh
                fw = float(frame.width)
                fh = float(frame.height)
                x1 = min(max(float(x), 0.0), fw)
                y1 = min(max(float(y), 0.0), fh)
                x2 = min(max(float(x) + float(w), x1), fw)
                y2 = min(max(float(y) + float(h), y1), fh)
                bw = min(1.0, max(0.0, (x2 - x1) / fw))
                bh = min(1.0, max(0.0, (y2 - y1) / fh))
                cx = min(1.0 - bw / 2.0, max(bw / 2.0, (x1 + x2) / (2.0 * fw)))
                cy = min(1.0 - bh / 2.0, max(bh / 2.0, (y1 + y2) / (2.0 * fh)))
                coords = (cx, cy, bw, bh)
                rows.append(
                    f"{class_ids[box.target_id]} "
                    + " ".join(f"{val:.17g}" for val in coords)
                )
        write_text_fsync(yolo_dir / label_rel, "".join(f"{row}\n" for row in rows))

    yaml_lines = ["path: ./"]
    for subset, paths in manifests.items():
        key = "train" if subset == "all" else subset
        yaml_lines.append(f"{key}: {key}.txt")
        write_text_fsync(yolo_dir / f"{key}.txt", "".join(f"{path}\n" for path in paths))
    yaml_lines.append(f"nc: {len(class_ids)}")
    yaml_lines.append("names:" if class_ids else "names: {}")
    yaml_lines.extend(
        f"  {index}: {_yaml_quote(target.name)}"
        for index, target in enumerate(plan.targets)
    )
    write_text_fsync(yolo_dir / "data.yaml", "\n".join(yaml_lines) + "\n")


def write_yolo_zip(yolo_dir: Path, zip_path: Path) -> None:
    """Archive the exact YOLO tree at canonical POSIX paths relative to yolo_dir."""
    with ZipFile(zip_path, "x", compression=ZIP_DEFLATED) as archive:
        for path in sorted(yolo_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(yolo_dir).as_posix())
    with zip_path.open("r+b") as handle:
        os.fsync(handle.fileno())


def _safe_posix_path(value: str) -> PurePosixPath:
    cleaned = value.removeprefix("./")
    require_contract(
        bool(cleaned)
        and "\\" not in cleaned
        and "\0" not in cleaned
        and all(part not in ("", ".", "..") for part in cleaned.split("/"))
        and not re.match(r"^[a-zA-Z]:", cleaned),
        f"Unsafe YOLO path {cleaned!r}",
    )
    return PurePosixPath(cleaned)


def _yaml_scalar(value: str) -> str:
    if value.startswith('"'):
        return str(json.loads(value))
    if value.startswith("'"):
        require_contract(value.endswith("'"), f"Invalid YAML scalar {value!r}")
        return value[1:-1].replace("''", "'")
    return value


def _read_yolo_yaml(text: str) -> tuple[dict[str, str], dict[int, str]]:
    require_contract(
        not any(_is_yaml_illegal_char(ch) for ch in text),
        "YOLO data.yaml contains unescaped YAML-illegal control or line-separator characters",
    )
    options: dict[str, str] = {}
    names: dict[int, str] = {}
    reading_names = False

    for line in _split_lines_lf(text):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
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
                key, raw_name = entry.split(":", 1)
                index, name = int(_yaml_scalar(key.strip())), _yaml_scalar(raw_name.strip())
            require_contract(index not in names, f"Duplicate YOLO class index {index}")
            names[index] = name
            continue

        key, value = (part.strip() for part in line.split(":", 1))
        require_contract(key not in options, f"Duplicate YOLO YAML key {key}")
        options[key] = _yaml_scalar(value)
        reading_names = key == "names" and not value
        if key == "names" and value:
            items = json.loads(value)
            require_contract(
                isinstance(items, (dict, list)), "Invalid flow-style YOLO names"
            )
            entries = items.items() if isinstance(items, dict) else enumerate(items)
            for idx, name in entries:
                int_idx = int(idx)
                require_contract(
                    int_idx not in names, f"Duplicate YOLO class index {int_idx}"
                )
                names[int_idx] = str(name)

    require_contract(
        "names" in options
        and set(names) == set(range(len(names)))
        and all(isinstance(name, str) and bool(name) for name in names.values()),
        "YOLO names must have consecutive 0-based class indexes and nonempty names",
    )
    require_unique(names.values(), "YOLO class name")
    if "nc" in options:
        require_contract(
            int(options["nc"]) == len(names), "YOLO nc differs from names count"
        )
    return options, names


def _archive_files(archive: ZipFile) -> set[PurePosixPath]:
    members: list[PurePosixPath] = []
    files: set[PurePosixPath] = set()
    for entry in archive.infolist():
        raw_path = entry.orig_filename.removesuffix("/")
        posix_path = _safe_posix_path(raw_path)
        require_contract(
            posix_path.as_posix() == raw_path,
            f"Noncanonical ZIP member {entry.filename!r}",
        )
        members.append(posix_path)
        if not entry.is_dir():
            files.add(posix_path)
    require_unique(members, "ZIP member")
    return files


def _parse_yolo_boxes(
    text: str,
    categories: dict[int, str],
    size: tuple[int, int],
    label_rel: PurePosixPath,
) -> list[tuple[int, XYWH]]:
    boxes: list[tuple[int, XYWH]] = []
    width, height = size
    for row in _split_lines_lf(text):
        if not row.strip():
            continue
        parts = row.split()
        require_contract(len(parts) == 5, f"{label_rel} requires five detection columns")
        cls = int(parts[0])
        cx, cy, bw, bh = map(float, parts[1:])
        require_contract(
            cls in categories
            and all(0 <= val <= 1 for val in (cx, cy, bw, bh))
            and bw > 0
            and bh > 0,
            f"{label_rel} has invalid YOLO class or normalized box",
        )
        require_contract(
            cx - bw / 2 >= -1e-12
            and cy - bh / 2 >= -1e-12
            and cx + bw / 2 <= 1 + 1e-12
            and cy + bh / 2 <= 1 + 1e-12,
            f"{label_rel} has a YOLO box extending beyond the image",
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


def _same_boxes(
    expected: list[tuple[int, XYWH]],
    actual: list[tuple[int, XYWH]],
    tolerance: float,
) -> bool:
    if Counter(cat for cat, _ in expected) != Counter(cat for cat, _ in actual):
        return False
    if Counter(expected) == Counter(actual):
        return True
    candidates = [
        [
            j
            for j, (other_cat, other_box) in enumerate(actual)
            if cat == other_cat
            and max(abs(a - b) for a, b in zip(box, other_box)) <= tolerance
        ]
        for cat, box in expected
    ]
    owned: dict[int, int] = {}
    assigned: dict[int, int] = {}
    for index in sorted(range(len(expected)), key=lambda i: len(candidates[i])):
        pending: deque[int] = deque([index])
        visited: dict[int, int] = {}
        while pending:
            owner = pending.popleft()
            for candidate in candidates[owner]:
                if candidate in visited:
                    continue
                visited[candidate] = owner
                if candidate in owned:
                    pending.append(owned[candidate])
                    continue
                cur: int | None = candidate
                while cur is not None:
                    owner = visited[cur]
                    prev = assigned.get(owner)
                    assigned[owner] = cur
                    owned[cur] = owner
                    cur = prev
                pending.clear()
                break
        if index not in assigned:
            return False
    return True


def _read_yolo_tree(
    files: set[PurePosixPath],
    read_text: Callable[[PurePosixPath], str],
    read_size: Callable[[PurePosixPath], tuple[int, int]],
    splits: dict[str, set[PurePosixPath]],
) -> tuple[dict[int, str], dict[str, tuple[int, int]], dict[str, list[tuple[int, XYWH]]]]:
    options, categories = _read_yolo_yaml(read_text(PurePosixPath("data.yaml")))
    root_value = options.get("path", "./")
    root = (
        PurePosixPath()
        if root_value in (".", "./")
        else _safe_posix_path(root_value)
    )
    images = {
        path
        for path in files
        if "images" in path.parts[:-1] and path.suffix.lower() in _IMAGE_SUFFIXES
    }
    subset_keys = {"train", "val", "test"} & options.keys()
    require_contract(
        subset_keys == splits.keys(),
        "YOLO YAML subsets differ from labels.csv splits",
    )

    listed: list[PurePosixPath] = []
    manifests: set[PurePosixPath] = set()
    for subset in ("train", "val", "test"):
        if subset not in options:
            continue
        reference = root / _safe_posix_path(options[subset])
        require_contract(
            reference == PurePosixPath(f"{subset}.txt"),
            f"YOLO {subset} manifest differs from contract",
        )
        manifests.add(reference)
        paths = [
            root / _safe_posix_path(line.strip())
            for line in _split_lines_lf(read_text(reference))
            if line.strip()
        ]
        require_contract(
            set(paths) == splits[subset],
            f"YOLO {subset} manifest differs from labels.csv",
        )
        listed.extend(paths)

    image_paths = require_unique(listed, "YOLO manifest image")
    label_paths = {yolo_label_path(path) for path in image_paths}
    require_unique((path.name for path in image_paths), "YOLO image basename")
    require_contract(
        len(label_paths) == len(image_paths), "YOLO images share a label path"
    )
    actual_labels = {
        path for path in files if path.suffix == ".txt" and "labels" in path.parts[:-1]
    }
    require_contract(
        image_paths == images
        and label_paths == actual_labels
        and files == images | label_paths | manifests | {PurePosixPath("data.yaml")},
        "YOLO images, labels, manifests or data.yaml do not match the pack layout",
    )

    sizes: dict[str, tuple[int, int]] = {}
    boxes: dict[str, list[tuple[int, XYWH]]] = {}
    for path in sorted(image_paths):
        size = read_size(path)
        sizes[path.name] = size
        label_rel = yolo_label_path(path)
        boxes[path.name] = _parse_yolo_boxes(
            read_text(label_rel), categories, size, label_rel
        )
    return categories, sizes, boxes


def verify_yolo_artifacts(
    pack_dir: Path,
    *,
    image_paths: dict[str, Path],
    expected_sizes: dict[str, tuple[int, int]],
    expected_categories: dict[int, str],
    expected_coco_boxes: dict[str, list[tuple[int, XYWH]]],
    assignments: dict[str, str],
    split_mode: SplitMode,
) -> None:
    """Verify yolo/ tree and cvat_yolo_ultralytics.zip match COCO boxes and images/."""
    subsets: dict[str, set[PurePosixPath]] = (
        {"train": set(), "val": set()}
        if split_mode == SplitMode.VIDEO_HASH_80_20
        else {"train": set()}
    )
    for name, split in assignments.items():
        subsets["train" if split == "all" else split].add(yolo_image_path(name, split))

    yolo_dir = pack_dir / "yolo"
    files = {
        PurePosixPath(path.relative_to(yolo_dir).as_posix())
        for path in yolo_dir.rglob("*")
        if path.is_file()
    }
    categories, sizes, boxes = _read_yolo_tree(
        files,
        lambda rel: (yolo_dir / rel).read_text(encoding="utf-8"),
        lambda rel: image_size_jpeg(yolo_dir / rel),
        subsets,
    )
    require_contract(sizes == expected_sizes, "YOLO dimensions differ from images/")
    require_contract(
        categories == expected_categories,
        "YOLO data.yaml categories differ from class_map.json",
    )

    for name, split in assignments.items():
        converted = [(cat + 1, box) for cat, box in boxes[name]]
        require_contract(
            _same_boxes(expected_coco_boxes[name], converted, 1e-6),
            f"YOLO and COCO boxes differ for {name}",
        )
        with (
            image_paths[name].open("rb") as original,
            (yolo_dir / yolo_image_path(name, split)).open("rb") as copy,
        ):
            require_contract(
                file_sha256(original) == file_sha256(copy),
                f"YOLO image differs from images/{name}",
            )

    with ZipFile(pack_dir / "cvat_yolo_ultralytics.zip") as archive:
        require_contract(
            _archive_files(archive) == files,
            "YOLO ZIP file set differs from yolo/",
        )
        for rel in sorted(files):
            with (
                archive.open(rel.as_posix()) as member,
                (yolo_dir / rel).open("rb") as original,
            ):
                require_contract(
                    file_sha256(member) == file_sha256(original),
                    f"YOLO ZIP content differs for {rel}",
                )
