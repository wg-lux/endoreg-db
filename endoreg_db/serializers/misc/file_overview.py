# pyright: reportUnusedClass=false
from __future__ import annotations

from pathlib import Path
from datetime import datetime
from typing import Literal, Protocol, TypedDict, cast
from collections.abc import Iterable

from rest_framework import serializers

from lx_dtypes.models.contracts import DocumentType as DocumentTypeContract
from lx_dtypes.models.contracts.anonymization_overview import (
    OverviewHlsMaterializationData,
    OverviewHlsMaterializationPayload,
    OverviewRecoveryNoticePayload,
    OverviewUploadJobMonitoringData,
    OverviewUploadJobMonitoringPayload,
)
from lx_dtypes.models.contracts.json_types import JsonObject

from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.services.raw_pdf_files.integrity import has_completed_report_record
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.services.streaming.hls_media import (
    hls_artifact_matches_current_source_metadata,
)
from endoreg_db.models.state.anonymization import AnonymizationState
from endoreg_db.services.hub.import_monitoring import safe_import_error_detail
from endoreg_db.services.hub.import_monitoring import (
    STORAGE_RETRY_MAX_RETRIES,
    is_retryable_storage_failure,
    video_import_monitoring_status,
)
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.services.annotations.segment_validation_workflow import (
    SegmentAnnotationStatus,
    resolve_segment_annotation_status,
)
from endoreg_db.models.state.frame_annotation import (
    FrameAnnotationStatus,
    resolve_frame_annotation_status,
)

DOCUMENT_TYPE_VALUES = {document_type.value for document_type in DocumentTypeContract}


def overview_upload_job_is_superseded(
    upload_job: UploadJob | _FileOverviewUploadJobLike, instance: VideoFile | RawPdfFile
) -> bool:
    """A failed duplicate attempt does not replace published media state."""
    state = getattr(instance, "state", None)
    return (
        upload_job.status in {"error", "lost"}
        and getattr(upload_job, "source_center_id", None) == instance.center_id
        and getattr(upload_job, "content_hash", "")
        == (
            instance.raw_video_hash
            if isinstance(instance, VideoFile)
            else instance.pdf_hash
        )
        and getattr(state, "anonymization_status", None)
        in {
            AnonymizationState.DONE_PROCESSING_ANONYMIZATION,
            AnonymizationState.VALIDATED,
        }
        and (
            has_completed_report_record(instance)
            if isinstance(instance, RawPdfFile)
            else bool(instance.processed_file and instance.processed_video_hash)
        )
    )


def overview_upload_job_media_type(
    content_type: str,
) -> Literal["pdf", "video", "unknown"]:
    """Map supported report formats to the overview's report workflow identity."""
    normalized = content_type.split(";", maxsplit=1)[0].strip().lower()
    if normalized in {"application/pdf", "text/plain", "export/txt", "text/csv"}:
        return "pdf"
    if normalized.startswith("video/"):
        return "video"
    return "unknown"


def safe_upload_job_original_filename(upload_job: _FileOverviewUploadJobLike) -> str:
    if not upload_job.original_filename:
        return ""
    normalized_name = str(upload_job.original_filename).replace("\\", "/")
    return Path(normalized_name).name


def _overview_upload_job_payload(
    upload_job: _FileOverviewUploadJobLike,
) -> OverviewUploadJobMonitoringPayload:
    source_center = getattr(upload_job, "source_center", None)
    if (
        upload_job.status in {"pending", "processing", "retrying"}
        and str(getattr(upload_job, "content_type", "")).startswith("video/")
        and getattr(upload_job, "storage_tier", None)
        != UploadJob.StorageTier.UPLOAD_PREANONYMIZED.value
        and (
            upload_job.status != "processing"
            or bool(getattr(upload_job, "processing_lease_owner", ""))
        )
        and upload_job.source_file_persisted
        and upload_job.cleanup_status in {"pending", "skipped"}
    ):
        allowed_actions = ["cancel"]
    elif upload_job.status == "anonymized":
        allowed_actions = ["delete"]
    elif (
        upload_job.status in {"error", "lost"}
        and upload_job.error_code != "duplicate_content"
    ):
        allowed_actions = ["safe_reimport", "delete"]
    else:
        allowed_actions = []
    return OverviewUploadJobMonitoringPayload.model_validate(
        {
            "id": upload_job.id,
            "status": upload_job.status,
            "ingest_mode": upload_job.ingest_mode,
            "source_system": upload_job.source_system or "unknown",
            "source_center_key": (
                source_center.center_key if source_center is not None else None
            ),
            "original_filename": safe_upload_job_original_filename(upload_job),
            "source_file_persisted": upload_job.source_file_persisted,
            "cleanup_status": upload_job.cleanup_status,
            "allowed_actions": allowed_actions,
            "error_code": upload_job.error_code,
            "error_detail": safe_import_error_detail(upload_job.error_code),
            "retryable": upload_job.retryable,
            "retry_count": upload_job.retry_count,
            "max_retries": upload_job.max_retries,
            "next_retry_at": upload_job.next_retry_at,
            "last_attempt_at": upload_job.last_attempt_at,
            "created_at": upload_job.created_at,
            "updated_at": upload_job.updated_at,
        }
    )


