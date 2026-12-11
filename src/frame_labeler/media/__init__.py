"""Read-only video probing and immutable frame extraction."""

from frame_labeler.media.extractor import (
    ExtractedFrame,
    FrameExtractionError,
    build_frame_filename,
    compute_sample_timestamps_ms,
    extract_frame_to_tmp,
    parse_showinfo_pts_ms,
    persist_frame_immutable,
)
from frame_labeler.media.video_probe import (
    FileFingerprint,
    FileStatSnapshot,
    VideoProbeError,
    VideoProbeResult,
    compute_file_fingerprint,
    compute_sample_sha256,
    parse_ffprobe_output,
    probe_video,
    stat_matches,
    take_stat_snapshot,
    verify_source_unchanged,
)

__all__ = [
    "ExtractedFrame",
    "FileFingerprint",
    "FileStatSnapshot",
    "FrameExtractionError",
    "VideoProbeError",
    "VideoProbeResult",
    "build_frame_filename",
    "compute_file_fingerprint",
    "compute_sample_sha256",
    "compute_sample_timestamps_ms",
    "extract_frame_to_tmp",
    "parse_ffprobe_output",
    "parse_showinfo_pts_ms",
    "persist_frame_immutable",
    "probe_video",
    "stat_matches",
    "take_stat_snapshot",
    "verify_source_unchanged",
]
