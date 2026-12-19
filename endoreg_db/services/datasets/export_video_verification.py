"""Verify, and eagerly repair, the videos paired with a pts_dataset_v1 export.

An export table is only usable with the exact processed artifact named in its
manifest. A video paired with it later (for example a re-encoded backup copy)
can keep the frame count while re-timing every frame. This service:

* accepts a candidate only when its SHA-256 equals ``artifact_sha256``;
* otherwise compares the candidate's frame timestamps with the persisted
  frame coordinates, so the report quantifies the synchronization error;
* repairs by moving a mismatching file from ``videos/`` to
  ``videos/unverified/`` (kept for investigation) and copying in the verified
  processed master, then rewrites the manifest's ``video_file_exported`` flags.

Candidates outside the export folder are never moved.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal

from endoreg_db.export.frames.export_frames_with_labels import (
    assert_video_media_export_ready,
    copy_verified_processed_video,
    write_export_manifest,
)
from endoreg_db.models.media.frame.frame import Frame
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.frame_annotation_export import (
    FrameAnnotationExportManifest,
    FrameAnnotationExportVideo,
)
from endoreg_db.schemas.video_storage import VideoArtifactProbe
from endoreg_db.services.video_storage.contracts import (
    VideoStorageNormalizationError,
)
from endoreg_db.services.video_storage.probes import probe_local_mp4
from endoreg_db.utils.file_operations import atomic_move_file
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.structured_logging import emit_structured_event

logger = logging.getLogger(__name__)

UNVERIFIED_DIR_NAME = "unverified"


@dataclass(frozen=True, slots=True)
class TimelineComparison:
    """Candidate frame times against the persisted frame coordinates."""

    expected_frame_count: int
    candidate_frame_count: int
    expected_time_base: Fraction
    candidate_time_base: Fraction | None
    differing_frames: int
    max_abs_difference_seconds: float


@dataclass(frozen=True, slots=True)
class ExportVideoCheck:
    video_id: int
    status: Literal[
        # The candidate's bytes are the manifest's artifact.
        "verified",
        # No candidate; the manifest says the video was not exported.
        "annotation_only",
        # The verified master was copied into videos/.
        "repaired",
        # A candidate or missing file could not be repaired.
        "mismatch",
    ]
    detail: str
    candidate: Path | None = None
    comparison: TimelineComparison | None = None
    quarantined_to: Path | None = None
    # Whether videos/ now holds the manifest's artifact; None: not inspected,
    # because an external candidate was checked instead.
    in_export: bool | None = None


def load_export_manifest(manifest_path: Path) -> FrameAnnotationExportManifest:
    return FrameAnnotationExportManifest.model_validate_json(manifest_path.read_bytes())


def compare_candidate_timeline(
    candidate: Path,
    *,
    persisted_timestamps: list[int | None],
    expected_time_base: Fraction,
) -> TimelineComparison:
    """Compare frame times in presentation order using exact rational values."""

    def accept_any_artifact(_artifact: VideoArtifactProbe) -> None:
        return None

    artifact, frames = probe_local_mp4(candidate, check_artifact=accept_any_artifact)
    timeline = artifact.timeline
    candidate_time_base = (
        Fraction(timeline.time_base_num, timeline.time_base_den)
        if timeline.time_base_num and timeline.time_base_den
        else None
    )
    differing = abs(len(frames) - len(persisted_timestamps))
    max_difference = Fraction(0)
    for frame, persisted in zip(frames, persisted_timestamps):
        if persisted is None or candidate_time_base is None:
            differing += 1
            continue
        difference = abs(
            frame.presentation_timestamp * candidate_time_base
            - persisted * expected_time_base
        )
        if difference:
            differing += 1
            max_difference = max(max_difference, difference)
    return TimelineComparison(
        expected_frame_count=len(persisted_timestamps),
        candidate_frame_count=len(frames),
        expected_time_base=expected_time_base,
        candidate_time_base=candidate_time_base,
        differing_frames=differing,
        max_abs_difference_seconds=float(max_difference),
    )


def _persisted_timestamps(video_id: int) -> list[int | None]:
    return list(
        Frame.objects.filter(video_id=video_id)
        .order_by("frame_number")
        .values_list("presentation_timestamp", flat=True)
    )


def _current_generation(entry: FrameAnnotationExportVideo) -> VideoFile | None:
    """The video, if its current processed master is the manifest's artifact."""
    return VideoFile.objects.filter(
        pk=entry.video_id, processed_video_hash=entry.artifact_sha256
    ).first()


def _quarantine(candidate: Path, videos_dir: Path) -> Path:
    target_dir = videos_dir / UNVERIFIED_DIR_NAME
    target = target_dir / candidate.name
    suffix = 1
    while target.exists():
        target = target_dir / f"{candidate.stem}.{suffix}{candidate.suffix}"
        suffix += 1
    return atomic_move_file(source=candidate, destination=target)


