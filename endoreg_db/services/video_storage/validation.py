from __future__ import annotations

from datetime import UTC, datetime

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.video_storage import (
    SegmentTimelineReference,
    VideoArtifactProbe,
    VideoFpsResamplingEvidence,
    VideoStorageNormalizationEvidence,
    VideoTimelineContract,
    CanonicalTimestampTransformation,
)
from endoreg_db.services.video_storage.contracts import (
    VideoBitrateExceeded,
    VideoStorageNormalizationError,
    VideoStorageProfile,
    MeasuredAverageFrameRateDriftError,
)
from endoreg_db.services.video_storage.canonical_timelines import (
    assert_canonical_timeline_equivalence,
)
from endoreg_db.utils.video.encoding_standard import STANDARD_VIDEO_ENCODING
from endoreg_db.services.video_files.types import VideoArtifactKind
from endoreg_db.services.video_storage.processed_timelines import (
    validate_processed_coordinates,
    frame_boundaries,
    map_segment_boundary,
)


def _timeline_metadata(
    timeline: VideoTimelineContract,
) -> tuple[
    tuple[tuple[int, int], tuple[int, int] | None, tuple[int, int] | None],
    int,
    float,
    bool,
    bool,
]:
    nominal = timeline.nominal_frame_rate
    measured = timeline.measured_average_frame_rate
    return (
        (
            (timeline.fps_num, timeline.fps_den),
            (nominal.numerator, nominal.denominator) if nominal is not None else None,
            (measured.numerator, measured.denominator)
            if measured is not None
            else None,
        ),
        timeline.frame_count,
        timeline.duration_seconds,
        timeline.variable_frame_rate,
        timeline.time_base_num is not None,
    )


def assert_temporal_equivalence(
    source: VideoTimelineContract,
    output: VideoTimelineContract,
    *,
    profile: VideoStorageProfile,
) -> None:
    violation = native.video_temporal_metadata_violation(
        _timeline_metadata(source),
        _timeline_metadata(output),
        profile.fps_relative_tolerance,
        profile.max_duration_drift_seconds,
    )
    if violation is not None:
        measured_average_drift, message = violation
        if measured_average_drift:
            raise MeasuredAverageFrameRateDriftError(message)
        raise VideoStorageNormalizationError(message)


def _assert_duration_equivalence(
    source: VideoTimelineContract,
    output: VideoTimelineContract,
    *,
    profile: VideoStorageProfile,
) -> None:
    violation = native.video_duration_violation(
        (source.fps_num, source.fps_den),
        source.duration_seconds,
        output.duration_seconds,
        profile.max_duration_drift_seconds,
    )
    if violation is not None:
        raise VideoStorageNormalizationError(violation)


def assert_storage_compliance(
    output: VideoArtifactProbe,
    *,
    profile: VideoStorageProfile,
) -> None:
    if output.width > profile.max_width or output.height > profile.max_height:
        raise VideoStorageNormalizationError(
            "Output dimensions exceed profile: "
            f"{output.width}x{output.height}>"
            f"{profile.max_width}x{profile.max_height}"
        )
    if output.codec_name != STANDARD_VIDEO_ENCODING.codec_name:
        raise VideoStorageNormalizationError(
            f"Output codec {output.codec_name!r} is not H.264"
        )
    if output.pixel_format not in {STANDARD_VIDEO_ENCODING.pixel_format, "yuvj420p"}:
        raise VideoStorageNormalizationError(
            f"Output pixel format {output.pixel_format!r} is not YUV420P"
        )
    if (
        output.bit_rate_bps is not None
        and output.bit_rate_bps > profile.max_bit_rate_bps
    ):
        raise VideoBitrateExceeded(output.bit_rate_bps, profile.max_bit_rate_bps)
    maximum_size = profile.maximum_file_size(output.timeline.duration_seconds)
    if output.size_bytes > maximum_size:
        raise VideoStorageNormalizationError(
            f"Output size exceeds profile: {output.size_bytes}>{maximum_size}"
        )


