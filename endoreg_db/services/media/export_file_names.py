"""Identifier-free file names for exported anonymized videos.

Exports keep the name a video was imported as, unless that name contains the
patient's first or last name. Such names are replaced by the recording start
captured before anonymization; without a recording time the anonymous raw
video hash is used. The decision is persisted when names are verified during
anonymization validation and reused by every export.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from django.db import transaction
from lx_dtypes.models.contracts.video_file import VideoFileMetaJsonObject
from pydantic import ValidationError

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.persisted_json import VideoFileMetaPayload
from endoreg_db.schemas.video_storage import (
    VideoExportFileName,
    VideoRecordingTimeEvidence,
)
from endoreg_db.utils.hashs import get_bytes_hash
from endoreg_db.utils.structured_logging import emit_structured_event

if TYPE_CHECKING:
    from endoreg_db.models.media.video.video_file import VideoFile

logger = logging.getLogger(__name__)

EXPORT_VIDEO_SUFFIX = ".mp4"
RECORDING_TIME_FILE_NAME_FORMAT = "%Y-%m-%d_%H-%M-%S"


@dataclass(frozen=True, slots=True)
class VideoDisplayExportFileName:
    filename: str
    renamed_for_privacy: bool
    recording_started_at: datetime | None
    filename_approved_for_automatic_cleanup: bool
    approved_local_original_basename: str | None


def file_name_contains_patient_name(
    file_name: str, *, first_name: str | None, last_name: str | None
) -> bool:
    """Return whether any name part occurs in the file name, ignoring case,
    accents, umlaut transliteration and separators."""
    return native.export_file_stem_contains_patient_name(
        PurePosixPath(file_name).stem, first_name, last_name
    )


def _safe_original_file_name(original_file_name: str) -> str:
    # Only the final component is meaningful; directories never leave the system.
    base_name = PurePosixPath(original_file_name.replace("\\", "/")).name
    stem = native.sanitize_export_video_file_stem(base_name)
    return f"{stem}{EXPORT_VIDEO_SUFFIX}"


def _recording_time_file_name(recording_time: VideoRecordingTimeEvidence) -> str:
    started_at = recording_time.recording.recording_started_at
    if started_at is None:
        raise ValueError("Recording time evidence has no start")
    stem = datetime.fromisoformat(started_at).strftime(RECORDING_TIME_FILE_NAME_FORMAT)
    return f"{stem}{EXPORT_VIDEO_SUFFIX}"


def decide_export_file_name(
    *,
    recording_hash: str,
    original_file_name: str | None,
    first_name: str | None,
    last_name: str | None,
    recording_time: VideoRecordingTimeEvidence | None,
) -> VideoExportFileName:
    """Choose the export name; patient names never reach the result."""
    usable_recording_time = (
        recording_time
        if recording_time is not None
        and recording_time.recording_hash == recording_hash
        and recording_time.recording.recording_started_at is not None
        else None
    )
    # Legacy videos may have already purged their patient names. Without both
    # names an original filename cannot be checked and must stay local.
    if (
        first_name
        and first_name.strip()
        and last_name
        and last_name.strip()
        and original_file_name
        and not file_name_contains_patient_name(
            original_file_name, first_name=first_name, last_name=last_name
        )
    ):
        try:
            return VideoExportFileName(
                file_name=_safe_original_file_name(original_file_name),
                source="original_file_name",
                recording_hash=recording_hash,
            )
        except ValueError:
            pass  # An unusable stem is replaced exactly like an identifying one.
    if usable_recording_time is not None:
        return VideoExportFileName(
            file_name=_recording_time_file_name(usable_recording_time),
            source="recording_started_at",
            recording_hash=recording_hash,
        )
    return VideoExportFileName(
        file_name=f"{recording_hash}{EXPORT_VIDEO_SUFFIX}",
        source="raw_video_hash",
        recording_hash=recording_hash,
    )


def _decide_for_video(
    video: "VideoFile", payload: VideoFileMetaPayload
) -> VideoExportFileName:
    if not video.raw_video_hash:
        raise ValueError(f"Video {video.pk} has no recording identity for export")
    sensitive_meta = video.sensitive_meta
    return decide_export_file_name(
        recording_hash=video.raw_video_hash,
        original_file_name=video.original_file_name,
        first_name=sensitive_meta.patient_first_name if sensitive_meta else None,
        last_name=sensitive_meta.patient_last_name if sensitive_meta else None,
        recording_time=payload.recording_time,
    )


def persist_validated_export_file_name(
    video: "VideoFile",
) -> VideoExportFileName | None:
    """Persist the export name once patient names have been verified.

    A video without a recording identity cannot bind a decision; validation
    proceeds and any later export of it fails loudly.
    """
    from endoreg_db.models.media.video.video_file import VideoFile

    with transaction.atomic():
        current = (
            VideoFile.objects.select_for_update(of=("self",))
            .select_related("sensitive_meta")
            .get(pk=video.pk)
        )
        if not current.raw_video_hash:
            emit_structured_event(
                logger,
                "video_export_file_name_skipped_without_recording_identity",
                level=logging.WARNING,
                video_id=video.pk,
            )
            return None
        payload = VideoFileMetaPayload.model_validate(current.meta or {})
        decision = _decide_for_video(current, payload)
        original = current.original_file_name
        if decision.source == "original_file_name" and original:
            decision = VideoExportFileName(
                file_name=decision.file_name,
                source=decision.source,
                recording_hash=decision.recording_hash,
                original_file_name_sha256=get_bytes_hash(
                    original.encode("utf-8", errors="surrogatepass")
                ),
            )
        meta: VideoFileMetaJsonObject = dict(current.meta or {})
        meta["export_file_name"] = decision.model_dump(mode="json", exclude_none=True)
        current.meta = meta
        current.save(update_fields=["meta", "date_modified"])
        video.meta = meta
    emit_structured_event(
        logger,
        "video_export_file_name_decided",
        video_id=video.pk,
        source=decision.source,
    )
    return decision


def _resolve_export_file_name(
    video: "VideoFile", payload: VideoFileMetaPayload
) -> VideoExportFileName:
    persisted = payload.export_file_name
    if persisted is not None and persisted.recording_hash == video.raw_video_hash:
        return persisted
    return _decide_for_video(video, payload)


def resolve_export_file_name(video: "VideoFile") -> VideoExportFileName:
    """Return this recording's persisted decision or derive a legacy decision."""
    payload = VideoFileMetaPayload.model_validate(video.meta or {})
    return _resolve_export_file_name(video, payload)


