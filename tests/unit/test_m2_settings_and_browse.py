"""Unit & API tests for M2-01, M2-02, M2-05: settings validation, whitelist, and /api/fs/browse."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frame_labeler import SERVICE_NAME
from frame_labeler.api.app import create_app
from frame_labeler.api.routes import endpoints as endpoints_routes
from frame_labeler.api.routes import settings as settings_routes
from frame_labeler.config import Config
from frame_labeler.db.migrations import V1_SETTINGS

CSRF_HEADERS = {"Origin": "http://testserver", "X-Requested-With": SERVICE_NAME}


def _build_m2_app(config: Config) -> FastAPI:
    app = create_app(config)
    # Insert settings & endpoints routers before the catch-all "/" StaticFiles mount.
    static_mount = app.router.routes.pop()
    app.include_router(settings_routes.router)
    app.include_router(endpoints_routes.router)
    app.router.routes.append(static_mount)
    return app


def test_m2_05_settings_defaults_persistence_and_disk_threshold(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    video_root = tmp_path / "videos"
    video_root.mkdir()

    with TestClient(_build_m2_app(config)) as client:
        initial = client.get("/api/settings")
        assert initial.status_code == 200
        assert initial.json() == V1_SETTINGS
        assert initial.json()["inference_defaults"]["full_tile_coverage"] == 0.95

        # CSRF enforced on PUT /api/settings.
        assert client.put("/api/settings", json={"min_free_disk_gb": 5.0}).status_code == 403

        # Partial update: set roots, disk threshold, interval, and disable full_tile_coverage (0).
        resp = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={
                "allowed_video_roots": [str(video_root), f"{video_root}/"],
                "min_free_disk_gb": 25.5,
                "default_frame_interval_sec": 5.0,
                "blank_filter": {"enabled": False, "preset": "strict", "black_mean_max": 20.0},
                "dedup": {"scope": "GLOBAL", "max_hamming": 8},
                "inference_defaults": {
                    "batch_size": 12,
                    "tile_mode": "GRID_2X2",
                    "full_tile_coverage": 0,
                },
            },
        )
        assert resp.status_code == 200
        updated = resp.json()
        assert updated["allowed_video_roots"] == [str(video_root)]
        assert updated["min_free_disk_gb"] == 25.5
        assert updated["default_frame_interval_sec"] == 5.0
        assert updated["blank_filter"]["enabled"] is False
        assert updated["blank_filter"]["preset"] == "custom"
        assert updated["blank_filter"]["black_mean_max"] == 20.0
        assert updated["blank_filter"]["white_mean_min"] == 238.0
        assert updated["dedup"]["scope"] == "GLOBAL"
        assert updated["dedup"]["preset"] == "custom"
        assert updated["dedup"]["max_hamming"] == 8
        assert updated["inference_defaults"]["batch_size"] == 12
        assert updated["inference_defaults"]["tile_mode"] == "GRID_2X2"
        assert updated["inference_defaults"]["full_tile_coverage"] == 0.0

        # System status picks up persisted min_free_disk_gb immediately.
        assert client.get("/api/system/status").json()["min_free_disk_gb"] == 25.5

    # Re-open app from same SQLite database to prove full persistence across restarts.
    with TestClient(_build_m2_app(config)) as client:
        reloaded = client.get("/api/settings").json()
        assert reloaded["allowed_video_roots"] == [str(video_root)]
        assert reloaded["min_free_disk_gb"] == 25.5
        assert reloaded["default_frame_interval_sec"] == 5.0
        assert reloaded["dedup"]["scope"] == "GLOBAL"
        assert reloaded["inference_defaults"]["full_tile_coverage"] == 0.0


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"default_frame_interval_sec": 0.5},
        {"default_frame_interval_sec": 3600.5},
        {"default_frame_interval_sec": True},
        {"default_frame_interval_sec": "2.0"},
        {"min_free_disk_gb": -1.0},
        {"min_free_disk_gb": False},
        {"min_free_disk_gb": None},
        {"allowed_video_roots": ["relative/videos"]},
        {"allowed_video_roots": ["/tmp/../etc"]},
        {"allowed_video_roots": ["/tmp/\x00bad"]},
        {"allowed_video_roots": "/tmp/not-a-list"},
        {"blank_filter": {"black_mean_max": 250.0, "white_mean_min": 245.0}},
        {"blank_filter": {"preset": "invalid"}},
        {"blank_filter": {"unknown_knob": 1}},
        {"dedup": {"scope": "INVALID"}},
        {"dedup": {"max_hamming": 65}},
        {"dedup": {"max_hamming": True}},
        {"inference_defaults": {"tile_mode": "GRID_4X4"}},
        {"inference_defaults": {"tile_overlap": 0.5}},
        {"inference_defaults": {"full_tile_coverage": -0.01}},
        {"inference_defaults": {"full_tile_coverage": 1.01}},
        {"inference_defaults": {"nms_iou": 0.0}},
        {"inference_defaults": {"batch_size": 0}},
        {"inference_defaults": {"batch_size": True}},
        {"unknown_top_level": 123},
    ],
)
def test_m2_05_settings_rejects_invalid_values(tmp_path: Path, bad_payload: dict) -> None:
    config = Config(data_dir=tmp_path / "data")
    with TestClient(_build_m2_app(config)) as client:
        resp = client.put("/api/settings", headers=CSRF_HEADERS, json=bad_payload)
        assert resp.status_code == 422
        body = resp.json()
        assert body["error_code"] == "VALIDATION_ERROR"


def test_m2_01_empty_whitelist_rejects_all_browse_calls(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    some_dir = tmp_path / "videos"
    some_dir.mkdir()

    with TestClient(_build_m2_app(config)) as client:
        r_root = client.get("/api/fs/browse")
        assert r_root.status_code == 403
        assert r_root.json()["error_code"] == "FORBIDDEN"

        r_path = client.get("/api/fs/browse", params={"path": str(some_dir)})
        assert r_path.status_code == 403
        assert r_path.json()["error_code"] == "FORBIDDEN"


def test_m2_01_m2_02_browse_whitelist_traversal_symlinks_and_video_filtering(
    tmp_path: Path,
) -> None:
    config = Config(data_dir=tmp_path / "data")
    allowed = tmp_path / "allowed"
    sub = allowed / "flight_01"
    nested = sub / "nested"
    outside = tmp_path / "outside"
    for directory in (allowed, sub, nested, outside):
        directory.mkdir(parents=True)

    # Supported video extensions (mixed case) inside allowed tree.
    (allowed / "root_clip.MP4").write_bytes(b"mp4data")
    (allowed / "notes.txt").write_text("not a video", encoding="utf-8")
    (allowed / "thumb.jpg").write_bytes(b"jpgdata")
    (sub / "a.mov").write_bytes(b"movdata")
    (sub / "b.MkV").write_bytes(b"mkvdata")
    (sub / "c.avi").write_bytes(b"avidata")
    (sub / "d.webm").write_bytes(b"webmdata")
    (nested / "e.M4V").write_bytes(b"m4vdata")

    # Outside sensitive data + escaping symlinks inside allowed.
    (outside / "secret.mp4").write_bytes(b"secretmp4")
    (allowed / "escape_dir").symlink_to(outside)
    (allowed / "escape_video.mp4").symlink_to(outside / "secret.mp4")
    (allowed / "fake_video.mp4").symlink_to(allowed / "notes.txt")
    # Symlink cycle inside allowed directory must not loop infinitely.
    (nested / "loop_back").symlink_to(sub)

    with TestClient(_build_m2_app(config)) as client:
        set_resp = client.put(
            "/api/settings",
            headers=CSRF_HEADERS,
            json={"allowed_video_roots": [str(allowed)]},
        )
        assert set_resp.status_code == 200

        # Omitted path returns configured roots summary (6 legitimate videos, 0 outside).
        roots_resp = client.get("/api/fs/browse")
        assert roots_resp.status_code == 200
        roots_body = roots_resp.json()
        assert roots_body["path"] is None
        assert len(roots_body["roots"]) == 1
        root_entry = roots_body["roots"][0]
        assert root_entry["path"] == str(allowed.resolve())
        assert root_entry["exists"] is True
        assert root_entry["subdir_count"] == 1
        assert root_entry["video_count"] == 1
        assert root_entry["recursive_video_count"] == 6

        # Browse allowed root: only flight_01 dir & root_clip.MP4 shown (no txt/jpg/escapes/fake).
        browse_root = client.get("/api/fs/browse", params={"path": str(allowed)})
        assert browse_root.status_code == 200
        body = browse_root.json()
        assert body["parent_path"] is None
        assert [d["name"] for d in body["directories"]] == ["flight_01"]
        assert body["directories"][0]["video_count"] == 4
        assert body["directories"][0]["recursive_video_count"] == 5
        assert [v["name"] for v in body["videos"]] == ["root_clip.MP4"]
        assert body["video_count"] == 1
        assert body["recursive_video_count"] == 6

        # Browse subdirectory: sees all supported video formats & nested dir.
        browse_sub = client.get("/api/fs/browse", params={"path": str(sub)})
        assert browse_sub.status_code == 200
        sub_body = browse_sub.json()
        assert sub_body["parent_path"] == str(allowed.resolve())
        assert [d["name"] for d in sub_body["directories"]] == ["nested"]
        assert [v["name"] for v in sub_body["videos"]] == ["a.mov", "b.MkV", "c.avi", "d.webm"]

        # '..' traversal attacks -> 403.
        assert (
            client.get("/api/fs/browse", params={"path": f"{allowed}/../outside"}).status_code
            == 403
        )
        assert client.get("/api/fs/browse", params={"path": f"{sub}/.."}).status_code == 403

        # Direct outside path & symlink escape -> 403.
        assert client.get("/api/fs/browse", params={"path": str(outside)}).status_code == 403
        assert (
            client.get("/api/fs/browse", params={"path": str(allowed / "escape_dir")}).status_code
            == 403
        )
        assert (
            client.get(
                "/api/fs/browse", params={"path": str(allowed / "escape_video.mp4")}
            ).status_code
            == 403
        )

        # Missing dir inside root -> 404; regular file inside root -> 400.
        assert (
            client.get("/api/fs/browse", params={"path": str(allowed / "missing_dir")}).status_code
            == 404
        )
        assert (
            client.get(
                "/api/fs/browse", params={"path": str(allowed / "root_clip.MP4")}
            ).status_code
            == 400
        )