def assert_normalization_source_supported(
    *,
    source: VideoArtifactProbe,
    profile: VideoStorageProfile,
) -> None:
    """Reject sources needing a separate resize or timeline-changing workflow."""
    if source.width > profile.max_width or source.height > profile.max_height:
        raise VideoStorageNormalizationError(
            "Source dimensions exceed profile and require explicit quarantine or "
            "a separately approved resize profile"
        )
    assert_temporal_equivalence(source.timeline, source.timeline, profile=profile)


def validate_normalized_output(
    *,
    source: VideoArtifactProbe,
    output: VideoArtifactProbe,
    profile: VideoStorageProfile,
    segments: list[SegmentTimelineReference] | None = None,
    canonical_timestamps: CanonicalTimestampTransformation | None = None,
    artifact_kind: VideoArtifactKind = VideoArtifactKind.RAW,
) -> VideoStorageNormalizationEvidence:
    assert_normalization_source_supported(source=source, profile=profile)
    if output.width != source.width or output.height != source.height:
        raise VideoStorageNormalizationError(
            "Canonical normalization must preserve source dimensions until the "
            "clinical frame-quality benchmark approves a resize profile"
        )
    processed_mapping = artifact_kind == VideoArtifactKind.PROCESSED
    if processed_mapping and canonical_timestamps is None:
        raise VideoStorageNormalizationError(
            "Processed remapping requires complete decoded timestamp proof"
        )
    if canonical_timestamps is not None:
        if (
            len(canonical_timestamps.before.presentation_timestamps)
            != source.timeline.frame_count
            or len(canonical_timestamps.after.presentation_timestamps)
            != output.timeline.frame_count
        ):
            raise VideoStorageNormalizationError(
                "Canonical timestamp proof does not match probed frame counts"
            )
        if processed_mapping:
            validate_processed_coordinates(
                canonical_timestamps, source=source, output=output, profile=profile
            )
        else:
            assert_canonical_timeline_equivalence(
                canonical_timestamps.before, canonical_timestamps.after
            )
    if not processed_mapping:
        if canonical_timestamps is None:
            assert_temporal_equivalence(
                source.timeline, output.timeline, profile=profile
            )
        else:
            # Complete decoded coordinates supersede container rate estimates.
            # Duration still bounds the terminal frame's display interval.
            _assert_duration_equivalence(
                source.timeline, output.timeline, profile=profile
            )
    assert_storage_compliance(output, profile=profile)
    mapped_segments = []
    if processed_mapping and canonical_timestamps is not None:
        before = frame_boundaries(canonical_timestamps.before, source)
        after = frame_boundaries(canonical_timestamps.after, output)
        mapped_segments = [
            map_segment_boundary(segment, before=before, after=after)
            for segment in segments or []
        ]
    return VideoStorageNormalizationEvidence(
        profile_name=profile.name,
        normalized_at=datetime.now(UTC),
        source=source,
        output=output,
        segment_timestamps=[item.after for item in mapped_segments]
        if processed_mapping
        else list(segments or []),
        temporal_equivalent=True,
        storage_compliant=True,
        canonical_timestamps=canonical_timestamps,
        segment_mappings=mapped_segments,
    )


def validate_annotation_fps_resample(
    *,
    source: VideoArtifactProbe,
    output: VideoArtifactProbe,
    max_fps: float,
    profile: VideoStorageProfile,
) -> VideoFpsResamplingEvidence:
    violation = native.video_annotation_resample_violation(
        _timeline_metadata(source.timeline),
        _timeline_metadata(output.timeline),
        ((source.width, source.height), (output.width, output.height)),
        max_fps,
        (profile.annotation_max_fps, profile.max_duration_drift_seconds),
    )
    if violation is not None:
        raise VideoStorageNormalizationError(violation)
    assert_storage_compliance(output, profile=profile)
    return VideoFpsResamplingEvidence(
        normalized_at=datetime.now(UTC),
        max_fps=max_fps,
        source=source,
        output=output,
    )