def _approved_original_basename(
    video: "VideoFile", decision: VideoExportFileName | None
) -> str | None:
    original = video.original_file_name
    if (
        not original
        or decision is None
        or decision.source != "original_file_name"
        or decision.recording_hash != video.raw_video_hash
        or decision.original_file_name_sha256 is None
    ):
        return None
    basename = original.replace("\\", "/").rsplit("/", 1)[-1]
    if (
        not basename
        or basename in {".", ".."}
        or basename != basename.strip()
        or not basename.isprintable()
        or PureWindowsPath(basename).drive
        or decision.original_file_name_sha256
        != get_bytes_hash(original.encode("utf-8", errors="surrogatepass"))
    ):
        return None
    return basename


def persisted_original_export_file_name_is_approved(video: "VideoFile") -> bool:
    """Check that the exact current original name was approved for this recording."""
    try:
        payload = VideoFileMetaPayload.model_validate(video.meta or {})
    except ValidationError:
        return False
    return _approved_original_basename(video, payload.export_file_name) is not None


def resolve_display_export_file_name(video: "VideoFile") -> VideoDisplayExportFileName:
    """Project the attachment label without disclosing the raw recording hash."""
    fallback = f"video_{video.pk}_anonymisiert.mp4"
    fallback_label = VideoDisplayExportFileName(
        filename=fallback,
        renamed_for_privacy=bool(video.original_file_name),
        recording_started_at=None,
        filename_approved_for_automatic_cleanup=False,
        approved_local_original_basename=None,
    )
    if not video.raw_video_hash:
        return fallback_label
    try:
        payload = VideoFileMetaPayload.model_validate(video.meta or {})
    except ValidationError:
        return fallback_label
    decision = _resolve_export_file_name(video, payload)
    evidence = payload.recording_time
    started_at = (
        evidence.recording.recording_started_at
        if evidence is not None and evidence.recording_hash == video.raw_video_hash
        else None
    )
    original_basename = _approved_original_basename(video, payload.export_file_name)
    return VideoDisplayExportFileName(
        filename=(
            fallback if decision.source == "raw_video_hash" else decision.file_name
        ),
        renamed_for_privacy=bool(video.original_file_name)
        and (
            decision.source != "original_file_name"
            or (
                decision.original_file_name_sha256 is not None
                and original_basename is None
            )
        ),
        recording_started_at=datetime.fromisoformat(started_at) if started_at else None,
        filename_approved_for_automatic_cleanup=original_basename is not None,
        approved_local_original_basename=original_basename,
    )


__all__ = [
    "VideoDisplayExportFileName",
    "decide_export_file_name",
    "file_name_contains_patient_name",
    "persist_validated_export_file_name",
    "persisted_original_export_file_name_is_approved",
    "resolve_display_export_file_name",
    "resolve_export_file_name",
]
