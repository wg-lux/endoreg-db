"""Processed-video coordinates; original raw sequences remain in canonical history."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django.db import connection

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.video_storage import (
    CanonicalFrameTimeline,
    CanonicalTimestampTransformation,
    SegmentTimelineReference,
    SegmentTimelineRemapping,
    VideoArtifactProbe,
    VideoSourceTimelineEvidence,
    VideoStorageNormalizationEvidence,
)
from endoreg_db.services.video_storage.contracts import (
    VideoStorageNormalizationError,
    VideoStorageProfile,
)
from endoreg_db.utils.video.timeline import (
    VideoTimelineMapping,
    VideoTimelineMappingError,
    frame_number_to_seconds,
    presentation_timestamp_seconds,
    validate_persisted_frame_timestamp,
)
from endoreg_db.utils.structured_logging import emit_structured_event

if TYPE_CHECKING:
    from endoreg_db.models.media.frame.frame import Frame
    from endoreg_db.models.media.video.video_file import VideoFile

logger = logging.getLogger(__name__)


def timestamp_seconds(timeline: CanonicalFrameTimeline) -> list[float]:
    try:
        return native.presentation_sequence_seconds(
            (
                timeline.presentation_timestamps,
                (timeline.time_base_num, timeline.time_base_den),
            )
        )
    except ValueError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def frame_boundaries(
    timeline: CanonicalFrameTimeline, probe: VideoArtifactProbe
) -> list[float]:
    try:
        timestamps = timestamp_seconds(timeline)
        mapping = VideoTimelineMapping(
            fps=None,
            frame_count=len(timestamps),
            duration_seconds=probe.timeline.duration_seconds,
            requires_persisted_pts=True,
            first_timestamp_seconds=timestamps[0],
        )
        validate_persisted_frame_timestamp(mapping, len(timestamps) - 1, timestamps[-1])
        terminal = frame_number_to_seconds(
            mapping, len(timestamps), persisted_timestamp=None
        )
    except VideoTimelineMappingError as exc:
        raise VideoStorageNormalizationError(str(exc)) from exc
    return [*timestamps, terminal]


def nearest_boundary(boundaries: list[float], target: float) -> int:
    return native.nearest_processed_boundary((boundaries, target))


def validate_processed_coordinates(
    timestamps: CanonicalTimestampTransformation,
    *,
    source: VideoArtifactProbe,
    output: VideoArtifactProbe,
    profile: VideoStorageProfile,
) -> None:
    before = frame_boundaries(timestamps.before, source)
    after = frame_boundaries(timestamps.after, output)
    try:
        duration_tolerance = native.validated_processed_duration_tolerance(
            (len(before), source.timeline.duration_seconds),
            (len(after), output.timeline.duration_seconds),
            source.timeline.fps,
            profile.max_duration_drift_seconds,
        )
    except ValueError as exc:
        raise VideoStorageNormalizationError(str(exc)) from exc
    tick = presentation_timestamp_seconds(
        1, timestamps.after.time_base_num, timestamps.after.time_base_den
    )
    try:
        native.validate_processed_relative_drift(
            before, after, duration_tolerance, tick
        )
    except ValueError as exc:
        raise VideoStorageNormalizationError(str(exc)) from exc


def map_segment_boundary(
    segment: SegmentTimelineReference,
    *,
    before: list[float],
    after: list[float],
) -> SegmentTimelineRemapping:
    outcome = native.remap_processed_segment(
        before,
        after,
        (segment.segment_id, segment.end_frame),
        (
            segment.start_timestamp_seconds,
            segment.end_timestamp_seconds,
            segment.origin_timestamp_seconds,
        ),
    )
    if isinstance(outcome, str):
        raise VideoStorageNormalizationError(outcome)
    start, end = outcome
    mapped = SegmentTimelineReference(
        segment_id=segment.segment_id,
        start_frame=start,
        end_frame=end,
        start_timestamp_seconds=after[start],
        end_timestamp_seconds=after[end],
    )
    return SegmentTimelineRemapping(before=segment, after=mapped)


def _publish_time_segments(
    video: VideoFile,
    evidence: VideoStorageNormalizationEvidence,
    rows: list[Frame],
    before: list[float],
    after: list[float],
) -> list[SegmentTimelineRemapping]:
    from endoreg_db.models.label.annotation.video_segmentation_annotation import (
        VideoSegmentationAnnotation,
    )
    from endoreg_db.schemas.persisted_json import VideoFileMetaPayload

    time_segments = list(
        VideoSegmentationAnnotation.objects.select_for_update().filter(video_file=video)
    )
    if time_segments:
        if any(row.timestamp is None for row in rows):
            raise VideoStorageNormalizationError(
                "Time annotations require persisted frame PTS"
            )
        payload = VideoFileMetaPayload.model_validate(video.meta or {})
        active = payload.source_timeline
        duration = (
            active.source.timeline.duration_seconds
            if active
            else evidence.source.timeline.duration_seconds
        )
        before = [float(row.timestamp) for row in rows]
        before.append(before[0] + duration)
    recorded = list(evidence.segment_mappings)
    for row in time_segments:
        reference = SegmentTimelineReference(
            segment_id=row.pk,
            start_frame=nearest_boundary(before, row.start_time),
            end_frame=nearest_boundary(before, row.stop_time),
            start_timestamp_seconds=float(row.start_time),
            end_timestamp_seconds=float(row.stop_time),
        )
        mapping = map_segment_boundary(
            reference, before=before, after=after
        ).model_copy(
            update={"coordinate_kind": "video_segmentation_annotation"},
        )
        recorded.append(mapping)
        row.start_time = mapping.after.start_timestamp_seconds
        row.stop_time = mapping.after.end_timestamp_seconds
    VideoSegmentationAnnotation.objects.bulk_update(
        time_segments, ["start_time", "stop_time"]
    )
    return recorded


def publish_processed_coordinates(
    video: VideoFile, evidence: VideoStorageNormalizationEvidence
) -> None:
    """Run inside the generation publication transaction; never delete annotations."""
    from endoreg_db.models.media.frame.frame import Frame
    from endoreg_db.models.label.label_video_segment.label_video_segment import (
        LabelVideoSegment,
    )
    from endoreg_db.schemas.persisted_json import VideoFileMetaPayload
    from endoreg_db.services.video_files.frames import initialize_video_frames

    if not connection.in_atomic_block:
        raise RuntimeError("Processed coordinates require the publication transaction")
    timestamps = evidence.canonical_timestamps
    if (
        timestamps is None
        or timestamps.after.content_hash != video.processed_video_hash
    ):
        raise VideoStorageNormalizationError(
            "Processed coordinate proof does not match published identity"
        )
    before = frame_boundaries(timestamps.before, evidence.source)
    after = frame_boundaries(timestamps.after, evidence.output)
    rows = list(
        Frame.objects.select_for_update().filter(video=video).order_by("frame_number")
    )
    if not rows:
        video.frame_count = len(after) - 1
        initialize_video_frames(video)
        rows = list(Frame.objects.filter(video=video).order_by("frame_number"))
    if len(rows) != len(after) - 1 or any(
        row.frame_number != index for index, row in enumerate(rows)
    ):
        raise VideoStorageNormalizationError(
            "Persisted frame identities do not match processed frame count"
        )

    segments = list(
        LabelVideoSegment.objects.select_for_update()
        .filter(video_file=video)
        .prefetch_related("label")
    )
    try:
        plan = native.admit_processed_segments(
            [
                (
                    row.pk,
                    row.start_frame_number,
                    row.end_frame_number,
                    row.label is not None and row.label.name.lower() == "outside",
                )
                for row in segments
            ],
            [
                (
                    item.before.segment_id,
                    item.before.start_frame,
                    item.before.end_frame,
                    item.after.start_frame,
                    item.after.end_frame,
                )
                for item in evidence.segment_mappings
            ],
        )
    except native.NativeTimelineError as exc:
        raise VideoStorageNormalizationError(str(exc)) from exc
    for row, (start, end) in zip(segments, plan, strict=True):
        row.start_frame_number, row.end_frame_number = start, end
    LabelVideoSegment.objects.bulk_update(
        segments, ["start_frame_number", "end_frame_number"]
    )

    recorded = _publish_time_segments(video, evidence, rows, before, after)
    for index, row in enumerate(rows):
        row.timestamp = after[index]
        row.presentation_timestamp = timestamps.after.presentation_timestamps[index]
    Frame.objects.bulk_update(
        rows, ["timestamp", "presentation_timestamp"], batch_size=2000
    )

    meta = dict(video.meta or {})
    payload = VideoFileMetaPayload.model_validate(meta)
    history = payload.canonical_timeline_history
    if not history or history[-1].after.content_hash != video.processed_video_hash:
        raise VideoStorageNormalizationError(
            "Processed coordinates require matching canonical history"
        )
    history[-1] = history[-1].model_copy(update={"segment_mappings": recorded})
    meta["canonical_timeline_history"] = [
        item.model_dump(mode="json") for item in history
    ]
    meta["source_timeline"] = VideoSourceTimelineEvidence(
        persisted_at=datetime.now(UTC),
        source=evidence.output,
        timestamp_mapping="ffprobe_pts",
        artifact_kind="processed",
        content_hash=timestamps.after.content_hash,
        first_timestamp_seconds=after[0],
        end_timestamp_seconds=after[-1],
    ).model_dump(mode="json")
    video.meta = meta
    video.fps = evidence.output.timeline.fps
    video.duration = evidence.output.timeline.duration_seconds
    video.frame_count = len(after) - 1
    emit_structured_event(
        logger,
        "processed_timeline_mapped",
        video_id=video.pk,
        processed_content_hash=timestamps.after.content_hash,
        segment_count=len(recorded),
    )
