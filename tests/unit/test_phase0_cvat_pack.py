import csv
import errno
import importlib.util
import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from struct import unpack_from
from zipfile import ZipFile

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/phase0_verify_cvat_pack.py"
FIXTURES = ROOT / "tests/fixtures/phase0_cvat"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.fixture(scope="module")
def api():
    spec = importlib.util.spec_from_file_location("phase0_verify_cvat_pack", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        yield module


@pytest.fixture(scope="module")
def oracle():
    return read_json(FIXTURES / "expected_static.json")


@pytest.fixture
def pack(api, tmp_path):
    return api.generate_sample_pack(tmp_path / "pack")


def test_sample_frame_identity_and_provenance(pack, oracle):
    expected = set(oracle["boxes_per_frame"])
    paths = list((pack / "images").iterdir())
    assert len(paths) == len(expected)
    assert {path.name for path in paths} == expected
    sources = {row["file_name"]: row for row in read_rows(pack / "sources.csv")}
    assert set(sources) == expected
    assert {row["source_video_path"] for row in sources.values()} == {
        "site_a/flight.mp4",
        "site_b/flight.mp4",
    }
    left, right = sources[oracle["complete_multi"]], sources[oracle["unknown_pts"]]
    assert left["target_t_ms"] == right["target_t_ms"] == "120"
    assert left["video_sha256"] != right["video_sha256"]
    assert left["actual_pts_ms"] == "121"
    assert right["actual_pts_ms"] == ""
    assert (right["width"], right["height"]) == ("96", "128")
    assert json.loads(right["hit_targets"]) == ["tower_crane"]
    assert json.loads(right["model_nodes"]) == ["synthetic-b"]
    assert json.loads(right["parser_versions"]) == ["wevisone_token:v1"]


def test_utf8_and_zero_hit_class_mapping(api, pack, tmp_path, oracle):
    mapping = read_json(pack / "class_map.json")
    assert mapping["omitted_zero_hit_targets"] == [
        {"target_id": "never_hit", "name": "未命中目标"}
    ]
    assert mapping["exported_classes"] == [
        {
            "yolo_class_id": 0,
            "coco_category_id": 1,
            "target_id": "excavator",
            "name": "挖掘机",
        },
        {
            "yolo_class_id": 1,
            "coco_category_id": 2,
            "target_id": "tower_crane",
            "name": "塔吊",
        },
    ]
    assert mapping["split_algorithm_version"] == "video-sha256-mod10-v1"
    assert "未命中目标" not in read_rows(pack / "labels.csv")[0]
    yaml_bytes = (pack / "yolo/data.yaml").read_bytes()
    with ZipFile(pack / "cvat_yolo_ultralytics.zip") as archive:
        assert archive.read("data.yaml") == yaml_bytes
    for name in oracle["exported_categories"].values():
        assert name.encode("utf-8") in yaml_bytes
        assert name.encode("utf-8") in (pack / "annotations_coco.json").read_bytes()
    assert b"\\u" not in yaml_bytes

    full = api.generate_sample_pack(
        tmp_path / "keep-zero", api.ExportConfig(omit_zero_hit=False)
    )
    kept = read_json(full / "class_map.json")
    assert kept["omitted_zero_hit_targets"] == []
    assert [
        (c["target_id"], c["yolo_class_id"], c["coco_category_id"])
        for c in kept["exported_classes"]
    ] == [
        ("excavator", 0, 1),
        ("never_hit", 1, 2),
        ("tower_crane", 2, 3),
    ]
    labels = {row["file_name"]: row for row in read_rows(full / "labels.csv")}
    assert labels[oracle["complete_multi"]]["未命中目标"] == "0"
    assert labels[oracle["partial_present"]]["未命中目标"] == ""


def test_preannotation_and_strict_coverage(api, pack, tmp_path, oracle):
    filtered, partial = oracle["filtered_only"], oracle["partial_present"]
    rows = {row["file_name"]: row for row in read_rows(pack / "labels.csv")}
    assert rows[filtered]["挖掘机"] == "1"
    assert rows[filtered]["塔吊"] == ""
    assert rows[filtered]["partial_coverage"] == "0"
    assert rows[partial]["挖掘机"] == "1"
    assert rows[partial]["塔吊"] == "0"
    assert rows[partial]["partial_coverage"] == "1"
    assert {row["split"] for row in rows.values()} == {"all"}
    gaps = {
        (r["file_name"], r["target_name"], r["view_index"], r["reason"])
        for r in read_rows(pack / "incomplete_review.csv")
    }
    assert gaps == {
        (filtered, "塔吊", "0", "FILTERED_ONLY:TOO_SMALL"),
        (partial, "挖掘机", "1", "TIMEOUT"),
        (partial, "未命中目标", "1", "MISSING_VIEW"),
    }

    strict = api.generate_sample_pack(
        tmp_path / "strict", api.ExportConfig(mode=api.ExportMode.STRICT_COMPLETE)
    )
    assert not (strict / "incomplete_review.csv").exists()
    assert {path.name for path in (strict / "images").iterdir()} == {
        oracle["complete_multi"],
        oracle["unknown_pts"],
    }
    assert api.verify_cvat_pack_static(strict) == {
        "ok": True,
        "errors": [],
        "frame_count": 2,
    }
    assert "用于训练前仍需人工复核" in (strict / "README.txt").read_text(
        encoding="utf-8"
    )


def test_hash_split_reproducible_and_single_video_override(api, tmp_path, oracle):
    config = api.ExportConfig(split_mode=api.SplitMode.VIDEO_HASH_80_20)
    first = api.generate_sample_pack(tmp_path / "one", config)
    second = api.generate_sample_pack(tmp_path / "two", config)
    assert (first / "labels.csv").read_bytes() == (second / "labels.csv").read_bytes()
    labels = read_rows(first / "labels.csv")
    assert Counter(row["split"] for row in labels) == {"train": 2, "val": 2}
    assert all(
        row["split"] == oracle["split_by_video"][row["video_id"]] for row in labels
    )
    for subset in ("train", "val"):
        coco = read_json(first / f"annotations_coco_{subset}.json")
        names = {r["file_name"] for r in labels if r["split"] == subset}
        assert {image["file_name"] for image in coco["images"]} == names
        assert (first / f"annotations_coco_{subset}.json").read_bytes() == (
            second / f"annotations_coco_{subset}.json"
        ).read_bytes()
        manifest = (first / "yolo" / f"{subset}.txt").read_text(encoding="utf-8")
        assert set(manifest.splitlines()) == {
            f"./images/{subset}/{name}" for name in names
        }
    assert api.verify_cvat_pack_static(first)["ok"]

    spec = read_json(FIXTURES / "sample_spec.json")
    spec["frames"] = [
        frame for frame in spec["frames"] if frame["video_id"] == "site_b"
    ]
    assert int(spec["videos"][1]["sha256"][:8], 16) % 10 >= 8
    single_spec = tmp_path / "single.json"
    write_json(single_spec, spec)
    single = api.generate_sample_pack(tmp_path / "single", config, single_spec)
    assert {row["split"] for row in read_rows(single / "labels.csv")} == {"train"}
    assert read_json(single / "annotations_coco_val.json")["images"] == []
    readme = (single / "README.txt").read_text(encoding="utf-8")
    assert "单视频全部进入 train" in readme and "train=2, val=0" in readme


def test_coco_yolo_zip_static_contract(api, pack, oracle):
    assert api.verify_cvat_pack_static(pack) == {
        "ok": True,
        "errors": [],
        "frame_count": 4,
    }
    coco = read_json(pack / "annotations_coco.json")
    assert coco["info"]["version"] == "1.0" and coco["licenses"] == []
    assert {str(c["id"]): c["name"] for c in coco["categories"]} == oracle[
        "exported_categories"
    ]
    images = {image["id"]: image for image in coco["images"]}
    assert (
        Counter(images[a["image_id"]]["file_name"] for a in coco["annotations"])
        == oracle["boxes_per_frame"]
    )
    with ZipFile(pack / "cvat_yolo_ultralytics.zip") as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {
            "data.yaml",
            "train.txt",
            *(f"images/train/{name}" for name in oracle["boxes_per_frame"]),
            *(
                f"labels/train/{Path(name).stem}.txt"
                for name in oracle["boxes_per_frame"]
            ),
        }
        for annotation in coco["annotations"]:
            image = images[annotation["image_id"]]
            name = image["file_name"]
            x, y, width, height = annotation["bbox"]
            assert 0 <= x < x + width <= image["width"]
            assert 0 <= y < y + height <= image["height"]
            assert annotation["area"] == width * height
            assert annotation["iscrowd"] == 0 and annotation["segmentation"] == []
            labels = archive.read(f"labels/train/{Path(name).stem}.txt").decode("utf-8")
            expected = (
                (x + width / 2) / image["width"],
                (y + height / 2) / image["height"],
                width / image["width"],
                height / image["height"],
            )
            assert any(
                int(cls) == annotation["category_id"] - 1
                and tuple(map(float, coords)) == pytest.approx(expected)
                for cls, *coords in map(str.split, labels.splitlines())
            )
    assert "UNVERIFIED" in (pack / "README.txt").read_text(encoding="utf-8")
    embedded = api.compare_cvat_roundtrip(pack, pack / "cvat_yolo_ultralytics.zip")
    assert embedded["ok"] and set(embedded["frames"]) == set(oracle["boxes_per_frame"])


@pytest.mark.parametrize(
    ("damage", "error_fragment"),
    [
        ("duplicate_csv", "Duplicate labels.csv"),
        ("unknown_as_negative", "invalid 塔吊 judgment"),
        ("missing_source", "sources.csv frame set"),
        ("wrong_image_size", "COCO frame names or dimensions"),
        ("out_of_bounds", "out-of-bounds"),
        ("present_without_box", "PRESENT targets"),
        ("missing_yolo_label", "YOLO images, labels"),
        ("invalid_normalized", "invalid YOLO class or normalized box"),
        ("class_rename", "YOLO data.yaml categories"),
        ("unsafe_zip", "Unsafe YOLO path"),
        ("zip_payload_differs", "YOLO ZIP content differs"),
        ("damaged_deflate", "invalid block type"),
        ("broken_zip", "File is not a zip file"),
    ],
)
def test_static_detects_contract_damage(api, pack, oracle, damage, error_fragment):
    if damage == "duplicate_csv":
        path = pack / "labels.csv"
        content = path.read_text(encoding="utf-8")
        path.write_text(content + content.splitlines()[1] + "\n", encoding="utf-8")
    elif damage == "unknown_as_negative":
        path = pack / "labels.csv"
        rows = path.read_text(encoding="utf-8").splitlines()
        rows = [
            row + "0" if row.startswith(oracle["filtered_only"] + ",") else row
            for row in rows
        ]
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    elif damage == "missing_source":
        path = pack / "sources.csv"
        path.write_text(
            "\n".join(path.read_text(encoding="utf-8").splitlines()[:-1]) + "\n",
            encoding="utf-8",
        )
    elif damage in {"wrong_image_size", "out_of_bounds", "present_without_box"}:
        path = pack / "annotations_coco.json"
        coco = read_json(path)
        if damage == "wrong_image_size":
            coco["images"][0]["width"] += 1
        elif damage == "out_of_bounds":
            coco["annotations"][0]["bbox"][0] = -0.01
        else:
            coco["annotations"] = [a for a in coco["annotations"] if a["id"] != 3]
        write_json(path, coco)
    elif damage in {"missing_yolo_label", "invalid_normalized"}:
        path = (
            pack
            / "yolo/labels/train"
            / Path(oracle["complete_multi"]).with_suffix(".txt")
        )
        if damage == "missing_yolo_label":
            path.unlink()
        else:
            path.write_text("0 0.5 0.5 1.001 0.1\n", encoding="utf-8")
    elif damage == "class_rename":
        path = pack / "yolo/data.yaml"
        path.write_text(
            path.read_text(encoding="utf-8").replace("挖掘机", "推土机"),
            encoding="utf-8",
        )
    else:
        path = pack / "cvat_yolo_ultralytics.zip"
        if damage == "unsafe_zip":
            with ZipFile(path, "a") as archive:
                archive.writestr("../outside.txt", "unsafe")
        elif damage == "zip_payload_differs":
            with ZipFile(path) as archive:
                members = {name: archive.read(name) for name in archive.namelist()}
            members["data.yaml"] += b"\n"
            with ZipFile(path, "w") as archive:
                for name, data in members.items():
                    archive.writestr(name, data)
        elif damage == "damaged_deflate":
            with ZipFile(path) as archive:
                offset = archive.getinfo("data.yaml").header_offset
            payload = bytearray(path.read_bytes())
            name_length, extra_length = unpack_from("<HH", payload, offset + 26)
            payload[offset + 30 + name_length + extra_length] = 255
            path.write_bytes(payload)
        else:
            path.write_bytes(b"broken")
    result = api.verify_cvat_pack_static(pack)
    assert not result["ok"]
    assert error_fragment in result["errors"][0]


@pytest.mark.parametrize(
    ("change", "issue"),
    [
        ("limit", None),
        ("beyond", "coordinates"),
        ("drop", "box_count"),
        ("filename", "missing_file"),
        ("class_per_image", "box_categories"),
    ],
)
def test_compare_coco_roundtrip(api, pack, tmp_path, oracle, change, issue):
    data = read_json(pack / "annotations_coco.json")
    if change == "drop":
        data["annotations"].pop(0)
    elif change == "filename":
        data["images"][0]["file_name"] = "different.jpg"
    elif change == "class_per_image":
        data["annotations"][0]["category_id"] = 2
    else:
        data["annotations"][0]["bbox"][0] += 1.0 if change == "limit" else 1.01
    # Allow reordered annotations and different annotation IDs in the returned file.
    data["annotations"].reverse()
    for annotation in data["annotations"]:
        annotation["id"] += 100
    result_path = tmp_path / "cvat.json"
    write_json(result_path, data)
    result = api.compare_cvat_roundtrip(pack, result_path)
    assert result["format"] == "COCO"
    assert result["ok"] == (issue is None)
    assert result["frames"][oracle["complete_multi"]]["issues"] == (
        [issue] if issue else []
    )
    if change == "filename":
        assert result["missing_files"] == [oracle["complete_multi"]]
        assert result["unexpected_files"] == ["different.jpg"]


@pytest.mark.parametrize("change", ["name", "id"])
def test_compare_reports_category_mapping_drift(api, pack, tmp_path, oracle, change):
    data = read_json(pack / "annotations_coco.json")
    if change == "name":
        data["categories"][0]["name"] = "推土机"
    else:
        data["categories"][0]["id"] = 10
        for annotation in data["annotations"]:
            if annotation["category_id"] == 1:
                annotation["category_id"] = 10
    changed = tmp_path / "reexport.json"
    write_json(changed, data)
    report = api.compare_cvat_roundtrip(pack, changed)
    assert not report["ok"]
    assert report["category_mismatches"][0]["id"] == 1
    assert report["category_mismatches"][0]["expected"] == "挖掘机"
    assert "category_mapping" in report["frames"][oracle["complete_multi"]]["issues"]


@pytest.mark.parametrize(
    ("change", "issue"),
    [
        ("limit", None),
        ("beyond", "coordinates"),
        ("drop", "box_count"),
    ],
)
def test_compare_cvat_yolo_archive_without_images(
    api, pack, tmp_path, oracle, change, issue
):
    names = list(oracle["boxes_per_frame"])
    changed = tmp_path / "reexport.zip"
    with ZipFile(changed, "w") as archive:
        archive.writestr(
            "data.yaml",
            'path: . # root\ntrain: train.txt\nnames:\n  0: "\\u6316\\u6398\\u673A"\n  1: 塔吊\n',
        )
        archive.writestr(
            "train.txt", "".join(f"./images/train/{name}\n" for name in names)
        )
        for name in names:
            label = Path(name).with_suffix(".txt").name
            lines = (
                (pack / "yolo/labels/train" / label)
                .read_text(encoding="utf-8")
                .splitlines()
            )
            if name == oracle["complete_multi"]:
                if change == "drop":
                    lines.pop(0)
                else:
                    category, cx, cy, width, height = lines[0].split()
                    shifted = float(cx) + (1.0 if change == "limit" else 1.02) / 128
                    lines[0] = f"{category} {shifted} {cy} {width} {height}"
                lines.reverse()
            archive.writestr(f"labels/train/{label}", "\n".join(lines) + "\n")
    result = api.compare_cvat_roundtrip(pack, changed)
    assert result["format"] == "YOLO" and not result["errors"]
    assert result["ok"] == (issue is None)
    assert result["frames"][oracle["complete_multi"]]["issues"] == (
        [issue] if issue else []
    )


@pytest.fixture
def writer_input(api, tmp_path):
    source = tmp_path / "original.jpg"
    with Image.new("RGB", (64, 48)) as image:
        image.save(source)
    target = api.Target("a", "挖掘机")
    video = api.Video("a", "site_a/flight.mp4", "a" * 64)
    frame = api.Frame(
        1,
        video.video_id,
        0,
        None,
        64,
        48,
        source,
        (api.Judgment("a", 0, api.JudgmentStatus.PRESENT),),
        (api.Box("a", (12, 12, 16, 16)),),
    )
    return target, video, frame


def test_reusable_writers_and_cross_device_fallback(
    api, tmp_path, monkeypatch, writer_input
):
    target, video, frame = writer_input
    no_hits = replace(
        frame,
        frame_id=2,
        judgments=(api.Judgment("a", 0, api.JudgmentStatus.ABSENT),),
        boxes=(),
    )
    deleted = replace(frame, frame_id=3, deleted_by_user=True)
    plan = api.prepare_export([target], [video], [deleted, no_hits, frame])
    assert [entry.frame.frame_id for entry in plan.frames] == [1]
    assert plan.deleted_frame_count == 1

    linked = api.write_export_pack(tmp_path / "linked", plan)
    link = next((linked / "images").iterdir())
    assert link.samefile(frame.image_path)

    def cross_device(*args):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(api.os, "link", cross_device)
    copied = api.write_export_pack(tmp_path / "copied", plan)
    image = next((copied / "images").iterdir())
    assert not image.samefile(frame.image_path)
    assert image.read_bytes() == frame.image_path.read_bytes()
    assert api.verify_cvat_pack_static(copied)["ok"]
    with pytest.raises(FileExistsError):
        api.write_export_pack(copied, plan)


def test_input_rejects_frame_collisions_and_present_without_legal_boxes(
    api, writer_input
):
    target, video, frame = writer_input
    other = api.Video("b", "site_b/flight.mp4", "a" * 8 + "b" * 56)
    with pytest.raises(ValueError, match="global frame ID"):
        api.prepare_export(
            [target], [video, other], [frame, replace(frame, video_id=other.video_id)]
        )
    plan = api.prepare_export(
        [target],
        [video, other],
        [
            frame,
            replace(frame, frame_id=2, video_id=other.video_id),
        ],
    )
    assert {item.file_name for item in plan.frames} == {
        "aaaaaaaa_1_t0.jpg",
        "aaaaaaaa_2_t0.jpg",
    }
    with pytest.raises(ValueError, match="PRESENT"):
        api.prepare_export([target], [video], [replace(frame, boxes=())])
    invalid_box = api.Box("a", (63, 0, 2, 4))
    with pytest.raises(ValueError, match="out-of-bounds"):
        api.prepare_export([target], [video], [replace(frame, boxes=(invalid_box,))])


def test_strict_omits_a_class_that_hits_only_an_excluded_frame(api, writer_input):
    target, video, frame = writer_input
    another = api.Target("b", "塔吊")
    complete = replace(
        frame,
        judgments=(*frame.judgments, api.Judgment("b", 0, api.JudgmentStatus.ABSENT)),
    )
    incomplete = replace(
        complete,
        frame_id=2,
        judgments=(
            api.Judgment("a", 0, api.JudgmentStatus.UNJUDGED, "TIMEOUT"),
            api.Judgment("b", 0, api.JudgmentStatus.PRESENT),
        ),
        boxes=(api.Box("b", (10, 10, 12, 12)),),
    )
    preannotation = api.prepare_export(
        [target, another], [video], [complete, incomplete]
    )
    strict = api.prepare_export(
        [target, another],
        [video],
        [complete, incomplete],
        api.ExportConfig(mode=api.ExportMode.STRICT_COMPLETE),
    )
    assert preannotation.targets == (target, another)
    assert strict.targets == (target,)
    assert strict.omitted_targets == (another,)


def test_cli_runs_from_outside_repository(tmp_path):
    destination = tmp_path / "cli"
    generated = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPT),
            "generate",
            str(destination),
            "--copy-images",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(generated.stdout)["cvat_roundtrip"] == "UNVERIFIED"
    checked = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "verify", str(destination)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(checked.stdout)["frame_count"] == 4
