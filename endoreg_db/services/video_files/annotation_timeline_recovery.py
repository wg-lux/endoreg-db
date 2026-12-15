"""Explicit bounded repair of legacy coordinates on confirmed processed ordinals."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import connection

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.video_storage import (
    CanonicalFrameTimeline,
    SegmentTimelineReference,
    SegmentTimelineRemapping,
    VideoSourceTimelineEvidence,
)
from endoreg_db.utils.video.timeline import VideoTimelineMappingError

if TYPE_CHECKING:
    from endoreg_db.models.media.frame.frame import Frame
    from endoreg_db.models.media.video.video_file import VideoFile


def _check_error(before: float, after: float) -> None:
    try:
        native.check_annotation_correction(before, after)
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def _unambiguous_boundary(boundaries: list[float], target: float) -> int:
    try:
        return native.legacy_annotation_boundary((boundaries, target))
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def _complete_legacy_boundaries(
    rows: list[Frame],
    has_annotations: bool,
    duration: float | None,
    before: list[float],
    after: list[float],
) -> None:
    if has_annotations and (
        any(
            row.timestamp is None and row.presentation_timestamp is None for row in rows
        )
        or duration is None
        or duration <= 0
    ):
        raise VideoTimelineMappingError(
            "Time annotations require a complete legacy timeline and duration"
        )
    before.append(before[0] + duration if duration is not None else after[-1])
    if any(a >= b for a, b in zip(before, before[1:])):
        raise VideoTimelineMappingError(
            "Legacy annotation timeline is not strictly increasing"
        )


def remap_processed_annotations(
    video: VideoFile,
    rows: list[Frame],
    captured: CanonicalFrameTimeline,
    after: list[float],
    source: VideoSourceTimelineEvidence | None,
) -> tuple[list[SegmentTimelineRemapping], bool]:
    """Called under the backfill transaction; preview rolls all writes back.

    Operator confirmation establishes ordinal identity, not inferred ancestry.
    Frame-based labels retain their ordinals; seconds-based labels follow those
    same ordinals. Every changed frame and annotation time is bounded separately.
    """
    from endoreg_db.models.label.annotation.video_segmentation_annotation import (
        VideoSegmentationAnnotation,
    )
    from endoreg_db.models.label.label_video_segment.label_video_segment import (
        LabelVideoSegment,
    )

    if not connection.in_atomic_block:
        raise RuntimeError("Annotation recovery requires the backfill transaction")
    timeline = source.source.timeline if source is not None else None
    clock = (
        (timeline.time_base_num, timeline.time_base_den)
        if timeline is not None
        else (None, None)
    )
    try:
        before, changed = native.legacy_frame_coordinates(
            (
                (row.frame_number, row.presentation_timestamp, row.timestamp)
                for row in rows
            ),
            captured.presentation_timestamps,
            after,
            clock,
        )
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc

    annotations = list(
        VideoSegmentationAnnotation.objects.select_for_update().filter(video_file=video)
    )
    duration = (
        source.source.timeline.duration_seconds
        if source is not None
        else video.duration
    )
    _complete_legacy_boundaries(rows, bool(annotations), duration, before, after)
    mappings: list[SegmentTimelineRemapping] = []
    for annotation in annotations:
        start = _unambiguous_boundary(before, annotation.start_time)
        end = _unambiguous_boundary(before, annotation.stop_time)
        if end <= start:
            raise VideoTimelineMappingError(
                "Processed annotation mapping collapses a segment"
            )
        _check_error(annotation.start_time, after[start])
        _check_error(annotation.stop_time, after[end])
        mappings.append(
            SegmentTimelineRemapping(
                coordinate_kind="video_segmentation_annotation",
                before=SegmentTimelineReference(
                    segment_id=annotation.pk,
                    start_frame=start,
                    end_frame=end,
                    start_timestamp_seconds=annotation.start_time,
                    end_timestamp_seconds=annotation.stop_time,
                ),
                after=SegmentTimelineReference(
                    segment_id=annotation.pk,
                    start_frame=start,
                    end_frame=end,
                    start_timestamp_seconds=after[start],
                    end_timestamp_seconds=after[end],
                ),
            )
        )
        changed |= (
            annotation.start_time != after[start] or annotation.stop_time != after[end]
        )
        annotation.start_time, annotation.stop_time = after[start], after[end]
    for segment in LabelVideoSegment.objects.select_for_update().filter(
        video_file=video
    ):
        start, end = int(segment.start_frame_number), int(segment.end_frame_number)
        _check_error(before[start], after[start])
        _check_error(before[end], after[end])
        changed |= before[start] != after[start] or before[end] != after[end]
        mappings.append(
            SegmentTimelineRemapping(
                before=SegmentTimelineReference(
                    segment_id=segment.pk,
                    start_frame=start,
                    end_frame=end,
                    start_timestamp_seconds=before[start],
                    end_timestamp_seconds=before[end],
                ),
                after=SegmentTimelineReference(
                    segment_id=segment.pk,
                    start_frame=start,
                    end_frame=end,
                    start_timestamp_seconds=after[start],
                    end_timestamp_seconds=after[end],
                ),
            )
        )
    VideoSegmentationAnnotation.objects.bulk_update(
        annotations, ["start_time", "stop_time"]
    )
    return mappings, changed
