"""Recover absent presentation timestamps from the unchanged canonical media."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.persisted_json import VideoFileMetaPayload
from endoreg_db.schemas.video_storage import (
    CanonicalFrameTimeline,
    CanonicalTimelineHistoryEntry,
    VideoArtifactProbe,
    VideoSourceTimelineEvidence,
)
from endoreg_db.services.media.operation_gate import create_video_stream_lease
from endoreg_db.utils.video.timeline import VideoTimelineMappingError
from endoreg_db.services.video_files.types import VideoArtifactKind
from endoreg_db.services.video_storage.canonical_timelines import (
    capture_canonical_timeline,
    record_capture,
)
from endoreg_db.services.video_storage.probes import probe_video_artifact
from endoreg_db.services.video_storage.processed_timelines import frame_boundaries
from endoreg_db.utils.storage import ensure_local_file
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.structured_logging import emit_structured_event

if TYPE_CHECKING:
    from endoreg_db.models.media.operation_lease import MediaOperationLease
    from endoreg_db.models.media.video.video_file import VideoFile
    from endoreg_db.models.media.frame.frame import Frame

logger = logging.getLogger(__name__)


def has_reconciled_video_timeline(
    video: VideoFile, payload: VideoFileMetaPayload
) -> bool:
    """Require source evidence, canonical history and both coordinates for every ordinal."""
    kind = (
        VideoArtifactKind.PROCESSED if video.processed_file else VideoArtifactKind.RAW
    )
    digest = (
        video.processed_video_hash if video.processed_file else video.raw_video_hash
    )
    if payload.source_timeline is None or not any(
        entry.artifact_kind == kind.value and entry.after.content_hash == digest
        for entry in payload.canonical_timeline_history or []
    ):
        return False
    count = video.frame_count
    return bool(
        count
        and video.frames.count() == count
        and not video.frames.filter(
            Q(timestamp__isnull=True)
            | Q(presentation_timestamp__isnull=True)
            | Q(frame_number__lt=0)
            | Q(frame_number__gte=count)
        ).exists()
    )


def prepare_video_timestamps_for_export(
    video: VideoFile, *, operator: str | None
) -> None:
    """Repair legacy processed coordinates before entering export transactions.

    Corrections commit independently of subsequent eligibility rejection. Export
    callers must authorize the actor and resource before invoking this service.
    """
    if not video.processed_file or not video.frames.exists():
        return
    payload = VideoFileMetaPayload.model_validate(video.meta or {})
    if has_reconciled_video_timeline(video, payload):
        return
    if not operator:
        raise VideoTimelineMappingError(
            "Export timestamp recovery requires an identified operator"
        )
    backfill_missing_video_timestamps(
        video,
        processed_ordinals_operator=operator if video.frame_count else None,
        remap_annotations=bool(video.frame_count),
    )
    video.refresh_from_db()


def _capture_generation(
    video: VideoFile,
    kind: VideoArtifactKind,
    payload: VideoFileMetaPayload,
    history: list[CanonicalTimelineHistoryEntry],
    *,
    verify_content: bool = False,
) -> tuple[VideoArtifactProbe, CanonicalFrameTimeline]:
    field = video.raw_file if kind == VideoArtifactKind.RAW else video.processed_file
    digest = (
        video.processed_video_hash
        if kind == VideoArtifactKind.PROCESSED
        else video.raw_video_hash
    )
    if not field or not digest:
        raise VideoTimelineMappingError(
            "Timestamp backfill requires canonical media and its content hash."
        )
    try:
        with ensure_local_file(field) as path:
            if verify_content and get_file_hash(path) != digest:
                raise VideoTimelineMappingError(
                    "Processed ordinal recovery requires verified processed media"
                )
            probe = probe_video_artifact(path)
            captured = capture_canonical_timeline(
                path, probe, require_original_pts=True, imported_content_hash=digest
            )
    except FileNotFoundError as exc:
        raise VideoTimelineMappingError(
            "Canonical media is missing; restore the published generation before "
            "recovering timestamps."
        ) from exc
    record_capture(payload, history, captured, kind, backfill=True)
    return probe, captured


def _persist_recovered_frames(
    current: VideoFile,
    rows: list[Frame],
    captured: CanonicalFrameTimeline,
    boundaries: list[float],
    retained: int,
    remap_annotations: bool,
) -> None:
    from endoreg_db.models.media.frame.frame import Frame

    if retained < len(rows):
        Frame.objects.filter(pk__in=[row.pk for row in rows[retained:]]).delete()
        del rows[retained:]
    additions: list[Frame] = []
    cursor = 0
    for index, tick in enumerate(captured.presentation_timestamps):
        if cursor < retained and rows[cursor].frame_number == index:
            row = rows[cursor]
            cursor += 1
        else:
            row = Frame(video=current, frame_number=index)
            additions.append(row)
        if row.timestamp is None or remap_annotations:
            row.timestamp = boundaries[index]
        if row.presentation_timestamp is None or remap_annotations:
            row.presentation_timestamp = tick
    Frame.objects.bulk_create(additions, batch_size=2000)
    Frame.objects.bulk_update(
        rows, ["timestamp", "presentation_timestamp"], batch_size=2000
    )


def _lock_recovery_coordinates(
    current: VideoFile,
    rows: list[Frame],
    boundaries: list[float],
    remap_annotations: bool,
    processed_ordinals_operator: str | None,
) -> None:
    count = len(boundaries) - 1
    if processed_ordinals_operator is not None:
        from endoreg_db.models.label.annotation.video_segmentation_annotation import (
            VideoSegmentationAnnotation,
        )

        if current.frame_count != count or any(
            not 0 <= row.frame_number < count for row in rows
        ):
            raise VideoTimelineMappingError(
                "Processed ordinal recovery requires matching frame count and bounded ordinals"
            )
        segments = current.label_video_segments.select_for_update()
        annotations = VideoSegmentationAnnotation.objects.select_for_update().filter(
            video_file=current
        )
        try:
            native.validate_recovery_bounds(
                count,
                boundaries[0],
                boundaries[-1],
                [(row.start_frame_number, row.end_frame_number) for row in segments],
                []
                if remap_annotations
                else [(row.start_time, row.stop_time) for row in annotations],
            )
        except native.NativeTimelineError as exc:
            raise VideoTimelineMappingError(str(exc)) from exc


def _backfill_source(
    current: VideoFile, payload: VideoFileMetaPayload
) -> tuple[VideoArtifactKind, VideoSourceTimelineEvidence | None]:
    if payload.integrity_status == "lost":
        raise VideoTimelineMappingError("Cannot backfill timestamps for lost media.")
    processed = bool(current.processed_file)
    kind = VideoArtifactKind.PROCESSED if processed else VideoArtifactKind.RAW
    source = payload.source_timeline
    if (
        source is not None
        and source.artifact_kind == "processed"
        and (source.content_hash not in (None, current.processed_video_hash))
    ):
        raise VideoTimelineMappingError(
            "Stored timeline belongs to another canonical generation."
        )
    return kind, source


def _retained_frame_count(
    current: VideoFile,
    rows: list[Frame],
    captured: CanonicalFrameTimeline,
    boundaries: list[float],
    payload: VideoFileMetaPayload,
    kind: VideoArtifactKind,
    remap_annotations: bool,
    processed_ordinals_operator: str | None,
) -> int:
    receipt = any(
        entry.artifact_kind == kind.value and entry.after == captured
        for entry in payload.canonical_timeline_history or ()
    )
    try:
        retained, check_annotations = native.timestamp_recovery_plan(
            (
                (row.frame_number, row.presentation_timestamp, row.timestamp)
                for row in rows
            ),
            captured.presentation_timestamps,
            boundaries,
            remap_annotations,
            processed_ordinals_operator is not None,
            receipt,
        )
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc
    if check_annotations and (
        current.label_video_segments.exists()
        or current.frames.filter(
            Q(is_extracted=True)
            | Q(image_classification_annotations__isnull=False)
            | Q(box_annotations__isnull=False)
        ).exists()
    ):
        raise VideoTimelineMappingError(
            "Existing annotations or extracted frames require timestamp remapping before recovery."
        )
    return retained


def _recover_annotation_coordinates(
    current: VideoFile,
    rows: list[Frame],
    captured: CanonicalFrameTimeline,
    boundaries: list[float],
    source: VideoSourceTimelineEvidence | None,
    history: list[CanonicalTimelineHistoryEntry],
    kind: VideoArtifactKind,
    processed_ordinals_operator: str | None,
    dry_run: bool,
    remap_annotations: bool,
) -> bool:
    coordinates_changed = False
    if remap_annotations:
        from endoreg_db.models.media.video.video_processing import (
            VideoProcessingHistory,
        )
        from endoreg_db.services.video_files.annotation_timeline_recovery import (
            remap_processed_annotations,
        )

        if VideoProcessingHistory.objects.filter(
            video=current, status__in=["pending", "running"]
        ).exists():
            raise VideoTimelineMappingError(
                "Wait for active processing before annotation remapping"
            )
        mappings, coordinates_changed = remap_processed_annotations(
            current, rows, captured, boundaries, source
        )
        emit_structured_event(
            logger,
            "processed_annotation_recovery_plan",
            video_id=current.pk,
            operator=processed_ordinals_operator,
            dry_run=dry_run,
            annotation_coordinates_changed=coordinates_changed,
            segment_mappings=[item.model_dump(mode="json") for item in mappings],
        )
        if coordinates_changed:
            from endoreg_db.models.state.label_video_segment import (
                LabelVideoSegmentState,
            )
            from endoreg_db.services.annotations.segment_validation_workflow import (
                mark_segment_annotations_stale,
            )

            LabelVideoSegmentState.objects.filter(origin__video_file=current).update(
                is_validated=False
            )
            mark_segment_annotations_stale(current)
            for index, entry in enumerate(history):
                if entry.artifact_kind == kind.value and entry.after == captured:
                    history[index] = entry.model_copy(
                        update={
                            "segment_mappings": [*entry.segment_mappings, *mappings]
                        }
                    )
                    break
    return coordinates_changed


def _acquire_backfill_lease(
    current: VideoFile, kind: VideoArtifactKind, processed_ordinals_operator: str | None
) -> MediaOperationLease:
    # Admission rejects active writers. The row lock fences publication and
    # serializes concurrent fallback requests throughout capture and commit.
    lease = create_video_stream_lease(current, file_type=kind, renew_matching=False)
    if lease is None:
        raise VideoTimelineMappingError("Timestamp backfill requires a stream lease.")
    if processed_ordinals_operator is not None and kind != VideoArtifactKind.PROCESSED:
        raise VideoTimelineMappingError(
            "Processed ordinal recovery requires verified processed media"
        )
    return lease


def backfill_missing_video_timestamps(
    video: VideoFile,
    *,
    payload: VideoFileMetaPayload | None = None,
    processed_ordinals_operator: str | None = None,
    dry_run: bool = False,
    remap_annotations: bool = False,
) -> None:
    """Fill absent coordinates, serialized with generation publication.

    Ordinary recovery requires existing coordinates to agree. Explicit confirmed
    processed-ordinal remapping permits bounded legacy corrections and clears review.
    """
    from endoreg_db.models.media.video.video_file import VideoFile

    native.validate_recovery_operator(
        remap_annotations, dry_run, processed_ordinals_operator
    )
    if not video.pk:
        return
    if payload is None:
        payload = VideoFileMetaPayload.model_validate(video.meta or {})
    if processed_ordinals_operator is None and has_reconciled_video_timeline(
        video, payload
    ):
        return
    with transaction.atomic():
        current = VideoFile.objects.select_for_update().get(pk=video.pk)
        if (current.processed_video_hash, current.raw_video_hash) != (
            video.processed_video_hash,
            video.raw_video_hash,
        ):
            raise VideoTimelineMappingError(
                "Canonical generation changed before timestamp backfill."
            )
        rows = list(current.frames.select_for_update().order_by("frame_number"))
        payload = VideoFileMetaPayload.model_validate(current.meta or {})
        if processed_ordinals_operator is None and has_reconciled_video_timeline(
            current, payload
        ):
            video.meta = current.meta
            video.frame_count = current.frame_count
            return
        kind, source = _backfill_source(current, payload)
        lease = _acquire_backfill_lease(current, kind, processed_ordinals_operator)
        history = list(payload.canonical_timeline_history or [])
        # Recover the active generation directly. Retained raw media is not a
        # prerequisite for processed coordinates and is not probed here.
        probe, captured = _capture_generation(
            current,
            kind,
            payload,
            history,
            verify_content=processed_ordinals_operator is not None,
        )
        boundaries = frame_boundaries(captured, probe)
        count = len(boundaries) - 1
        _lock_recovery_coordinates(
            current, rows, boundaries, remap_annotations, processed_ordinals_operator
        )
        coordinates_changed = _recover_annotation_coordinates(
            current,
            rows,
            captured,
            boundaries,
            source,
            history,
            kind,
            processed_ordinals_operator,
            dry_run,
            remap_annotations,
        )
        retained = _retained_frame_count(
            current,
            rows,
            captured,
            boundaries,
            payload,
            kind,
            remap_annotations,
            processed_ordinals_operator,
        )
        if dry_run:
            emit_structured_event(
                logger,
                "processed_ordinal_recovery_preview",
                video_id=current.pk,
                operator=processed_ordinals_operator,
                frame_count=count,
                retained_frames=len(rows),
                added_frames=count - len(rows),
            )
            transaction.set_rollback(True)
            return
        _persist_recovered_frames(
            current, rows, captured, boundaries, retained, remap_annotations
        )
        probe = probe.model_copy(
            update={
                "timeline": probe.timeline.model_copy(update={"frame_count": count})
            }
        )
        current.meta = {
            **(current.meta or {}),
            "canonical_timeline_history": [
                entry.model_dump(mode="json") for entry in history
            ],
            "source_timeline": VideoSourceTimelineEvidence(
                persisted_at=datetime.now(UTC),
                source=probe,
                artifact_kind=kind.value,
                content_hash=captured.content_hash,
                timestamp_mapping="ffprobe_pts",
                first_timestamp_seconds=boundaries[0],
                end_timestamp_seconds=boundaries[-1],
            ).model_dump(mode="json"),
        }
        current.frame_count = count
        current.save(update_fields=["meta", "frame_count", "date_modified"])
        # This synchronous operation owns only its fresh lease. Existing playback
        # grace is untouched; failure rolls creation back with the transaction.
        lease.delete()
        video.meta = current.meta
        video.frame_count = count
        if processed_ordinals_operator is not None:
            emit_structured_event(
                logger,
                "processed_ordinal_recovery_completed",
                video_id=current.pk,
                operator=processed_ordinals_operator,
                processed_content_hash=captured.content_hash,
                frame_count=count,
                retained_frames=retained,
                added_frames=count - retained,
                annotation_coordinates_changed=coordinates_changed,
                annotation_error_limit_seconds=2.0 if remap_annotations else None,
            )
        emit_structured_event(
            logger,
            "video_timestamps_backfilled",
            video_id=current.pk,
            artifact_kind=kind,
            frame_count=count,
        )
