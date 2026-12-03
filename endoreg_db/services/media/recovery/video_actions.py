"""Adapters from approved recovery actions to guarded video services."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import TypeVar, cast
from unicodedata import category

from django.contrib.auth.models import User
from django.db import models
from django.db.models.deletion import ProtectedError, RestrictedError
from lx_dtypes.models.contracts.video_reimport import VideoRecoveryReimportPayload

from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.hub.outbound_hub_transfer_job import OutboundHubTransferJob
from endoreg_db.models.media.anonymization_metrics import AnonymizationValidationMetric
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.pdf.report_file import (
    AnonymExaminationReport,
    AnonymHistologyReport,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.media.video.video_processing import VideoProcessingHistory
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.metadata.video_meta import VideoImportMeta, VideoMeta
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.models.state.video import VideoState
from endoreg_db.services.hub.deployment import (
    hub_mode_enabled,
    local_study_server_mode_enabled,
)
from endoreg_db.services.media.operation_gate import defer_if_video_media_busy

ModelT = TypeVar("ModelT", bound=models.Model)
NOTICE_LEDGER_TYPE = "VideoRecoveryReimport"
NOTICE_DISMISSED = "recovery_notice_dismissed"
RAW_NOTICE_LEDGER_TYPE = "VideoRawReimport"


class RecoveryActionBlocked(RuntimeError):
    """The guarded service refused a planned action."""


def local_basename(filename: str | None) -> str | None:
    label = PurePosixPath((filename or "").replace("\\", "/")).name
    label = "".join(
        char for char in label if not category(char).startswith("C")
    ).strip()
    return label if label and label not in {".", ".."} else None


def processed_generation_is_missing(video: VideoFile) -> bool:
    if video.processed_file.name:
        missing = not video.processed_file.storage.exists(video.processed_file.name)
    else:
        state = getattr(video, "state", None)
        missing = bool(state and (state.anonymized or state.anonymization_validated))
    return (
        missing
        and not OutboundHubTransferJob.objects.filter(
            video_file=video,
            processed_media_hash=video.processed_video_hash,
            local_status=OutboundHubTransferJob.LocalStatus.COMPLETED,
            remote_transfer_status="applied",
            local_files_cleanup_started_at__isnull=False,
        ).exists()
    )


def raw_reimport_is_needed(video: VideoFile) -> bool:
    if hub_mode_enabled() or local_study_server_mode_enabled():
        return False
    if video.raw_file.name and video.raw_file.storage.exists(video.raw_file.name):
        return False
    state = getattr(video, "state", None)
    return bool(
        video.raw_file.name and not (state and state.anonymization_validated)
    ) or processed_generation_is_missing(video)


def _raw_notice_dismissals(user: User):
    return AuditLedger.objects.filter(
        user=user, object_type=RAW_NOTICE_LEDGER_TYPE, action=NOTICE_DISMISSED
    )


def visible_raw_reimport_notices(
    videos: Iterable[VideoFile], user: User
) -> dict[int, str | None]:
    dismissed = set(_raw_notice_dismissals(user).values_list("object_pk", flat=True))
    return {
        video.pk: local_basename(video.original_file_name)
        for video in videos
        if str(video.pk) not in dismissed and raw_reimport_is_needed(video)
    }


def dismiss_raw_reimport_notice(video: VideoFile, user: User) -> None:
    if (
        not raw_reimport_is_needed(video)
        or _raw_notice_dismissals(user).filter(object_pk=str(video.pk)).exists()
    ):
        return
    AuditLedger.objects.create(
        user=user,
        object_type=RAW_NOTICE_LEDGER_TYPE,
        object_pk=str(video.pk),
        action=NOTICE_DISMISSED,
        data={},
    )


def _lock_rows(model: type[ModelT], ids: Iterable[int | None]) -> list[ModelT]:
    return list(
        model._base_manager.filter(pk__in={value for value in ids if value is not None})
        .order_by("pk")
        .select_for_update()
    )


def _has_incoming_reference(candidate: models.Model) -> bool:
    """Check all concrete reverse foreign keys, including hidden through tables."""
    for relation in candidate._meta.get_fields(include_hidden=True):
        if not isinstance(relation, models.ManyToOneRel):
            continue
        field = cast("models.ForeignKey[object, object]", getattr(relation, "field"))
        target = cast("models.Field[object, object]", getattr(field, "target_field"))
        if relation.related_model._base_manager.filter(
            **{field.attname: target.value_from_object(candidate)}
        ).exists():
            return True
    return False


def retire_replaced_recovery_metadata(metadata: SensitiveMeta) -> None:
    """Retain metadata shared by another clinical record; provenance can survive."""
    if (
        VideoFile.objects.filter(sensitive_meta=metadata).exists()
        or RawPdfFile.objects.filter(sensitive_meta=metadata).exists()
        or AnonymExaminationReport.objects.filter(sensitive_meta=metadata).exists()
        or AnonymHistologyReport.objects.filter(sensitive_meta=metadata).exists()
    ):
        return
    metadata.delete()


def delete_recovery_video(video: VideoFile) -> None:
    """Delete local record-owned media and exclusively attached metadata.

    The recovery executor holds the video row lock and transaction. Lock
    identity rows before checking their references so concurrent attachments
    either precede this action or fail their foreign-key check.
    """
    for artifact in (video.raw_file, video.processed_file):
        if artifact.name and not artifact.storage.exists(artifact.name):
            # The normal deletion service expects every still-referenced
            # canonical file to exist. Discover an inconsistent reference
            # before that service begins deleting other owned files.
            raise RecoveryActionBlocked("video_deletion_blocked")
    metadata_rows = _lock_rows(SensitiveMeta, [video.sensitive_meta_id])
    examinations = _lock_rows(
        PatientExamination,
        [video.examination_id, *(item.pseudo_examination_id for item in metadata_rows)],
    )
    patients = _lock_rows(
        Patient,
        [
            video.patient_id,
            *(item.pseudo_patient_id for item in metadata_rows),
            *(item.patient_id for item in examinations),
        ],
    )
    exclusive_metadata: list[models.Model] = [
        *_lock_rows(VideoState, [video.state_id]),
        *_lock_rows(VideoMeta, [video.video_meta_id]),
        *_lock_rows(VideoImportMeta, [video.import_meta_id]),
    ]
    AnonymizationValidationMetric.objects.filter(video=video, pdf__isnull=True).delete()
    try:
        # This cascades frames and segments and uses the existing storage owner
        # checks. The audit ledger and upload provenance have separate ownership.
        video.delete()
    except (FileNotFoundError, ValueError, ProtectedError, RestrictedError) as error:
        raise RecoveryActionBlocked("video_deletion_blocked") from error

    for metadata in metadata_rows:
        retire_replaced_recovery_metadata(metadata)
    for candidate in exclusive_metadata:
        if not _has_incoming_reference(candidate):
            candidate.delete()
    pseudonym_ids = {patient.pk for patient in patients if not patient.is_real_person}
    for examination in examinations:
        if examination.patient_id in pseudonym_ids and not _has_incoming_reference(
            examination
        ):
            examination.delete()
    for patient in patients:
        if patient.pk in pseudonym_ids and not _has_incoming_reference(patient):
            patient.delete()


def queue_recovery_video_reprocessing(
    video: VideoFile, *, hub_reimport_notice: bool
) -> int:
    """Reserve bounded reimport, dispatching only when recovery commits."""
    from endoreg_db.services.jobs.video_reimport_jobs import (
        dispatch_video_reimport,
    )

    defer_if_video_media_busy(video_id=video.pk)
    if not recovery_video_reprocessing_permitted(video) or not video.has_raw:
        raise RecoveryActionBlocked("video_reprocessing_blocked")
    result = dispatch_video_reimport(
        video_id=video.pk,
        payload={"refresh_predictions": False},
        recovery=VideoRecoveryReimportPayload(
            previous_sensitive_meta_id=video.sensitive_meta_id,
            hub_reimport_notice=hub_reimport_notice,
        ),
    )
    if result.status == "busy" or result.status == "already_queued":
        from endoreg_db.exceptions import MediaOperationDeferred

        raise MediaOperationDeferred("Video reprocessing is already active")
    if result.status != "queued" or result.history_id is None:
        raise RecoveryActionBlocked("video_reprocessing_unavailable")
    return result.history_id


def recovery_video_reprocessing_permitted(video: VideoFile) -> bool:
    """Read the background worker and existing integrity admission facts."""
    from endoreg_db.services.jobs.video_reimport_jobs import (
        get_video_reimport_job_mode,
        video_has_integrity_loss,
    )

    return get_video_reimport_job_mode() == "celery" and not video_has_integrity_loss(
        video
    )


def _successful_notice_histories(video_ids: Iterable[int]):
    return VideoProcessingHistory.objects.filter(
        video_id__in=video_ids,
        operation=VideoProcessingHistory.OPERATION_REPROCESSING,
        status=VideoProcessingHistory.STATUS_SUCCESS,
        config__kind="video_reimport",
        config__recovery__hub_reimport_notice=True,
    )


def _dismissed_notices(user: User, history_ids: Iterable[int]):
    return AuditLedger.objects.filter(
        user=user,
        object_type=NOTICE_LEDGER_TYPE,
        object_pk__in=[str(history_id) for history_id in history_ids],
        action=NOTICE_DISMISSED,
    )


def visible_hub_reimport_notices(video_ids: Iterable[int], user: User) -> set[int]:
    latest = dict(
        _successful_notice_histories(video_ids)
        .order_by()
        .values("video_id")
        .annotate(latest_id=models.Max("pk"))
        .values_list("video_id", "latest_id")
    )
    dismissed = set(
        _dismissed_notices(user, latest.values()).values_list("object_pk", flat=True)
    )
    return {
        video_id
        for video_id, history_id in latest.items()
        if str(history_id) not in dismissed
    }


def dismiss_hub_reimport_notice(video: VideoFile, user: User) -> None:
    """Append one per-user dismissal while holding the video row lock."""
    history_id = (
        _successful_notice_histories([video.pk])
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
    )
    if history_id is None or _dismissed_notices(user, [history_id]).exists():
        return
    AuditLedger.objects.create(
        user=user,
        object_type=NOTICE_LEDGER_TYPE,
        object_pk=str(history_id),
        action=NOTICE_DISMISSED,
        data={"video_id": video.pk},
    )