def overview_upload_job_summary(
    upload_job: _FileOverviewUploadJobLike,
) -> OverviewUploadJobMonitoringData:
    return _overview_upload_job_payload(upload_job).to_data()


def overview_upload_job_retry_summary(
    upload_job: UploadJob,
) -> OverviewUploadJobMonitoringData:
    """Advertise only actions supported by the unattached upload retry endpoint."""
    payload = _overview_upload_job_payload(cast(_FileOverviewUploadJobLike, upload_job))
    summary = payload.model_dump()
    can_retry = (
        upload_job.status == UploadJob.Status.RETRYING.value and upload_job.retryable
    ) or (
        is_retryable_storage_failure(upload_job)
        and upload_job.retry_count
        < max(upload_job.max_retries, STORAGE_RETRY_MAX_RETRIES)
    )
    if not can_retry:
        summary["allowed_actions"] = [
            action for action in summary["allowed_actions"] if action != "safe_reimport"
        ]
    return OverviewUploadJobMonitoringPayload.model_validate(summary).to_data()


class _FileOverviewPayload(TypedDict):
    id: int | str | None
    filename: str
    media_type: str
    anonymization_status: AnonymizationState
    annotation_status: str
    ai_prediction_status: FrameAnnotationStatus | None
    created_at: datetime
    sensitive_meta_id: int | None
    file_size: int
    upload_job: OverviewUploadJobMonitoringData | None
    hls_materializations: list[OverviewHlsMaterializationData]
    document_type: str | None
    pseudo_patient_id: int | None
    pseudo_examination_id: int | None


class _FileOverviewUploadJobLike(Protocol):
    id: int | str
    status: str
    ingest_mode: str
    source_system: str
    source_center: object | None
    original_filename: str | None
    source_file_persisted: bool
    cleanup_status: str
    created_at: datetime
    updated_at: datetime
    error_detail: str | None
    error_code: str
    retryable: bool
    retry_count: int
    max_retries: int
    next_retry_at: datetime | None
    last_attempt_at: datetime | None


class _FileOverviewSensitiveMetaLike(Protocol):
    pk: int | None
    patient_hash: str | None
    examination_hash: str | None
    pseudo_patient_id: int | None
    pseudo_examination_id: int | None


class _HlsArtifactManager(Protocol):
    def all(self) -> Iterable[VideoHlsArtifact]: ...


def current_overview_hls_artifacts(
    artifacts: Iterable[VideoHlsArtifact],
    *,
    video: VideoFile,
) -> list[VideoHlsArtifact]:
    """Prefer a current published generation over replacement attempt history."""
    current_by_kind: dict[str, VideoHlsArtifact] = {}
    for artifact in artifacts:
        if artifact.status == VideoHlsArtifact.Status.SUPERSEDED.value:
            continue
        if artifact.status == VideoHlsArtifact.Status.READY.value:
            if not hls_artifact_matches_current_source_metadata(
                video=video, artifact=artifact
            ):
                continue
            current_by_kind[artifact.artifact_kind] = artifact
            continue
        current = current_by_kind.get(artifact.artifact_kind)
        if (
            current is not None
            and current.status == VideoHlsArtifact.Status.READY.value
        ):
            continue
        if current is None or (artifact.updated_at, artifact.pk) > (
            current.updated_at,
            current.pk,
        ):
            current_by_kind[artifact.artifact_kind] = artifact
    # A failed raw derivative is historical after clinical acceptance when the
    # current anonymized generation is published. Keep active raw work visible,
    # and never hide a missing or failed processed generation.
    processed = current_by_kind.get("processed")
    raw = current_by_kind.get("raw")
    state = getattr(video, "state", None)
    if (
        getattr(state, "anonymization_validated", False)
        and processed is not None
        and processed.status == VideoHlsArtifact.Status.READY.value
        and raw is not None
        and raw.status == VideoHlsArtifact.Status.FAILED.value
    ):
        del current_by_kind["raw"]
    return [current_by_kind[kind] for kind in sorted(current_by_kind)]