def _compare(
    candidate: Path, entry: FrameAnnotationExportVideo, video: VideoFile | None
) -> tuple[TimelineComparison | None, str]:
    if video is None:
        return None, "no persisted frames for the manifest's processed generation"
    try:
        comparison = compare_candidate_timeline(
            candidate,
            persisted_timestamps=_persisted_timestamps(entry.video_id),
            expected_time_base=Fraction(
                entry.stream_time_base_num, entry.stream_time_base_den
            ),
        )
    except VideoStorageNormalizationError as exc:
        return None, f"candidate timeline could not be probed: {exc}"
    return comparison, (
        f"{comparison.differing_frames} of {comparison.expected_frame_count} "
        "frames differ from the persisted coordinates "
        f"(max {comparison.max_abs_difference_seconds * 1000:.3f} ms)"
    )


def verify_export_video(
    entry: FrameAnnotationExportVideo,
    *,
    videos_dir: Path,
    candidate: Path | None,
    repair: bool,
) -> ExportVideoCheck:
    canonical = videos_dir / entry.video_file_name
    if candidate is None and canonical.is_file():
        candidate = canonical
    inspects_export = candidate is None or candidate.resolve() == canonical.resolve()
    unrepaired = False if inspects_export else None
    video = _current_generation(entry)

    comparison: TimelineComparison | None = None
    if candidate is None:
        if not repair:
            if entry.video_file_exported:
                return ExportVideoCheck(
                    entry.video_id,
                    "mismatch",
                    f"{canonical.name} is missing",
                    in_export=False,
                )
            return ExportVideoCheck(
                entry.video_id,
                "annotation_only",
                f"requires the external artifact sha256={entry.artifact_sha256}",
            )
        detail = f"{canonical.name} is missing"
    elif get_file_hash(candidate) == entry.artifact_sha256:
        return ExportVideoCheck(
            entry.video_id,
            "verified",
            "sha256 matches",
            candidate=candidate,
            in_export=True if inspects_export else None,
        )
    else:
        comparison, detail = _compare(candidate, entry, video)
        detail = f"sha256 differs from the manifest; {detail}"
        emit_structured_event(
            logger,
            "export_video_candidate_mismatch",
            level=logging.WARNING,
            video_id=entry.video_id,
            expected_sha256=entry.artifact_sha256,
            differing_frames=(
                comparison.differing_frames if comparison is not None else None
            ),
        )

    if not repair:
        return ExportVideoCheck(
            entry.video_id, "mismatch", detail, candidate, comparison
        )
    if video is None:
        return ExportVideoCheck(
            entry.video_id,
            "mismatch",
            f"{detail}; not repaired: the current processed master is a "
            "different generation than the manifest's artifact",
            candidate,
            comparison,
            in_export=unrepaired,
        )
    try:
        assert_video_media_export_ready(video)
    except (ValueError, FileNotFoundError) as exc:
        return ExportVideoCheck(
            entry.video_id,
            "mismatch",
            f"{detail}; not repaired: {exc}",
            candidate,
            comparison,
            in_export=unrepaired,
        )

    quarantined: Path | None = None
    with ExitStack() as rollback:
        if candidate is not None and inspects_export:
            quarantined = _quarantine(candidate, videos_dir)
            rollback.callback(
                atomic_move_file, source=quarantined, destination=candidate
            )
        copied = copy_verified_processed_video(video, destination=canonical)
        # A completed hash mismatch keeps the candidate quarantined and
        # clears the manifest flag. Only an interrupted copy needs rollback.
        rollback.pop_all()
    if copied:
        return ExportVideoCheck(
            entry.video_id,
            "repaired",
            f"{detail}; copied the verified processed master",
            candidate,
            comparison,
            quarantined,
            in_export=True,
        )
    return ExportVideoCheck(
        entry.video_id,
        "mismatch",
        f"{detail}; the stored master does not match its recorded hash, "
        "run reconcile_media_integrity",
        candidate,
        comparison,
        quarantined,
        in_export=unrepaired,
    )


def verify_export_videos(
    manifest_path: Path,
    *,
    candidates: Mapping[int, Path] | None = None,
    videos_dir: Path | None = None,
    repair: bool = True,
) -> list[ExportVideoCheck]:
    """Check every manifest video; with ``repair`` fix and record the result."""
    manifest = load_export_manifest(manifest_path)
    videos_dir = videos_dir or manifest_path.parent / "videos"
    candidates = candidates or {}
    unknown = set(candidates) - {entry.video_id for entry in manifest.videos}
    if unknown:
        raise ValueError(f"Videos {sorted(unknown)} are not in the manifest")

    checks = [
        verify_export_video(
            entry,
            videos_dir=videos_dir,
            candidate=candidates.get(entry.video_id),
            repair=repair,
        )
        for entry in manifest.videos
    ]
    if repair:
        updated = manifest.with_video_file_exported(
            {
                check.video_id: check.in_export
                for check in checks
                if check.in_export is not None
            }
        )
        if updated != manifest:
            write_export_manifest(updated, directory=manifest_path.parent)
    return checks
