"""Read-only evidence collection for the native recovery planner."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal, cast

from django.db.models import Q
from django.db.models.fields.files import FieldFile
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryAction,
    MediaRecoveryCheck,
    MediaRecoveryDeletionBlocker,
    MediaRecoveryInventoryObservation,
    MediaRecoveryInventoryRole,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryArtifactFacts as FileFact,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryFactsPayload as VideoRecoveryFacts,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryInventoryFacts as InventoryFact,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryInventoryRoots as InventoryRoots,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.config.secret_keyring import configured_master_keys
from endoreg_db.models.hub.outbound_hub_transfer_job import OutboundHubTransferJob
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.anonymization_metrics import AnonymizationValidationMetric
from endoreg_db.models.media.operation_lease import MediaOperationLease
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.media.video.video_processing import VideoProcessingHistory
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.state.video import VideoState
from endoreg_db.services.clinical_lifecycle.legacy_exemption import (
    has_legacy_identity_exemption,
)
from endoreg_db.services.hub.cleanup import (
    UploadSourceCleanupBlocker,
    additional_source_paths,
    observe_recovery_inventory_path,
    recovery_inventory_root_is_verified,
)
from endoreg_db.services.hub.upload_job_files import (
    DISPOSABLE_ROLES,
    has_other_file_owner,
    inventory_path,
)
from endoreg_db.services.imports.lease import LeaseVerdict, database_now, lease_phase
from endoreg_db.services.media.operation_gate import blocking_media_leases
from endoreg_db.services.media.recovery.video_actions import (
    recovery_video_reprocessing_permitted,
)
from endoreg_db.services.patient_identity.validated_media_identity import (
    committed_video_examination,
)
from endoreg_db.services.privacy.quality_evaluation import (
    direct_identifier_erasure_complete,
)
from endoreg_db.utils.paths import EndoregPathsModel, get_runtime_paths


def _field_path(field: FieldFile) -> Path | None:
    if not field.name:
        return None
    return Path(field.storage.path(field.name))


def _probe_path(path: Path, master_keys: list[bytes]) -> FileFact:
    ((status, _size, digest),) = native.probe_media_recovery_files(
        [os.fsencode(path)], master_keys, require_encrypted=True
    )
    return FileFact.model_validate({"status": status, "sha256": digest})


def _protected_file_fact(
    path: Path | None, storage: Path, master_keys: list[bytes]
) -> FileFact:
    if path is None:
        return FileFact(status="absent")
    observation = observe_recovery_inventory_path(path, storage)
    root_verified = recovery_inventory_root_is_verified(storage)
    if not root_verified:
        return FileFact(status="unsafe")
    if observation == "absent":
        return FileFact(status="absent")
    if observation != "regular":
        return FileFact(status="unsafe")
    return _probe_path(path, master_keys)


def _inventory_roots(
    paths: EndoregPathsModel,
) -> tuple[InventoryRoots, tuple[Path, ...]]:
    canonical = (paths.managed_anonymized_videos, paths.anonym_video)
    return (
        InventoryRoots(
            runtime_root=list(os.fsencode(paths.runtime_root)),
            allowed_roots=[
                list(os.fsencode(path))
                for path in (
                    paths.ingest_uploads,
                    paths.import_video,
                    paths.import_preanonymized,
                    paths.import_anonymized_video,
                    paths.migration_staging,
                    paths.transcoding,
                    paths.sensitive_video,
                    paths.sensitive_report,
                )
            ],
            canonical_roots=[list(os.fsencode(path)) for path in canonical],
        ),
        canonical,
    )


def _referenced(path: Path, storage: Path, entry: UploadJobFile) -> bool:
    names = {str(path), path.relative_to(storage).as_posix()}
    return (
        has_other_file_owner(entry.upload_job, path)
        or VideoFile.objects.filter(
            Q(raw_file__in=names)
            | Q(processed_file__in=names)
            | Q(raw_streamable_relative_path__in=names)
            | Q(processed_streamable_relative_path__in=names)
        ).exists()
        or VideoHlsArtifact.objects.filter(source_file_name__in=names).exists()
    )


def _inventory_fact(
    entry: UploadJobFile,
    *,
    roots: tuple[Path, ...],
    paths: EndoregPathsModel,
    current_digest: str | None,
    master_keys: list[bytes],
) -> InventoryFact:
    try:
        path = inventory_path(entry.path)
    except ValueError:
        path = Path(entry.path)
        observation, root_verified = "unknown", False
    else:
        observation = observe_recovery_inventory_path(path, paths.runtime_root)
        root_verified = recovery_inventory_root_is_verified(paths.runtime_root)

    evidence: Literal[
        "unverified", "unreferenced_distinct", "authenticated_unreferenced_distinct"
    ] = "unverified"
    digest = None
    if (
        root_verified
        and observation == "regular"
        and entry.role == str(UploadJobFile.Role.WORKING)
        and any(path.is_relative_to(root) for root in roots)
        and path.is_relative_to(paths.storage)
        and current_digest is not None
        and not _referenced(path, paths.storage, entry)
    ):
        result = _probe_path(path, master_keys)
        digest = result.sha256
        if result.status == "authenticated" and digest != current_digest:
            evidence = "authenticated_unreferenced_distinct"

    return InventoryFact(
        inventory_id=entry.pk,
        path=list(os.fsencode(path)),
        role=cast(MediaRecoveryInventoryRole, entry.role),
        registered=True,
        removed=entry.removed_at is not None,
        observation=cast(MediaRecoveryInventoryObservation, str(observation)),
        root_verified=root_verified,
        primary_source=entry.role == str(UploadJobFile.Role.SOURCE),
        evidence=evidence,
        sha256=digest,
    )


def _upload_jobs(video: VideoFile, *, lock: bool) -> list[UploadJob]:
    jobs = UploadJob.objects.filter(
        source_center_id=video.center_id,
        content_hash=video.raw_video_hash,
        content_type__startswith="video/",
    ).order_by("pk")
    return list(jobs.select_for_update() if lock else jobs)


def _upload_is_active(jobs: list[UploadJob]) -> bool:
    if not jobs:
        return False
    now = database_now(UploadJob.objects.filter(pk=jobs[0].pk))
    return any(
        job.status
        in {
            UploadJob.Status.PENDING,
            UploadJob.Status.PROCESSING,
            UploadJob.Status.RETRYING,
            UploadJob.Status.CANCEL_REQUESTED,
        }
        or job.retryable
        or job.cleanup_status == UploadJob.CleanupStatus.DELETING
        or lease_phase(job.processing_lease_expires_at, now) == LeaseVerdict.LIVE
        for job in UploadJob.objects.filter(pk__in=[row.pk for row in jobs])
    )


def _deletion_blocker(jobs: list[UploadJob]) -> MediaRecoveryDeletionBlocker | None:
    for job in jobs:
        _, blocker = additional_source_paths(job)
        if blocker != UploadSourceCleanupBlocker.NONE:
            return blocker.value
    return None


def _has_shared_identity(meta: SensitiveMeta | None) -> bool:
    if meta is None:
        return False
    shared = Q()
    if meta.pseudo_patient_id is not None:
        shared |= Q(pseudo_patient_id=meta.pseudo_patient_id)
    if meta.pseudo_examination_id is not None:
        shared |= Q(pseudo_examination_id=meta.pseudo_examination_id)
    return (
        bool(shared)
        and SensitiveMeta.objects.exclude(pk=meta.pk).filter(shared).exists()
    )


def _digest_or_none(value: str | None) -> str | None:
    return value if value and re.fullmatch(r"[a-f0-9]{64}", value) else None


def collect_video_facts(
    video: VideoFile,
    *,
    supported_actions: tuple[MediaRecoveryAction, ...],
    lock: bool = False,
    checks: tuple[MediaRecoveryCheck, ...] = (),
) -> VideoRecoveryFacts:
    paths = get_runtime_paths()
    keyring = configured_master_keys()
    master_keys = list(keyring.readers) if keyring is not None else []
    raw = _protected_file_fact(_field_path(video.raw_file), paths.storage, master_keys)
    processed = _protected_file_fact(
        _field_path(video.processed_file), paths.storage, master_keys
    )
    roots, canonical = _inventory_roots(paths)
    jobs = _upload_jobs(video, lock=lock)
    entries = UploadJobFile.objects.filter(
        upload_job__in=jobs, role__in=DISPOSABLE_ROLES
    ).order_by("upload_job_id", "pk")
    if lock:
        entries = entries.select_for_update()
    entries = entries.select_related("upload_job")
    inventory = [
        _inventory_fact(
            entry,
            roots=canonical,
            paths=paths,
            current_digest=processed.sha256,
            master_keys=master_keys,
        )
        for entry in entries[:4097].iterator()
    ]
    meta = cast(SensitiveMeta | None, video.sensitive_meta)
    state = cast(VideoState | None, video.state)
    transfers = OutboundHubTransferJob.objects.filter(video_file_id=video.pk)
    validated = state is not None and state.anonymization_validated
    previously_validated = (
        validated
        or AnonymizationValidationMetric.objects.filter(
            video_id=video.pk, status_after="validated"
        ).exists()
    )
    hub_completed = transfers.filter(
        local_status=OutboundHubTransferJob.LocalStatus.COMPLETED
    ).exists()
    active_transfer = transfers.exclude(
        local_status__in=[
            OutboundHubTransferJob.LocalStatus.COMPLETED,
            OutboundHubTransferJob.LocalStatus.FAILED,
        ]
    ).exists()
    active_history = VideoProcessingHistory.objects.filter(
        video_id=video.pk,
        status__in=[
            VideoProcessingHistory.STATUS_PENDING,
            VideoProcessingHistory.STATUS_RUNNING,
        ],
    ).exists()
    leases = MediaOperationLease.objects.filter(video_id=video.pk).filter(
        blocking_media_leases()
    )
    erased = meta is not None and meta.direct_identifiers_cleared_at is not None
    return VideoRecoveryFacts(
        video_id=video.pk,
        raw=raw,
        processed=processed,
        identifiers_erased=erased,
        reimport_permitted=recovery_video_reprocessing_permitted(video),
        identity_verified=meta is not None
        and meta.is_verified
        and (not erased or direct_identifier_erasure_complete(meta)),
        identity_committed=meta is not None
        and committed_video_examination(video) is not None,
        legacy_exemption=has_legacy_identity_exemption(video.pk),
        validated=validated,
        previously_validated=previously_validated,
        hub_transfer_completed=hub_completed,
        transfer_active=active_transfer,
        processing_active=active_history or _upload_is_active(jobs),
        media_lease_active=leases.exists(),
        shared_pseudonym=_has_shared_identity(meta),
        processed_expected=bool(video.processed_file or video.processed_video_hash)
        or state is not None
        and (state.anonymized or state.anonymization_validated)
        or previously_validated,
        inventory_roots=roots,
        inventory=inventory,
        integrity_issues=[],
        raw_expected_sha256=_digest_or_none(video.raw_video_hash),
        processed_expected_sha256=_digest_or_none(video.processed_video_hash),
        supported_actions=supported_actions,
        checks=checks,
        deletion_blocker=(
            _deletion_blocker(jobs)
            if not checks or any(check in {"identity", "deletion"} for check in checks)
            else None
        ),
    )