def _overview_hls_status(artifact: VideoHlsArtifact) -> str:
    if artifact.status == VideoHlsArtifact.Status.VALIDATED.value:
        return "materializing"
    return artifact.status


class FileOverviewSerializer(serializers.Serializer[_FileOverviewPayload]):
    id = serializers.IntegerField(read_only=True)
    filename = serializers.CharField(read_only=True)
    media_type = serializers.CharField(read_only=True)
    anonymization_status = serializers.CharField(read_only=True)
    annotation_status = serializers.CharField(read_only=True)
    ai_prediction_status = serializers.CharField(read_only=True, allow_null=True)
    created_at = serializers.DateTimeField(read_only=True)
    sensitive_meta_id = serializers.IntegerField(read_only=True, allow_null=True)
    file_size = serializers.IntegerField(read_only=True, required=False)
    upload_job = serializers.DictField(read_only=True, allow_null=True, required=False)
    import_checkpoint = serializers.DictField(
        read_only=True, allow_null=True, required=False
    )
    hls_materializations = serializers.ListField(read_only=True, required=False)
    document_type = serializers.CharField(
        read_only=True, allow_null=True, required=False
    )
    pseudo_patient_id = serializers.IntegerField(
        read_only=True, allow_null=True, required=False
    )
    pseudo_examination_id = serializers.IntegerField(
        read_only=True, allow_null=True, required=False
    )
    hub_reimport_notice = serializers.DictField(read_only=True, required=False)
    raw_reimport_notice = serializers.DictField(read_only=True, required=False)

    def _overview_upload_job(
        self, instance: object
    ) -> _FileOverviewUploadJobLike | None:
        return cast(
            _FileOverviewUploadJobLike | None,
            getattr(instance, "_overview_upload_job", None),
        )

    def _display_filename(self, instance: object) -> str:
        media_type = "video" if isinstance(instance, VideoFile) else "report"
        return f"{media_type}-{getattr(instance, 'pk')}"

    def _upload_job_summary(
        self, instance: object
    ) -> OverviewUploadJobMonitoringData | None:
        upload_job = self._overview_upload_job(instance)
        if upload_job is None or (
            isinstance(instance, (VideoFile, RawPdfFile))
            and overview_upload_job_is_superseded(upload_job, instance)
        ):
            return None
        return overview_upload_job_summary(upload_job)

    def _hls_materializations(
        self, instance: object
    ) -> list[OverviewHlsMaterializationData]:
        if not isinstance(instance, VideoFile):
            return []
        manager = cast(_HlsArtifactManager, getattr(instance, "hls_artifacts"))
        artifacts = current_overview_hls_artifacts(manager.all(), video=instance)
        upload_job = self._overview_upload_job(instance)
        return [
            OverviewHlsMaterializationPayload.model_validate(
                {
                    "artifact_kind": artifact.artifact_kind,
                    "status": _overview_hls_status(artifact),
                    "triggering_upload_job_id": (
                        upload_job.id if upload_job is not None else None
                    ),
                    "source_generation_id": artifact.source_generation_id,
                    "target_generation_id": artifact.key_id,
                    "segment_count": artifact.segment_count,
                    "error_code": artifact.error_code,
                    "created_at": artifact.created_at,
                    "updated_at": artifact.updated_at,
                }
            ).to_data()
            for artifact in artifacts
        ]

    def _pdf_document_type(self, instance: RawPdfFile) -> str | None:
        report = getattr(instance, "anonym_examination_report", None)
        report_type = getattr(report, "type", None) if report is not None else None
        report_type_name = getattr(report_type, "name", None)
        if (
            isinstance(report_type_name, str)
            and report_type_name in DOCUMENT_TYPE_VALUES
        ):
            return report_type_name

        raw_meta: JsonObject
        if isinstance(instance.raw_meta, dict):
            raw_meta = instance.raw_meta
        else:
            raw_meta = cast(JsonObject, {})
        raw_document_type = raw_meta.get("document_type")
        if (
            isinstance(raw_document_type, str)
            and raw_document_type in DOCUMENT_TYPE_VALUES
        ):
            return raw_document_type

        return None

    def to_representation(self, instance: object) -> dict[str, object]:
        # 1. Extract Type-Specific Data
        if isinstance(instance, VideoFile):
            media_type = "video"
            filename = self._display_filename(instance)
            created_at = instance.uploaded_at
            # Use the state relation optimized in the View
            state_obj = cast(object | None, instance.state)
            sensitive_meta = cast(
                _FileOverviewSensitiveMetaLike | None, instance.sensitive_meta
            )
            document_type = None
            annotation_status = SegmentAnnotationStatus(
                resolve_segment_annotation_status(instance)
            ).value
            ai_prediction_status = resolve_frame_annotation_status(instance).value
            try:
                file_size = instance.raw_file.size if instance.raw_file else 0
            except Exception:
                file_size = 0

        elif isinstance(instance, RawPdfFile):
            media_type = "pdf"
            filename = self._display_filename(instance)
            created_at = instance.date_created
            state_obj = cast(object | None, instance.state)
            sensitive_meta = cast(
                _FileOverviewSensitiveMetaLike | None, instance.sensitive_meta
            )
            document_type = self._pdf_document_type(instance)
            annotation_status = SegmentAnnotationStatus.NOT_STARTED.value
            # Segment and frame AI predictions exist only for videos.
            ai_prediction_status = None
            try:
                file_size = instance.file.size if instance.file else 0
            except Exception:
                file_size = 0

        else:
            raise TypeError(f"Unexpected object type: {type(instance)}")

        # Keep stale media progress from hiding a fenced upload interruption.
        raw_status = getattr(
            state_obj, "anonymization_status", AnonymizationState.NOT_STARTED
        )
        if isinstance(instance, VideoFile):
            raw_status = video_import_monitoring_status(
                instance,
                upload_job=cast(UploadJob | None, self._overview_upload_job(instance)),
            )

        from endoreg_db.services.imports.checkpoints import (
            media_import_checkpoint,
            checkpoint_retry_media,
            has_pending_import_checkpoint,
        )

        checkpoint = media_import_checkpoint(instance)
        upload_job = self._overview_upload_job(instance)
        checkpoint_summary = None
        if checkpoint is not None and has_pending_import_checkpoint(instance):
            checkpoint_summary = {
                "stage": checkpoint.stage,
                "completed_at": checkpoint.completed_at.isoformat(),
                "can_resume": isinstance(upload_job, UploadJob)
                and checkpoint_retry_media(upload_job) is not None,
                "can_prioritize": isinstance(upload_job, UploadJob)
                and checkpoint_retry_media(upload_job, include_queued=True) is not None,
                "prioritized": bool(
                    isinstance(upload_job, UploadJob)
                    and upload_job.processing_stack is not None
                    and upload_job.processing_stack.get("priority") == 1
                ),
            }

        return {
            "id": instance.pk,
            "filename": filename,
            "media_type": media_type,
            "anonymization_status": raw_status,
            "annotation_status": annotation_status,
            "ai_prediction_status": ai_prediction_status,
            "created_at": created_at,
            "sensitive_meta_id": sensitive_meta.pk if sensitive_meta else None,
            "file_size": file_size,
            "upload_job": self._upload_job_summary(instance),
            "import_checkpoint": checkpoint_summary,
            "hls_materializations": self._hls_materializations(instance),
            "document_type": document_type,
            "pseudo_patient_id": (
                getattr(sensitive_meta, "pseudo_patient_id", None)
                if sensitive_meta
                else None
            ),
            "pseudo_examination_id": (
                getattr(sensitive_meta, "pseudo_examination_id", None)
                if sensitive_meta
                else None
            ),
            **(
                {
                    "hub_reimport_notice": OverviewRecoveryNoticePayload(
                        kind="hub_reimport"
                    ).to_data()
                }
                if self.context.get("hub_reimport_notice") is True
                else {}
            ),
            **(
                {"raw_reimport_notice": self.context["raw_reimport_notice"]}
                if self.context.get("raw_reimport_notice") is not None
                else {}
            ),
        }


class CrossCenterProcessedOverviewSerializer(serializers.Serializer[VideoFile]):
    """Shape-compatible, pseudonymous overview payload for hub-wide reads."""

    def to_representation(self, instance: VideoFile) -> dict[str, object]:
        state = getattr(instance, "state", None)
        raw_status = getattr(
            state,
            "anonymization_status",
            AnonymizationState.NOT_STARTED,
        )
        center = getattr(instance, "center", None)
        return {
            "id": instance.pk,
            "filename": f"Video {instance.pk}",
            "media_type": "video",
            "anonymization_status": raw_status,
            "annotation_status": SegmentAnnotationStatus(
                resolve_segment_annotation_status(instance)
            ).value,
            "ai_prediction_status": resolve_frame_annotation_status(instance).value,
            "created_at": instance.uploaded_at,
            "sensitive_meta_id": None,
            "file_size": 0,
            "upload_job": None,
            "hls_materializations": [],
            "document_type": None,
            "pseudo_patient_id": None,
            "pseudo_examination_id": None,
            "center_key": getattr(center, "center_key", None),
            "center_name": getattr(center, "display_name", None),
        }
