"""Fail-closed parity between native Rust state vocabularies and their Python mirrors.

Rust declares every state, event and action token once. Python keeps one typed
mirror per vocabulary for static checking; this module is the only registry of
those mirrors and refuses startup when any mirror drifts in either direction.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
from typing import TypeAliasType, get_args

from django.core.exceptions import ImproperlyConfigured

from endoreg_db.utils.rust_backend import (
    has_native_capability,
    native_state_vocabularies,
)


def _enum_tokens(mirror: type[Enum]) -> frozenset[str]:
    # Enum members hash by name, so compare their wire values.
    return frozenset(str(member.value) for member in mirror)


def choice_tokens(choices: Iterable[tuple[str, str]]) -> frozenset[str]:
    """Extract persisted status values without their display labels."""
    return frozenset(value for value, _label in choices)


def _literal_tokens(alias: TypeAliasType) -> frozenset[str]:
    return frozenset(str(token) for token in get_args(alias.__value__))


def native_vocabulary_mirrors() -> dict[str, frozenset[str]]:
    """Python mirror tokens keyed by native vocabulary name."""
    from lx_dtypes.models.contracts.media_recovery import (
        MediaRecoveryItemStatus,
        MediaRecoveryRunStatus,
        VideoIdentityState,
    )

    from endoreg_db.models import (
        AIDataSetExportArtifact,
        AIModelTrainingRun,
        DicomExportJob,
        FrameAnnotationExportJob,
        PatientExaminationReport,
        QuarantineItem,
        ReportImportAttempt,
        ReportLlmInferenceJob,
        UploadJob,
        VideoProcessingHistory,
    )
    from endoreg_db.models.hub.outbound_hub_transfer_job import OutboundHubTransferJob
    from endoreg_db.models.hub.storage_balancing import StorageBalanceWorkStatus
    from endoreg_db.models.hub.storage_placement import (
        StorageArtifactPlacement,
        StorageReservation,
        StorageRotation,
    )
    from endoreg_db.models.hub.transfer_job import TransferJob
    from endoreg_db.models.hub.upload_job_file import UploadJobFile
    from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
    from endoreg_db.models.state.anonymization import (
        AnonymizationPhase,
        AnonymizationState,
    )
    from endoreg_db.models.state.frame_annotation import (
        FrameAnnotationStatus,
        FrameSamplingStrategy,
        FrameTaskMode,
    )
    from endoreg_db.models.state.hub_transfer import HubExportFailureClass
    from endoreg_db.models.state.raw_pdf import RawPdfState
    from endoreg_db.models.state.video import VideoState
    from endoreg_db.models.state.video_segment_validation import (
        SegmentAnnotationStatus,
    )
    from endoreg_db.schemas.import_processing import (
        ImportMediaKind,
        ImportProcessingEvent,
        ImportProcessingStage,
    )
    from endoreg_db.services.clinical_lifecycle.state_machine import (
        AnnotationStage,
        ClinicalLifecycleEvent,
        ExportApproval,
        LifecycleInvariantViolation,
        PrivacyStage,
        ReleaseStage,
        TransitionRejection,
    )
    from endoreg_db.services.hub.cleanup import (
        RecoveryCanonicalEvidence,
        RecoveryInventoryDisposition,
        RecoveryInventoryObservation,
    )
    from endoreg_db.services.hub.outbound_export_readiness import (
        HubExportIntegrityStatus,
    )
    from endoreg_db.services.imports.lease import LeaseVerdict
    from endoreg_db.services.media.operation_gate import MediaOperationLeaseType
    from endoreg_db.services.media.recovery.states import (
        MediaRecoveryItemEvent,
        MediaRecoveryRunEvent,
    )
    from endoreg_db.services.media.state import media_flags
    from endoreg_db.services.patient_identity.matching.matching_acceptance import (
        MatchingEvent,
    )
    from endoreg_db.services.runtime.lifecycle_state_machine import (
        OperationLifecycleEvent,
        OperationLifecycleState,
        ServiceLifecycleEvent,
        ServiceLifecycleState,
    )
    from endoreg_db.services.runtime.status_writers import StatusMachine
    from endoreg_db.services.streaming.hls_media import HLS_IN_FLIGHT_STATUSES
    from endoreg_db.utils.rust_backend import (
        HlsPublicationAction,
        HlsReconciliationAction,
        HlsReservationAction,
        HubTransferEvent,
    )

    return {
        "clinical_privacy": _enum_tokens(PrivacyStage),
        "clinical_annotation": _enum_tokens(AnnotationStage),
        "clinical_release": _enum_tokens(ReleaseStage),
        "clinical_event": _enum_tokens(ClinicalLifecycleEvent),
        "clinical_approval": _enum_tokens(ExportApproval),
        "clinical_rejection": _enum_tokens(TransitionRejection),
        "clinical_violation": _enum_tokens(LifecycleInvariantViolation),
        "video_revalidation_identity": _enum_tokens(VideoIdentityState),
        "media_recovery_run_state": _literal_tokens(MediaRecoveryRunStatus),
        "media_recovery_run_event": _enum_tokens(MediaRecoveryRunEvent),
        "media_recovery_item_state": _literal_tokens(MediaRecoveryItemStatus),
        "media_recovery_item_event": _enum_tokens(MediaRecoveryItemEvent),
        "hub_export_integrity": _enum_tokens(HubExportIntegrityStatus),
        "recovery_inventory_role": _enum_tokens(UploadJobFile.Role),
        "recovery_inventory_observation": _enum_tokens(RecoveryInventoryObservation),
        "recovery_canonical_evidence": _enum_tokens(RecoveryCanonicalEvidence),
        "recovery_inventory_disposition": _enum_tokens(RecoveryInventoryDisposition),
        "hub_local_status": _enum_tokens(OutboundHubTransferJob.LocalStatus),
        "hub_remote_status": _enum_tokens(TransferJob.TransferStatus),
        "hub_failure_class": _enum_tokens(HubExportFailureClass),
        "hub_transfer_event": _enum_tokens(HubTransferEvent),
        "storage_rotation_state": _enum_tokens(StorageRotation.State),
        "storage_balance_work_status": _enum_tokens(StorageBalanceWorkStatus),
        "storage_artifact_placement_role": _enum_tokens(StorageArtifactPlacement.Role),
        "storage_artifact_placement_state": _enum_tokens(
            StorageArtifactPlacement.State
        ),
        "storage_reservation_status": _enum_tokens(StorageReservation.Status),
        "import_processing_stage": _enum_tokens(ImportProcessingStage),
        "import_media_kind": _enum_tokens(ImportMediaKind),
        "import_processing_event": _enum_tokens(ImportProcessingEvent),
        "anonymization_status": _enum_tokens(AnonymizationState),
        "anonymization_phase": _enum_tokens(AnonymizationPhase),
        "service_lifecycle_state": _enum_tokens(ServiceLifecycleState),
        "service_lifecycle_event": _enum_tokens(ServiceLifecycleEvent),
        "operation_lifecycle_state": _enum_tokens(OperationLifecycleState),
        "operation_lifecycle_event": _enum_tokens(OperationLifecycleEvent),
        "hls_artifact_status": _enum_tokens(VideoHlsArtifact.Status),
        "matching_session_event": _enum_tokens(MatchingEvent),
        "lease_verdict": _enum_tokens(LeaseVerdict),
        "media_operation_kind": _enum_tokens(MediaOperationLeaseType),
        "video_progress_flag": media_flags(VideoState),
        "report_progress_flag": media_flags(RawPdfState),
        "status_machine": _enum_tokens(StatusMachine),
        "upload_job_status": _enum_tokens(UploadJob.Status),
        "model_training_run_status": choice_tokens(AIModelTrainingRun.STATUS_CHOICES),
        "report_import_attempt_status": choice_tokens(
            ReportImportAttempt.STATUS_CHOICES
        ),
        "report_llm_inference_job_status": choice_tokens(
            ReportLlmInferenceJob.STATUS_CHOICES
        ),
        "video_processing_history_status": choice_tokens(
            VideoProcessingHistory.STATUS_CHOICES
        ),
        "quarantine_item_status": _enum_tokens(QuarantineItem.Status),
        "frame_annotation_export_job_status": _enum_tokens(
            FrameAnnotationExportJob.Status
        ),
        "ai_dataset_export_artifact_status": choice_tokens(
            AIDataSetExportArtifact.STATUS_CHOICES
        ),
        "dicom_export_job_status": _enum_tokens(DicomExportJob.Status),
        "patient_examination_report_status": _enum_tokens(
            PatientExaminationReport.Status
        ),
        "hub_inbound_transfer_status": _enum_tokens(TransferJob.TransferStatus),
        "hub_inbound_case_resolution_status": _enum_tokens(
            TransferJob.CaseResolutionStatus
        ),
        "upload_job_source_cleanup_status": _enum_tokens(UploadJob.CleanupStatus),
        "hub_outbound_local_cleanup_status": _enum_tokens(
            OutboundHubTransferJob.LocalCleanupStatus
        ),
        "hls_in_flight_status": frozenset(HLS_IN_FLIGHT_STATUSES),
        "hls_reservation_action": _enum_tokens(HlsReservationAction),
        "hls_publication_action": _enum_tokens(HlsPublicationAction),
        "hls_reconciliation_action": _enum_tokens(HlsReconciliationAction),
        "segment_annotation_status": _enum_tokens(SegmentAnnotationStatus),
        "frame_annotation_status": _enum_tokens(FrameAnnotationStatus),
        "frame_task_mode": _enum_tokens(FrameTaskMode),
        "frame_sampling_strategy": _enum_tokens(FrameSamplingStrategy),
    }


def native_vocabulary_mismatches(
    native: Mapping[str, frozenset[str]],
    mirrors: Mapping[str, frozenset[str]],
) -> list[str]:
    """Describe every difference between the native vocabularies and the mirrors."""
    mismatches = [
        f"{name}: native vocabulary has no Python mirror"
        for name in sorted(native.keys() - mirrors.keys())
    ]
    mismatches.extend(
        f"{name}: Python mirror has no native vocabulary"
        for name in sorted(mirrors.keys() - native.keys())
    )
    for name in sorted(native.keys() & mirrors.keys()):
        missing_in_python = sorted(native[name] - mirrors[name])
        missing_in_rust = sorted(mirrors[name] - native[name])
        if missing_in_python:
            mismatches.append(f"{name}: missing in Python {missing_in_python}")
        if missing_in_rust:
            mismatches.append(f"{name}: missing in Rust {missing_in_rust}")
    return mismatches


def verify_native_state_vocabularies() -> None:
    """Refuse to run when a Python mirror differs from its Rust vocabulary."""
    if not has_native_capability("workflow_ownership", "workflow_ownership_v1"):
        raise ImproperlyConfigured(
            "Required Rust workflow_ownership_v1 capability is unavailable"
        )
    mismatches = native_vocabulary_mismatches(
        native_state_vocabularies(), native_vocabulary_mirrors()
    )
    if mismatches:
        raise ImproperlyConfigured(
            "Native state vocabulary mismatch: " + "; ".join(mismatches)
        )
