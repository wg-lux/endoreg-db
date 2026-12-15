"""Canonical raw/processed timestamp provenance; streaming builds are excluded."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Protocol

from lx_dtypes.models.contracts.video_file import VideoFileMetaJsonObject

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.persisted_json import VideoFileMetaPayload
from endoreg_db.schemas.video_storage import (
    CanonicalFrameTimeline,
    CanonicalTimelineHistoryEntry,
    CanonicalTimestampTransformation,
    VideoArtifactProbe,
    VideoStorageNormalizationEvidence,
    SegmentTimelineReference,
)
from endoreg_db.services.video_storage.contracts import (
    VideoStorageNormalizationError,
    VideoStorageProfile,
)
from endoreg_db.services.video_storage.probes import probe_video_frame_timestamps
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.services.video_files.types import VideoArtifactKind


class ValidateOutput(Protocol):
    def __call__(
        self,
        *,
        source: VideoArtifactProbe,
        output: VideoArtifactProbe,
        profile: VideoStorageProfile,
        segments: list[SegmentTimelineReference] | None,
        canonical_timestamps: CanonicalTimestampTransformation | None = None,
        artifact_kind: VideoArtifactKind = VideoArtifactKind.RAW,
    ) -> VideoStorageNormalizationEvidence: ...


def validate_canonical_output(
    *,
    source: VideoArtifactProbe,
    output: VideoArtifactProbe,
    before: CanonicalFrameTimeline,
    output_path: Path,
    profile: VideoStorageProfile,
    segments: list[SegmentTimelineReference] | None,
    validate_output: ValidateOutput,
    artifact_kind: VideoArtifactKind = VideoArtifactKind.RAW,
) -> VideoStorageNormalizationEvidence:
    """Decode temporal evidence before judging container frame-rate estimates."""
    from endoreg_db.services.video_storage.validation import assert_storage_compliance

    # Avoid a complete decode when the candidate needs another bounded encode.
    assert_storage_compliance(output, profile=profile)
    timestamps = CanonicalTimestampTransformation(
        before=before,
        after=capture_canonical_timeline(output_path, output),
    )
    return validate_output(
        source=source,
        output=output,
        profile=profile,
        segments=segments,
        canonical_timestamps=timestamps,
        artifact_kind=artifact_kind,
    )


def capture_canonical_timeline(
    path: Path,
    probe: VideoArtifactProbe,
    *,
    require_original_pts: bool = False,
    imported_content_hash: str | None = None,
) -> CanonicalFrameTimeline:
    """Decode coordinates, optionally reusing identity verified during import.

    Timestamp-only legacy recovery supplies the imported identity; normal
    generation publication continues hashing the actual bytes by default.
    """
    timeline = probe.timeline
    if timeline.time_base_num is None or timeline.time_base_den is None:
        raise VideoStorageNormalizationError(
            "Canonical frame timestamps require a stream time base"
        )
    identity = path.stat()
    frames = (
        probe_video_frame_timestamps(path, require_original_pts=True)
        if require_original_pts
        else probe_video_frame_timestamps(path)
    )
    result = CanonicalFrameTimeline(
        content_hash=(
            imported_content_hash
            if imported_content_hash is not None
            else get_file_hash(path)
        ),
        time_base_num=timeline.time_base_num,
        time_base_den=timeline.time_base_den,
        presentation_timestamps=[frame.presentation_timestamp for frame in frames],
    )
    current = path.stat()
    if (
        identity.st_dev,
        identity.st_ino,
        identity.st_size,
        identity.st_mtime_ns,
        identity.st_ctime_ns,
    ) != (
        current.st_dev,
        current.st_ino,
        current.st_size,
        current.st_mtime_ns,
        current.st_ctime_ns,
    ):
        raise VideoStorageNormalizationError(
            "Canonical source changed during timestamp capture"
        )
    return result


def assert_canonical_timeline_equivalence(
    before: CanonicalFrameTimeline, after: CanonicalFrameTimeline
) -> None:
    """Require the same frame identities and timestamps, allowing muxer rounding only."""
    try:
        native.validate_canonical_tick_equivalence(
            (
                before.presentation_timestamps,
                (before.time_base_num, before.time_base_den),
            ),
            (after.presentation_timestamps, (after.time_base_num, after.time_base_den)),
        )
    except ValueError as exc:
        raise VideoStorageNormalizationError(str(exc)) from exc


def with_canonical_timestamps(
    evidence: VideoStorageNormalizationEvidence,
    before: CanonicalFrameTimeline,
    output_path: Path,
    *,
    preserve_timestamps: bool = True,
) -> VideoStorageNormalizationEvidence:
    transformation = CanonicalTimestampTransformation(
        before=before,
        after=capture_canonical_timeline(output_path, evidence.output),
    )
    if preserve_timestamps:
        assert_canonical_timeline_equivalence(
            transformation.before, transformation.after
        )
    return evidence.model_copy(update={"canonical_timestamps": transformation})


def append_canonical_timeline_history(
    meta: VideoFileMetaJsonObject | None,
    evidence: VideoStorageNormalizationEvidence,
    *,
    artifact_kind: Literal["raw", "processed"],
    output_content_hash: str,
) -> VideoFileMetaJsonObject:
    """Return publication metadata retaining every earlier canonical transformation."""
    timestamps = evidence.canonical_timestamps
    if timestamps is None:
        raise VideoStorageNormalizationError(
            "Canonical publication requires before/after frame timestamps"
        )
    if timestamps.after.content_hash != output_content_hash:
        raise VideoStorageNormalizationError(
            "Canonical timestamp evidence does not match the published content"
        )
    result: VideoFileMetaJsonObject = dict(meta or {})
    previous = result.get("canonical_timeline_history", [])
    if not isinstance(previous, list):
        raise VideoStorageNormalizationError(
            "Canonical timestamp history must be a list"
        )
    history = [
        CanonicalTimelineHistoryEntry.model_validate(entry) for entry in previous
    ]
    entry = CanonicalTimelineHistoryEntry(
        artifact_kind=artifact_kind,
        before=timestamps.before,
        after=timestamps.after,
        segment_mappings=evidence.segment_mappings,
    )
    if not history or history[-1] != entry:
        history.append(entry)
    result["canonical_timeline_history"] = [
        item.model_dump(mode="json") for item in history
    ]
    return result


def canonical_evidence(
    payload: VideoFileMetaPayload,
    purpose: Literal["capture", "persist", "original", "read"],
    kind: str,
    digest: str,
    recording: str | None,
) -> list[CanonicalFrameTimeline]:
    """Project validated metadata without serializing or copying frame sequences."""
    entries: list[tuple[str, str, CanonicalFrameTimeline, bool]] = [
        (role, entry.artifact_kind, timeline, True)
        for entry in payload.canonical_timeline_history or ()
        for role, timeline in (("before", entry.before), ("after", entry.after))
    ]
    proof = payload.video_frame_provenance
    if proof:
        chain = proof.transformations
        for index, step in enumerate(chain):
            entries.append(
                ("first_source" if index == 0 else "source", "raw", step.source, True)
            )
            entries.append(
                (
                    "last_output" if index == len(chain) - 1 else "output",
                    "processed",
                    step.output,
                    chain[0].source.content_hash == recording,
                )
            )
    recovery = payload.video_provenance_recovery
    if recovery:
        if recovery.original_timeline is not None:
            entries.append(("original", "raw", recovery.original_timeline, True))
        entries.append(
            (
                "recovered",
                "processed",
                recovery.processed_timeline,
                recovery.recording_hash == recording,
            )
        )
    indices = native.canonical_evidence_indices(
        purpose,
        kind,
        digest,
        [
            (role, artifact, timeline.content_hash, valid)
            for role, artifact, timeline, valid in entries
        ],
    )
    return [entries[i][2] for i in indices]


def record_capture(
    payload: VideoFileMetaPayload,
    history: list[CanonicalTimelineHistoryEntry],
    captured: CanonicalFrameTimeline,
    kind: VideoArtifactKind,
    *,
    backfill: bool,
) -> None:
    candidates = canonical_evidence(
        payload,
        "capture" if backfill else "persist",
        kind.value,
        captured.content_hash,
        None,
    )
    if any(item != captured for item in candidates):
        if backfill:
            from endoreg_db.utils.video.timeline import VideoTimelineMappingError

            raise VideoTimelineMappingError(
                "Decoded timestamps conflict with canonical history."
            )
        raise VideoStorageNormalizationError(
            "Decoded timestamps conflict with canonical history"
        )
    if not any(
        item.artifact_kind == kind.value and item.after == captured for item in history
    ):
        history.append(
            CanonicalTimelineHistoryEntry(
                artifact_kind=kind.value, before=captured, after=captured
            )
        )
