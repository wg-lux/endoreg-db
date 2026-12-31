"""Upload and watcher orchestration with historical helper re-exports.

Start with services/hub/structure.yml for the ownership map. Provenance lives in
ingest_provenance.py; preanonymized identity handling in preanonymized_metadata.py.
Keep job dispatch, transactions, publication and cleanup sequencing here.
"""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from collections.abc import Callable, Generator, Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core.exceptions import ObjectDoesNotExist
from django.core.files import File
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from kombu.exceptions import OperationalError as KombuOperationalError
from lx_dtypes.models.contracts.json_types import JsonObject
from lx_dtypes.models.interface.data_formats import (
    DataFormatError,
    DataFormatId,
    RecordValidationError,
    read_record,
)

# Explicit re-exports preserve historical helper imports and object identity.
from endoreg_db import endoreg_rust_backend as native
from endoreg_db.exceptions import InsufficientStorageError
from endoreg_db.models.administration.ai.ai_model import AiModel
from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.medical.hardware.endoscopy_processor import EndoscopyProcessor
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.services.cases.auto_resolution import auto_resolve_media_case
from endoreg_db.services.centers.access import resolve_allowed_center_ids
from endoreg_db.services.centers.defaults import resolve_local_center
from endoreg_db.services.hub import ingest_provenance, preanonymized_metadata
from endoreg_db.services.hub.audit import emit_hub_audit_event
from endoreg_db.services.hub.cleanup import (
    cleanup_upload_job_source,
    reap_upload_job_sources,
    stored_media_name_referenced,
)
from endoreg_db.services.hub.deployment import (
    hub_mode_enabled as _deployment_hub_mode_enabled,
)
from endoreg_db.services.hub.deployment import local_study_server_mode_enabled
from endoreg_db.services.hub.import_monitoring import (
    STALE_UPLOAD_JOB_AGE,
    schedule_dispatch_retry,
    schedule_processing_retry,
    schedule_storage_retry,
)
from endoreg_db.services.hub.ingest_provenance import (
    UploadProvenance as UploadProvenance,
)
from endoreg_db.services.hub.ingest_provenance import (
    normalized_upload_provenance as _normalized_upload_provenance,
)
from endoreg_db.services.hub.ingest_provenance import (
    record_active_learning_selection_provenance as record_active_learning_selection_provenance,
)
from endoreg_db.services.hub.ingest_provenance import (
    update_upload_provenance as _update_upload_provenance,
)
from endoreg_db.services.hub.ingest_provenance import (
    upload_provenance as _upload_provenance,
)
from endoreg_db.services.hub.media_integrity import (
    MediaIntegrityResult,
    check_upload_job_import_completion,
)
from endoreg_db.services.hub.payloads import (
    LocalStudyServerPreanonymizedIngestPayload,
    PreanonymizedIngestPayload,
)
from endoreg_db.services.hub.preanonymized_metadata import (
    apply_preanonymized_metadata as _apply_preanonymized_metadata,
)
from endoreg_db.services.hub.quarantine import index_quarantine_file
from endoreg_db.services.hub.upload_center_resolution import (
    resolve_declared_upload_center as resolve_declared_upload_center,
)
from endoreg_db.services.hub.upload_job_files import (
    record_media_files,
    register_upload_job_sources,
    track_upload_job_files,
)
from endoreg_db.services.hub.upload_job_import_lease import (
    UploadJobImportInterrupted,
    UploadJobImportLease,
    UploadJobImportLeaseBusy,
    UploadJobImportLeaseHeartbeat,
    UploadJobImportLeaseLost,
    acquire_upload_job_import_lease,
    locked_upload_job_import_lease,
    raise_if_upload_job_import_interrupted,
    release_upload_job_import_lease,
)
from endoreg_db.services.hub.upload_job_state_machine import (
    idle_upload_job_recovery_filter,
    mark_upload_job_completed,
    mark_upload_job_error,
    mark_upload_job_integrity_lost,
    mark_upload_job_processing,
    retained_video_source_recovery_filter,
)
from endoreg_db.services.hub.watcher_handoff import (
    WatcherFileNotReadyError,
    claim_verified_watcher_source,
    reject_in_progress_handoff_path,
    remove_verified_watcher_source,
    watcher_file_stat,
    watcher_path_reference_text,
)
from endoreg_db.services.hub.watcher_handoff import (
    assert_watcher_file_unchanged as _assert_watcher_file_unchanged,
)
from endoreg_db.services.hub.watcher_handoff import (
    wait_for_watcher_file_ready as _wait_for_watcher_file_ready,
)
from endoreg_db.services.imports.lease import fence_matches, lease_owner_present
from endoreg_db.services.jobs.error_handling import database_recovery_reason
from endoreg_db.services.jobs.heavy_jobs import (
    HeavyJobKind,
    ensure_secure_transport_for_job_kind,
    queue_for_job_kind,
)
from endoreg_db.services.media.state import update_media_state
from endoreg_db.services.raw_pdf_files import get_or_create_raw_pdf_state
from endoreg_db.services.reports.finding_extraction import (
    record_report_finding_presence,
)
from endoreg_db.services.runtime.status_writers import set_upload_job_cleanup_status
from endoreg_db.services.streaming.streamable_media import (
    sync_video_streamable_artifacts,
)
from endoreg_db.services.video_files.state import get_or_create_video_state
from endoreg_db.utils.encryption.encrypted import EncryptedStorage
from endoreg_db.utils.file_operations import (
    atomic_move_file,
    atomic_write_file,
    get_file_hash,
    safe_delete_field_file,
    safe_unlink_file,
)
from endoreg_db.utils.paths import get_runtime_paths, to_storage_relative
from endoreg_db.utils.permissions import is_debug_mode
from endoreg_db.utils.rust_backend import is_lx_encrypted_file
from endoreg_db.utils.set_default_center import get_default_processor
from endoreg_db.utils.storage import ensure_local_file, file_exists, save_local_file
from endoreg_db.utils.storage.files import canonical_media_name
from endoreg_db.utils.structured_logging import (
    emit_structured_event,
    path_reference,
    safe_log_value,
)

UPLOAD_JOB_REUSE_ATTEMPTS = 10
logger = logging.getLogger(__name__)
WATCHER_CLEANUP_BATCH_LIMIT = 512

# These historical names are used by direct callers, not by orchestration.
_get_upload_provenance = ingest_provenance.get_upload_provenance
_attach_external_id_to_sensitive_meta = (
    preanonymized_metadata.attach_external_id_to_sensitive_meta
)
_normalize_sensitive_meta_payload = (
    preanonymized_metadata.normalize_sensitive_meta_payload
)


class CeleryTaskDispatcher(Protocol):
    def apply_async(self, *args: Any, **kwargs: Any) -> Any: ...


class DelayTaskDispatcher(Protocol):
    def delay(self, *args: Any, **kwargs: Any) -> Any: ...


def _video_upload_import_task_dispatcher() -> CeleryTaskDispatcher:
    # Local import avoids the task/service cycle:
    # ingest -> endoreg_db.tasks.run_video_upload_import_task ->
    # endoreg_db.services.hub.ingest.run_video_upload_import_job.
    from endoreg_db.tasks import run_video_upload_import_task

    return cast(CeleryTaskDispatcher, run_video_upload_import_task)


def _upload_job_task_dispatcher() -> CeleryTaskDispatcher:
    # Local import avoids the task/service cycle:
    # ingest -> endoreg_db.tasks.process_upload_job ->
    # endoreg_db.services.hub.ingest.process_upload_job.
    from endoreg_db.tasks import process_upload_job as process_upload_job_task

    return cast(CeleryTaskDispatcher, process_upload_job_task)


def _is_celery_broker_connection_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, (KombuOperationalError, ConnectionRefusedError)):
            return True
        current = current.__cause__
    return False


def _processed_report_dir() -> Path:
    return get_runtime_paths().anonym_report


def _processed_video_dir() -> Path:
    return get_runtime_paths().anonym_video


def _quarantine_dir() -> Path:
    return get_runtime_paths().quarantine


def _opportunistic_reap_watcher_sources(
    *, limit: int = WATCHER_CLEANUP_BATCH_LIMIT
) -> int:
    try:
        return reap_upload_job_sources(limit=limit)
    except Exception as exc:
        logger.warning("Watcher source cleanup preflight failed: %s", exc)
        return 0


def _cleanup_persisted_watcher_source(upload_job: UploadJob) -> bool:
    if upload_job.ingest_mode != UploadJob.IngestMode.WATCHER.value:
        return False
    if (
        upload_job.retention_policy
        != UploadJob.RetentionPolicy.DELETE_AFTER_SUCCESS.value
    ):
        return False
    if not upload_job.source_file_persisted:
        return False

    update_fields = ["updated_at"]
    if upload_job.source_file_delete_eligible_at is None:
        upload_job.source_file_delete_eligible_at = timezone.now()
        update_fields.append("source_file_delete_eligible_at")
    with transaction.atomic():
        if set_upload_job_cleanup_status(
            upload_job, UploadJob.CleanupStatus.ELIGIBLE.value
        ):
            update_fields.append("cleanup_status")
        upload_job.save(update_fields=update_fields)

    try:
        return cleanup_upload_job_source(upload_job)
    except Exception as exc:
        logger.warning(
            "Persisted watcher upload cleanup failed for %s: %s",
            upload_job.id,
            exc,
        )
        return False


class _NamedUploadFile(Protocol):
    name: str


def hub_mode_enabled() -> bool:
    return _deployment_hub_mode_enabled()


def strict_center_upload_mode_enabled() -> bool:
    return hub_mode_enabled() or local_study_server_mode_enabled()


def _compute_uploaded_file_content_hash(uploaded_file: UploadedFile[bytes]) -> str:
    digest = hashlib.sha256()
    uploaded_file.seek(0)
    for chunk in cast(Iterable[bytes], uploaded_file.chunks()):
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def resolve_upload_center(
    *,
    user: Any = None,
    center_key: str | None = None,
    center_name: str | None = None,
) -> Center | None:
    if (
        user
        and not isinstance(user, AnonymousUser)
        and getattr(user, "is_authenticated", False)
    ):
        portal_user_info = getattr(user, "portaluserinfo", None)
        examiner = (
            getattr(portal_user_info, "examiner", None) if portal_user_info else None
        )
        center = getattr(examiner, "center", None) if examiner else None
        if isinstance(center, Center):
            return center

    declared_center, _ = resolve_declared_upload_center(
        center_key=center_key,
        center_name=center_name,
    )
    if declared_center is not None:
        return declared_center

    return resolve_default_center()


def resolve_default_center() -> Center | None:
    return resolve_local_center()


def resolve_allowed_center_id(user: Any) -> int | None:
    """Compatibility adapter for callers that only support one center."""
    if (
        not user
        or isinstance(user, AnonymousUser)
        or not getattr(user, "is_authenticated", False)
    ):
        return None
    allowed_center_ids = resolve_allowed_center_ids(user)
    if allowed_center_ids is None:
        return None
    if not allowed_center_ids:
        return -1
    if len(allowed_center_ids) != 1:
        raise RuntimeError(
            "Multiple center assignments require resolve_allowed_center_ids()."
        )
    return next(iter(allowed_center_ids))


def _is_authenticated_user(user: Any) -> bool:
    return bool(
        user
        and not isinstance(user, AnonymousUser)
        and getattr(user, "is_authenticated", False)
    )


def _api_upload_context_error(
    *,
    error: str,
    hub_mode: bool,
    allowed_center_id: int | None = None,
    include_deployment_role: bool = True,
) -> tuple[None, int | None, str, dict[str, Any]]:
    details: dict[str, Any] = {"hub_mode": hub_mode}
    if include_deployment_role:
        details["local_study_server"] = local_study_server_mode_enabled()
    return None, allowed_center_id, error, details


def _single_allowed_center_id(
    allowed_center_ids: frozenset[int] | None,
) -> int | None:
    if allowed_center_ids is None or len(allowed_center_ids) != 1:
        return None
    return next(iter(allowed_center_ids))


def _center_is_outside_scope(
    center: Center | None,
    allowed_center_ids: frozenset[int] | None,
) -> bool:
    return bool(
        allowed_center_ids is not None
        and center is not None
        and center.pk not in allowed_center_ids
    )


def _resolve_api_source_center(
    *,
    strict_center_mode: bool,
    declared_center: Center | None,
    user: Any,
    center_key: str,
    center_name: str,
) -> Center | None:
    if strict_center_mode:
        return declared_center
    return resolve_upload_center(
        user=user,
        center_key=center_key,
        center_name=center_name,
    )


def _successful_api_upload_context(
    *,
    source_center: Center | None,
    allowed_center_id: int | None,
    hub_mode: bool,
    center_key: str,
    center_name: str,
) -> tuple[Center | None, int | None, None, dict[str, Any]]:
    return (
        source_center,
        allowed_center_id,
        None,
        {
            "hub_mode": hub_mode,
            "local_study_server": local_study_server_mode_enabled(),
            "declared_center_key": center_key or None,
            "declared_center_name": center_name or None,
            "resolved_center_key": (
                source_center.center_key if source_center is not None else None
            ),
        },
    )


def _strict_api_authentication_error(
    *,
    strict_center_mode: bool,
    authenticated: bool,
) -> str | None:
    if strict_center_mode and not authenticated:
        return "Authentication is required for center-scoped API uploads."
    return None


def _strict_api_center_error(
    *,
    strict_center_mode: bool,
    center_key: str,
    declared_center: Center | None,
) -> str | None:
    if strict_center_mode and (not center_key or declared_center is None):
        return "center_key is required for center-scoped API uploads."
    return None


def _api_center_access_error(
    *,
    declared_center: Center | None,
    allowed_center_ids: frozenset[int] | None,
) -> str | None:
    if allowed_center_ids == frozenset():
        return "You do not have access to upload jobs."
    if _center_is_outside_scope(declared_center, allowed_center_ids):
        return "Upload center is outside the authenticated scope"
    return None


def _resolve_api_declared_center_context(
    *,
    strict_center_mode: bool,
    center_key: str,
    center_name: str,
) -> tuple[Center | None, str | None]:
    declared_center, resolution_error = resolve_declared_upload_center(
        center_key=center_key,
        center_name=center_name,
    )
    if resolution_error is not None:
        return None, resolution_error
    return declared_center, _strict_api_center_error(
        strict_center_mode=strict_center_mode,
        center_key=center_key,
        declared_center=declared_center,
    )


def _allowed_api_center_ids(
    *,
    user: Any,
    authenticated: bool,
) -> frozenset[int] | None:
    if is_debug_mode() and not authenticated:
        return None
    return resolve_allowed_center_ids(user)


def _emit_api_center_resolved(
    *,
    user: Any,
    hub_mode: bool,
    center_key: str,
    center_name: str,
    source_center: Center | None,
    allowed_center_id: int | None,
) -> None:
    emit_hub_audit_event(
        "hub.center_resolved",
        source_system="api",
        request_user=user,
        hub_mode=hub_mode,
        declared_center_key=center_key or None,
        declared_center_name=center_name or None,
        resolved_center_key=(
            source_center.center_key if source_center is not None else None
        ),
        allowed_center_id=allowed_center_id,
    )


def _normalized_center_identity(
    *,
    center_key: str | None,
    center_name: str | None,
) -> tuple[str, str]:
    return (center_key or "").strip(), (center_name or "").strip()


def resolve_api_upload_context(
    *,
    user: Any = None,
    center_key: str | None = None,
    center_name: str | None = None,
) -> tuple[Center | None, int | None, str | None, dict[str, Any]]:
    normalized_center_key, normalized_center_name = _normalized_center_identity(
        center_key=center_key,
        center_name=center_name,
    )
    hub_mode = hub_mode_enabled()
    strict_center_mode = strict_center_upload_mode_enabled()
    authenticated = _is_authenticated_user(user)
    authentication_error = _strict_api_authentication_error(
        strict_center_mode=strict_center_mode,
        authenticated=authenticated,
    )
    if authentication_error is not None:
        return _api_upload_context_error(
            error=authentication_error,
            hub_mode=hub_mode,
        )

    declared_center, center_resolution_error = _resolve_api_declared_center_context(
        strict_center_mode=strict_center_mode,
        center_key=normalized_center_key,
        center_name=normalized_center_name,
    )
    if center_resolution_error is not None:
        return _api_upload_context_error(
            error=center_resolution_error,
            hub_mode=hub_mode,
        )

    allowed_center_ids = _allowed_api_center_ids(
        user=user,
        authenticated=authenticated,
    )
    allowed_center_id = _single_allowed_center_id(allowed_center_ids)
    access_error = _api_center_access_error(
        declared_center=declared_center,
        allowed_center_ids=allowed_center_ids,
    )
    if access_error is not None:
        return _api_upload_context_error(
            error=access_error,
            hub_mode=hub_mode,
            allowed_center_id=allowed_center_id,
        )

    source_center = _resolve_api_source_center(
        strict_center_mode=strict_center_mode,
        declared_center=declared_center,
        user=user,
        center_key=normalized_center_key,
        center_name=normalized_center_name,
    )
    _emit_api_center_resolved(
        user=user,
        hub_mode=hub_mode,
        center_key=normalized_center_key,
        center_name=normalized_center_name,
        source_center=source_center,
        allowed_center_id=allowed_center_id,
    )
    if _center_is_outside_scope(source_center, allowed_center_ids):
        return _api_upload_context_error(
            error="Upload center is outside the authenticated scope",
            hub_mode=hub_mode,
            allowed_center_id=allowed_center_id,
            include_deployment_role=False,
        )

    return _successful_api_upload_context(
        source_center=source_center,
        allowed_center_id=allowed_center_id,
        hub_mode=hub_mode,
        center_key=normalized_center_key,
        center_name=normalized_center_name,
    )


def _upload_job_has_usable_media(upload_job: UploadJob) -> bool:
    return check_upload_job_import_completion(upload_job).ok


def _safe_existing_media_root_path(storage_name: str | None) -> Path | None:
    if not storage_name:
        return None
    media_root = get_runtime_paths().storage
    if not media_root:
        return None
    media_root = media_root.resolve()
    candidate = (media_root / storage_name).resolve()
    try:
        candidate.relative_to(media_root)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


@contextmanager
def _ensure_upload_job_local_file(
    job: UploadJob,
    *,
    lease: UploadJobImportLease,
) -> Generator[Path, None, None]:
    with ExitStack() as stack:
        try:
            file_path = stack.enter_context(ensure_local_file(job.file))
        except OSError:
            pass
        else:
            _verify_upload_source_identity(job, lease=lease, file_path=Path(file_path))
            yield Path(file_path)
            return
        fallback_path = _safe_existing_media_root_path(job.file.name)
        if fallback_path is None:
            raise FileNotFoundError("Upload source is unavailable")
        encrypted = is_lx_encrypted_file(fallback_path)
        if encrypted:
            storage = EncryptedStorage(location=fallback_path.parent)
            plaintext_size = storage.get_plaintext_size(fallback_path.name)
            plaintext_path = get_runtime_paths().transcoding / (
                f"upload-source-{uuid.uuid4().hex}{fallback_path.suffix}"
            )
            stack.callback(safe_unlink_file, plaintext_path, missing_ok=True)
            atomic_write_file(
                destination=plaintext_path,
                content=storage.iter_decrypted_range(
                    fallback_path.name, start=0, end=plaintext_size - 1
                ),
                required_bytes=plaintext_size,
                file_mode=0o600,
            )
        else:
            plaintext_path = fallback_path
        _verify_upload_source_identity(job, lease=lease, file_path=plaintext_path)
        emit_structured_event(
            logger,
            "import.verified_source_fallback",
            level=logging.WARNING,
            upload_job_id=str(job.id),
            encrypted=encrypted,
        )
        yield plaintext_path


def _verify_upload_source_identity(
    job: UploadJob, *, lease: UploadJobImportLease, file_path: Path
) -> None:
    source_hash = get_file_hash(file_path)
    with locked_upload_job_import_lease(lease) as owned_job:
        if owned_job.content_hash and source_hash != owned_job.content_hash:
            raise OSError("Upload source failed content-hash verification")
        if not owned_job.content_hash:
            owned_job.content_hash = source_hash
            owned_job.save(update_fields=["content_hash", "updated_at"])
        job.content_hash = owned_job.content_hash


def _reserve_video_upload_import_handoff(
    *,
    upload_job_id: str,
    queue: str,
    task_id: str,
) -> tuple[UploadJob, UploadJobImportLease | None, bool]:
    upload_job_manager = UploadJob.objects
    with transaction.atomic():
        job = (
            upload_job_manager.select_for_update(of=("self",))
            .select_related(
                "source_center",
                "sensitive_meta",
            )
            .get(id=upload_job_id)
        )
        if job.status in {
            UploadJob.Status.CANCEL_REQUESTED,
            UploadJob.Status.CANCELLED,
        }:
            return job, None, False
        if job.status == UploadJob.Status.ANONYMIZED.value:
            return job, None, False
        if not job.file or not job.file.name:
            mark_upload_job_integrity_lost(job, "Upload job has no stored file")
            return job, None, False
        if job.source_center is None:
            mark_upload_job_error(
                job,
                "Upload job has no resolved source center",
                error_code=UploadJob.ErrorCode.INVALID_CONFIGURATION.value,
            )
            return job, None, False

        provenance = _upload_provenance(
            cast(UploadProvenance | None, job.processing_provenance)
        )
        existing_task_id = provenance.get("video_import_task_id")
        if (
            job.status == UploadJob.Status.PROCESSING.value
            and job.retry_count == 0
            and not lease_owner_present(job.processing_lease_owner)
            and isinstance(existing_task_id, str)
            and existing_task_id.strip()
            and timezone.now() - job.updated_at <= STALE_UPLOAD_JOB_AGE
        ):
            # Compatibility for jobs that were already processing when the
            # lease migration was deployed. New reservations always use leases.
            return job, None, False

        try:
            lease = acquire_upload_job_import_lease(
                upload_job_id=str(job.pk),
                owner=f"queued-task:{task_id}",
            )
        except UploadJobImportLeaseBusy:
            return job, None, False

        job.refresh_from_db()
        from endoreg_db.schemas.import_processing import ImportProcessingEvent
        from endoreg_db.services.imports.processing import (
            update_import_processing_stack,
        )

        update_import_processing_stack(job.pk, ImportProcessingEvent.VALIDATE)
        mark_upload_job_processing(job)
        _update_upload_provenance(
            job,
            stored_upload_path=job.file.name,
            processing_handoff="ffmpeg_media",
            video_import_task_id=task_id,
            video_import_queue=queue,
            video_import_fencing_epoch=lease.fencing_epoch,
        )
        job.save(
            update_fields=[
                "processing_provenance",
                "updated_at",
            ]
        )
        return job, lease, True


def _media_integrity_provenance(
    result: MediaIntegrityResult,
    *,
    previous_upload_job_id: uuid.UUID | str | None = None,
) -> JsonObject:
    provenance: JsonObject = {
        "media_integrity_status": result.status.value,
        "media_integrity_reason": result.reason,
    }
    if result.missing_artifacts:
        provenance["media_integrity_missing_artifacts"] = list(result.missing_artifacts)
    if previous_upload_job_id is not None:
        provenance["previous_upload_job_id"] = str(previous_upload_job_id)
    return provenance


@dataclass(frozen=True)
class _UploadJobCreateContext:
    uploaded_file: UploadedFile[bytes] | _NamedUploadFile | None
    content_type: str
    created_by: object | None
    source_center: Center | None
    source_system: str
    content_hash: str
    idempotency_key: str
    ingest_mode: str
    storage_class: str
    storage_tier: str
    retention_policy: str
    source_file_persisted: bool
    cleanup_status: str
    processing_provenance: UploadProvenance


@dataclass(frozen=True)
class InvalidUploadJobReuse:
    job_id: str
    reason: str
    status: str
    integrity_result: MediaIntegrityResult | None = None


def _normalized_upload_content_hash(
    *,
    uploaded_file: UploadedFile[bytes] | _NamedUploadFile | None,
    content_hash: str,
) -> str:
    normalized_content_hash = (content_hash or "").strip()
    if normalized_content_hash:
        return normalized_content_hash
    if not isinstance(uploaded_file, UploadedFile):
        raise ValueError("uploaded_file is required when content_hash is blank")
    return _compute_uploaded_file_content_hash(uploaded_file)


class UploadJobIdempotencyConflict(ValueError):
    """A durable upload key was replayed with different content."""


def _matching_active_upload_job(
    context: _UploadJobCreateContext,
) -> UploadJob | None:
    if context.idempotency_key:
        keyed_job = (
            UploadJob.objects.select_for_update()
            .filter(
                source_center=context.source_center,
                source_system=context.source_system,
                ingest_mode=context.ingest_mode,
                storage_class=context.storage_class,
                storage_tier=context.storage_tier,
                idempotency_key=context.idempotency_key,
            )
            .order_by("-created_at")
            .first()
        )
        if keyed_job is not None and (
            keyed_job.content_hash != context.content_hash
            or keyed_job.content_type != context.content_type
        ):
            raise UploadJobIdempotencyConflict(
                "Upload idempotency key is already bound to different content."
            )
        # The active content constraint identifies the same row for a scoped center.
        if (
            keyed_job is not None
            and context.source_center is not None
            and keyed_job.status not in (UploadJob.Status.ERROR, UploadJob.Status.LOST)
        ):
            return keyed_job
    existing_job_qs = (
        UploadJob.objects.filter(
            source_center=context.source_center,
            content_type=context.content_type,
        )
        .exclude(status__in=[UploadJob.Status.ERROR, UploadJob.Status.LOST])
        .select_for_update()
    )
    if context.content_hash:
        existing_job = existing_job_qs.filter(content_hash=context.content_hash).first()
        if existing_job is not None:
            return existing_job
    if not context.idempotency_key:
        return None
    return existing_job_qs.filter(
        idempotency_key=context.idempotency_key,
        source_system=context.source_system,
        ingest_mode=context.ingest_mode,
        storage_class=context.storage_class,
        storage_tier=context.storage_tier,
    ).first()


def _recover_stale_active_upload_job(
    existing_job: UploadJob,
) -> InvalidUploadJobReuse | None:
    """Recover a stale pending/processing job in place under the caller's row lock.

    Repeated delivery converges on one row: a job owned by a lease,
    cancellation or cleanup stays with that protocol, and an idle video job
    admitted by the shared retained-source recovery policy is rescheduled within
    its bounded retry budget. Any other stale job, or one with an exhausted
    budget, is invalidated so the current delivery can re-ingest its content.
    """
    updated_at = getattr(existing_job, "updated_at", None)
    if updated_at and timezone.now() - updated_at <= STALE_UPLOAD_JOB_AGE:
        return None
    jobs = UploadJob.objects.filter(pk=existing_job.pk)
    if not jobs.filter(idle_upload_job_recovery_filter()).exists():
        return None
    previous_status = existing_job.status
    if jobs.filter(retained_video_source_recovery_filter()).exists() and file_exists(
        existing_job.file
    ):
        if schedule_processing_retry(
            existing_job,
            technical_detail=(
                f"Stale {previous_status} upload job rescheduled in place "
                "from its retained source."
            ),
        ):
            emit_structured_event(
                logger,
                "import.stale_upload_job_recovered",
                upload_job_id=str(existing_job.pk),
                previous_status=previous_status,
                retry_count=existing_job.retry_count,
                max_retries=existing_job.max_retries,
            )
            return None
        # The exhausted budget is recorded on this row as a terminal error.
        return InvalidUploadJobReuse(
            job_id=str(existing_job.id),
            reason="Stale upload job exhausted its retry budget. Forcing re-ingest.",
            status=UploadJob.Status.ERROR.value,
        )
    return InvalidUploadJobReuse(
        job_id=str(existing_job.id),
        reason=(
            "Existing upload job was stale in pending/processing state. "
            "Forcing re-ingest."
        ),
        status=UploadJob.Status.ERROR.value,
    )


def _assess_completed_upload_job_reuse(
    existing_job: UploadJob,
) -> InvalidUploadJobReuse | None:
    integrity_result = check_upload_job_import_completion(existing_job)
    if integrity_result.ok:
        return None
    return InvalidUploadJobReuse(
        job_id=str(existing_job.id),
        reason=(
            "Completed upload job failed media integrity check: "
            f"{integrity_result.reason} Forcing re-ingest."
        ),
        status=UploadJob.Status.LOST.value,
        integrity_result=integrity_result,
    )


def _assess_upload_job_reuse(
    existing_job: UploadJob,
) -> InvalidUploadJobReuse | None:
    if existing_job.status in {
        UploadJob.Status.CANCEL_REQUESTED,
        UploadJob.Status.CANCELLED,
    }:
        return None
    if existing_job.status == UploadJob.Status.RETRYING:
        return None
    if existing_job.status in {
        UploadJob.Status.PENDING,
        UploadJob.Status.PROCESSING,
    }:
        return _recover_stale_active_upload_job(existing_job)
    if existing_job.status == UploadJob.Status.ANONYMIZED.value:
        return _assess_completed_upload_job_reuse(existing_job)
    return InvalidUploadJobReuse(
        job_id=str(existing_job.id),
        reason="Previous job was incomplete or invalid for reuse. Forcing re-ingest.",
        status=UploadJob.Status.ERROR.value,
    )


def _audit_reused_upload_job(
    *,
    existing_job: UploadJob,
    context: _UploadJobCreateContext,
) -> None:
    emit_hub_audit_event(
        "hub.upload_job_reused",
        upload_job_id=str(existing_job.id),
        source_system=context.source_system,
        request_user=context.created_by,
        center_key=(
            context.source_center.center_key
            if context.source_center is not None
            else None
        ),
        ingest_mode=context.ingest_mode,
        idempotency_key=context.idempotency_key,
    )


def _authenticated_upload_creator(created_by: object | None) -> User | None:
    if getattr(created_by, "is_authenticated", False):
        return cast(User, created_by)
    return None


def _create_upload_job(
    *,
    context: _UploadJobCreateContext,
    reingest_provenance_updates: JsonObject,
) -> UploadJob:
    if isinstance(context.uploaded_file, UploadedFile):
        context.uploaded_file.seek(0)
    return UploadJob.objects.create(
        file=context.uploaded_file,
        content_type=context.content_type,
        source_center=context.source_center,
        source_system=context.source_system,
        content_hash=context.content_hash,
        idempotency_key=context.idempotency_key,
        ingest_mode=context.ingest_mode,
        storage_class=context.storage_class,
        storage_tier=context.storage_tier,
        retention_policy=context.retention_policy,
        source_file_persisted=context.source_file_persisted,
        cleanup_status=context.cleanup_status,
        original_filename=getattr(context.uploaded_file, "name", "") or "",
        processing_provenance=_normalized_upload_provenance(
            ingest_mode=context.ingest_mode,
            source_system=context.source_system,
            content_hash=context.content_hash,
            source_center=context.source_center,
            storage_class=context.storage_class,
            storage_tier=context.storage_tier,
            retention_policy=context.retention_policy,
            processing_provenance=cast(
                UploadProvenance,
                {
                    **context.processing_provenance,
                    **reingest_provenance_updates,
                },
            ),
        ),
        created_by=_authenticated_upload_creator(context.created_by),
    )


def _audit_created_upload_job(
    *,
    job: UploadJob,
    context: _UploadJobCreateContext,
) -> None:
    register_upload_job_sources(job)
    emit_hub_audit_event(
        "hub.upload_job_created",
        upload_job_id=str(job.id),
        source_system=context.source_system,
        request_user=context.created_by,
        center_key=(
            context.source_center.center_key
            if context.source_center is not None
            else None
        ),
        ingest_mode=context.ingest_mode,
        content_hash=context.content_hash,
        idempotency_key=context.idempotency_key,
        storage_tier=context.storage_tier,
        retention_policy=context.retention_policy,
    )


def _create_upload_job_after_conflict_check(
    *,
    context: _UploadJobCreateContext,
    reingest_provenance_updates: JsonObject,
) -> tuple[UploadJob, bool]:
    try:
        # Recover the failed insert savepoint before querying the winner.
        with transaction.atomic():
            job = _create_upload_job(
                context=context,
                reingest_provenance_updates=reingest_provenance_updates,
            )
    except IntegrityError:
        conflict_job = _matching_active_upload_job(context)
        if conflict_job is not None:
            return conflict_job, False
        raise
    _audit_created_upload_job(job=job, context=context)
    return job, True


def _attempt_upload_job_create_or_reuse(
    *,
    context: _UploadJobCreateContext,
    reingest_provenance_updates: JsonObject,
) -> tuple[UploadJob, bool] | InvalidUploadJobReuse:
    with transaction.atomic():
        existing_job = _matching_active_upload_job(context)
        if existing_job is None:
            return _create_upload_job_after_conflict_check(
                context=context,
                reingest_provenance_updates=reingest_provenance_updates,
            )
        invalid_reuse = _assess_upload_job_reuse(existing_job)
        if invalid_reuse is None:
            _audit_reused_upload_job(existing_job=existing_job, context=context)
            return existing_job, False
        logger.warning(
            "UploadJob %s found but not valid for reuse (status: %s). %s",
            existing_job.id,
            existing_job.status,
            invalid_reuse.reason,
        )
        return invalid_reuse


def _audit_upload_job_media_integrity_failure(
    *,
    invalid_job: UploadJob,
    integrity_result: MediaIntegrityResult,
    created_by: object | None,
) -> None:
    emit_hub_audit_event(
        "hub.upload_job_media_integrity_failed",
        upload_job_id=str(invalid_job.id),
        source_system=invalid_job.source_system,
        request_user=created_by,
        center_key=(
            invalid_job.source_center.center_key
            if invalid_job.source_center is not None
            else None
        ),
        ingest_mode=invalid_job.ingest_mode,
        content_hash=invalid_job.content_hash,
        media_integrity_status=integrity_result.status.value,
        media_integrity_reason=integrity_result.reason,
        missing_artifacts=list(integrity_result.missing_artifacts),
    )


def _record_invalid_upload_integrity(
    *,
    invalid_job: UploadJob,
    invalid_reuse: InvalidUploadJobReuse,
    created_by: object | None,
) -> JsonObject:
    integrity_result = invalid_reuse.integrity_result
    if integrity_result is None:
        return {}
    provenance_updates = _media_integrity_provenance(integrity_result)
    _update_upload_provenance(invalid_job, **provenance_updates)
    invalid_job.save(update_fields=["processing_provenance", "updated_at"])
    _audit_upload_job_media_integrity_failure(
        invalid_job=invalid_job,
        integrity_result=integrity_result,
        created_by=created_by,
    )
    return _media_integrity_provenance(
        integrity_result,
        previous_upload_job_id=invalid_job.id,
    )


def _mark_invalid_upload_job(
    *,
    invalid_job: UploadJob,
    invalid_reuse: InvalidUploadJobReuse,
) -> None:
    if invalid_reuse.status == UploadJob.Status.LOST.value:
        mark_upload_job_integrity_lost(
            invalid_job,
            invalid_reuse.reason,
            error_code=UploadJob.ErrorCode.MEDIA_INTEGRITY_FAILED.value,
        )
        return
    mark_upload_job_error(
        invalid_job,
        invalid_reuse.reason,
        error_code=UploadJob.ErrorCode.MEDIA_INTEGRITY_FAILED.value,
    )


def _invalidate_upload_job_for_reingest(
    *,
    invalid_reuse: InvalidUploadJobReuse,
    created_by: object | None,
) -> JsonObject:
    invalid_job = (
        UploadJob.objects.filter(pk=invalid_reuse.job_id)
        .exclude(status__in=[UploadJob.Status.ERROR, UploadJob.Status.LOST])
        .first()
    )
    if invalid_job is None:
        return {}
    reingest_updates = _record_invalid_upload_integrity(
        invalid_job=invalid_job,
        invalid_reuse=invalid_reuse,
        created_by=created_by,
    )
    _mark_invalid_upload_job(
        invalid_job=invalid_job,
        invalid_reuse=invalid_reuse,
    )
    _cleanup_persisted_watcher_source(invalid_job)
    return reingest_updates


def create_or_reuse_upload_job(
    *,
    uploaded_file: UploadedFile[bytes] | _NamedUploadFile | None,
    content_type: str,
    created_by: object | None = None,
    source_center: Center | None = None,
    source_system: str = "api",
    content_hash: str = "",
    idempotency_key: str = "",
    ingest_mode: str = UploadJob.IngestMode.API.value,
    storage_class: str = UploadJob.StorageClass.INGEST.value,
    storage_tier: str = UploadJob.StorageTier.UPLOAD_API.value,
    retention_policy: str = UploadJob.RetentionPolicy.PRESERVE_SOURCE.value,
    source_file_persisted: bool = True,
    cleanup_status: str = UploadJob.CleanupStatus.PENDING.value,
    processing_provenance: UploadProvenance | None = None,
    allow_completed_reuse_without_media: bool = False,
) -> tuple[UploadJob, bool]:
    del allow_completed_reuse_without_media
    context = _UploadJobCreateContext(
        uploaded_file=uploaded_file,
        content_type=content_type,
        created_by=created_by,
        source_center=source_center,
        source_system=source_system,
        content_hash=_normalized_upload_content_hash(
            uploaded_file=uploaded_file,
            content_hash=content_hash,
        ),
        idempotency_key=(idempotency_key or "").strip(),
        ingest_mode=ingest_mode,
        storage_class=storage_class,
        storage_tier=storage_tier,
        retention_policy=retention_policy,
        source_file_persisted=source_file_persisted,
        cleanup_status=cleanup_status,
        processing_provenance=_upload_provenance(processing_provenance),
    )
    reingest_provenance_updates: JsonObject = {}

    # Reconcile unusable previous jobs; this is not a database-error retry loop.
    for _ in range(UPLOAD_JOB_REUSE_ATTEMPTS):
        result = _attempt_upload_job_create_or_reuse(
            context=context,
            reingest_provenance_updates=reingest_provenance_updates,
        )
        if not isinstance(result, InvalidUploadJobReuse):
            return result
        reingest_provenance_updates = _invalidate_upload_job_for_reingest(
            invalid_reuse=result,
            created_by=created_by,
        )
    raise RuntimeError("UploadJob create/reuse exhausted reconciliation attempts")


def create_or_reuse_watcher_upload_job(
    *,
    file_path: Path,
    content_type: str,
    source_center: Center | None = None,
    source_system: str = "watcher",
    storage_class: str = UploadJob.StorageClass.INGEST,
    storage_tier: str = UploadJob.StorageTier.UPLOAD_WATCHER,
    retention_policy: str = UploadJob.RetentionPolicy.DELETE_AFTER_SUCCESS,
    processing_provenance: UploadProvenance | None = None,
    settled_stat: os.stat_result | None = None,
    expected_content_hash: str | None = None,
) -> tuple[UploadJob, bool]:
    file_path = Path(file_path)
    if settled_stat is None:
        settled_stat = _wait_for_watcher_file_ready(file_path)
    else:
        reject_in_progress_handoff_path(file_path)
        _assert_watcher_file_unchanged(
            file_path=file_path,
            expected_stat=settled_stat,
            current_stat=watcher_file_stat(file_path),
            stage="pre_hash_recheck",
        )
    file_hash = get_file_hash(file_path)
    stat_result = watcher_file_stat(file_path)
    _assert_watcher_file_unchanged(
        file_path=file_path,
        expected_stat=settled_stat,
        current_stat=stat_result,
        stage="post_hash",
    )
    if expected_content_hash is not None and file_hash != expected_content_hash:
        raise WatcherFileNotReadyError("Watcher media changed after sidecar validation")
    idempotency_key = (
        f"watcher:{file_hash}:{int(stat_result.st_mtime_ns)}:{stat_result.st_size}"
    )

    with file_path.open("rb") as handle:
        _assert_watcher_file_unchanged(
            file_path=file_path,
            expected_stat=stat_result,
            current_stat=os.fstat(handle.fileno()),
            stage="pre_persist",
        )
        django_file = cast(_NamedUploadFile, File(handle, name=file_path.name))
        job, created = create_or_reuse_upload_job(
            uploaded_file=django_file,
            content_type=content_type,
            created_by=None,
            source_center=source_center,
            source_system=source_system,
            content_hash=file_hash,
            idempotency_key=idempotency_key,
            ingest_mode=UploadJob.IngestMode.WATCHER,
            storage_class=storage_class,
            storage_tier=storage_tier,
            retention_policy=retention_policy,
            source_file_persisted=True,
            cleanup_status=UploadJob.CleanupStatus.PENDING,
            processing_provenance={
                "entrypoint": "watcher",
                "watched_path": str(file_path),
                "content_hash": file_hash,
                **(processing_provenance or {}),
            },
        )
        if created and get_file_hash(job.file) != file_hash:
            mark_upload_job_integrity_lost(
                job, "Watcher source changed while persisting its encrypted copy"
            )
            raise WatcherFileNotReadyError("Watcher source changed during persistence")
        return job, created


def _default_processor_name() -> str | None:
    processor = get_default_processor()
    if processor is not None:
        return processor.name
    fallback = EndoscopyProcessor.objects.order_by("pk").first()
    return fallback.name if fallback is not None else None


_PREANONYMIZED_SIDECAR_FORMATS: dict[str, DataFormatId] = {
    ".json": DataFormatId.JSON,
    ".yaml": DataFormatId.YAML,
    ".yml": DataFormatId.YAML,
}
# Sidecars may carry full anonymized report text; this bounds hostile drops only.
_PREANONYMIZED_SIDECAR_MAX_BYTES = 4 * 1024 * 1024


def _load_preanonymized_sidecar(
    file_path: Path,
    *,
    strict: bool = False,
) -> tuple[PreanonymizedIngestPayload | None, Path | None]:
    sidecar_paths = [
        candidate
        for suffix in _PREANONYMIZED_SIDECAR_FORMATS
        if (candidate := file_path.with_suffix(suffix)).exists()
    ]
    if len(sidecar_paths) > 1:
        raise ValueError(
            "Preanonymized input has multiple sidecars: "
            + ", ".join(watcher_path_reference_text(path) for path in sidecar_paths)
        )
    if not sidecar_paths:
        if strict:
            raise ValueError(
                "Preanonymized sidecar is required "
                "(.json, .yaml, or .yml); "
                f"{watcher_path_reference_text(file_path)}"
            )
        return None, None

    sidecar_path = sidecar_paths[0]
    model_cls = (
        LocalStudyServerPreanonymizedIngestPayload
        if strict
        else PreanonymizedIngestPayload
    )
    try:
        # The suffix selects the format: "report.fhir.json" is still plain JSON.
        payload = read_record(
            model_cls,
            sidecar_path,
            data_format=_PREANONYMIZED_SIDECAR_FORMATS[sidecar_path.suffix],
            max_bytes=_PREANONYMIZED_SIDECAR_MAX_BYTES,
        )
    except RecordValidationError as exc:
        raise ValueError(
            "Invalid preanonymized sidecar payload; "
            f"{watcher_path_reference_text(sidecar_path)}: {exc}"
        ) from None
    except DataFormatError as exc:
        # Codec messages carry neither sidecar content nor its path.
        raise ValueError(
            "Preanonymized sidecar must contain a mapping that can be read safely; "
            f"{watcher_path_reference_text(sidecar_path)}: {exc}"
        ) from None
    return payload, sidecar_path


def _quarantine_preanonymized_drop(
    *,
    media_path: Path,
    sidecar_path: Path | None,
    media_hash: str,
    sidecar_hash: str | None,
    upload_job: UploadJob | None = None,
) -> None:
    updates: dict[str, str] = {}
    quarantine_dir = _quarantine_dir()
    if not media_path.exists():
        return
    if media_path.exists():
        claimed_media = claim_verified_watcher_source(
            media_path, expected_hash=media_hash
        )
        if claimed_media is None:
            return
        quarantine_path = quarantine_dir / media_path.name
        if quarantine_path.exists():
            quarantine_path = quarantine_dir / f"{uuid.uuid4().hex}_{media_path.name}"
        atomic_move_file(source=claimed_media, destination=quarantine_path)
        updates["quarantined_path"] = str(quarantine_path)
        index_quarantine_file(
            quarantine_path,
            root=quarantine_dir,
            source_event="watcher.preanonymized_rejected",
            source_system=(
                upload_job.source_system if upload_job is not None else None
            ),
            reason="Preanonymized import validation failed.",
            upload_job=upload_job,
        )
    if sidecar_path is not None and sidecar_hash is not None and sidecar_path.exists():
        claimed_sidecar = claim_verified_watcher_source(
            sidecar_path, expected_hash=sidecar_hash
        )
        if claimed_sidecar is None:
            return
        quarantine_sidecar_path = quarantine_dir / sidecar_path.name
        if quarantine_sidecar_path.exists():
            quarantine_sidecar_path = (
                quarantine_dir / f"{uuid.uuid4().hex}_{sidecar_path.name}"
            )
        atomic_move_file(source=claimed_sidecar, destination=quarantine_sidecar_path)
        updates["quarantined_sidecar_path"] = str(quarantine_sidecar_path)
        index_quarantine_file(
            quarantine_sidecar_path,
            root=quarantine_dir,
            source_event="watcher.preanonymized_sidecar_rejected",
            source_system=(
                upload_job.source_system if upload_job is not None else None
            ),
            reason="Preanonymized sidecar validation failed.",
            upload_job=upload_job,
        )
    if upload_job is not None and updates:
        _update_upload_provenance(upload_job, **updates)
        upload_job.save(update_fields=["processing_provenance", "updated_at"])


def _validate_local_preanonymized_drop_path(watched_path: Path) -> None:
    drop_root = get_runtime_paths().watcher_preanonymized_drop.resolve()
    try:
        watched_path.resolve().relative_to(drop_root)
    except ValueError as exc:
        raise ValueError(
            f"Preanonymized watcher file must remain inside {drop_root}"
        ) from exc


def _persist_preanonymized_file(
    *,
    source_path: Path,
    target_path: Path,
    field_file: FieldFile,
    expected_hash: str,
) -> None:
    storage_name = to_storage_relative(target_path)
    field_file.name = storage_name
    if not field_file.storage.exists(storage_name):
        save_local_file(field_file, source_path, name=storage_name)
    if get_file_hash(field_file) != expected_hash:
        raise ValueError("Preanonymized stored artifact differs from its source")


def _preanonymized_source_hash(source_path: Path, expected: str | None) -> str:
    digest = get_file_hash(source_path)
    if expected is not None and digest != expected:
        raise ValueError("Preanonymized upload source content identity changed")
    return digest


def _finalize_preanonymized_video(
    *,
    source_path: Path,
    center: Center,
    processor_name: str | None,
    payload: PreanonymizedIngestPayload | None,
    delete_source: bool,
    original_file_name: str | None = None,
    expected_source_hash: str | None = None,
) -> VideoFile:
    raw_video_hash = _preanonymized_source_hash(source_path, expected_source_hash)
    existing_video = VideoFile.objects.filter(raw_video_hash=raw_video_hash).first()
    if existing_video is not None and existing_video.center_id != center.pk:
        raise ValueError("Preanonymized video belongs to another center")
    final_path = _processed_video_dir() / canonical_media_name(raw_video_hash, ".mp4")
    stored_file = VideoFile().processed_file
    target_already_existed = stored_file.storage.exists(to_storage_relative(final_path))
    try:
        _persist_preanonymized_file(
            source_path=source_path,
            target_path=final_path,
            field_file=stored_file,
            expected_hash=raw_video_hash,
        )
        processor = _resolve_preanonymized_video_processor(processor_name)
        relative_name = str(stored_file.name)
        with transaction.atomic():
            video = _get_or_update_preanonymized_video(
                source_path=source_path,
                center=center,
                processor=processor,
                raw_video_hash=raw_video_hash,
                relative_name=relative_name,
                original_file_name=original_file_name,
            )
            sensitive_meta = _apply_preanonymized_metadata(
                sensitive_meta=video.sensitive_meta,
                center=center,
                payload=payload,
            )
            _link_preanonymized_video_metadata(
                video=video,
                sensitive_meta=sensitive_meta,
            )
            _mark_preanonymized_video_ready(
                video=video,
                resolve_case=sensitive_meta is not None,
                human_validated=_preanonymized_approval_matches(
                    payload, raw_video_hash
                ),
            )
    except Exception:
        if not target_already_existed and not stored_media_name_referenced(
            str(stored_file.name)
        ):
            safe_delete_field_file(stored_file, missing_ok=True)
        raise

    if delete_source:
        safe_unlink_file(source_path, missing_ok=True)
    return video


def _resolve_preanonymized_video_processor(
    processor_name: str | None,
) -> EndoscopyProcessor | None:
    effective_processor_name = processor_name or _default_processor_name()
    if not effective_processor_name:
        return None
    return EndoscopyProcessor.objects.filter(name=effective_processor_name).first()


def _get_or_update_preanonymized_video(
    *,
    source_path: Path,
    center: Center,
    processor: EndoscopyProcessor | None,
    raw_video_hash: str,
    relative_name: str,
    original_file_name: str | None = None,
) -> VideoFile:
    input_name = original_file_name or source_path.name
    video = VideoFile.objects.filter(raw_video_hash=raw_video_hash).first()
    if video is None:
        return VideoFile.objects.create(
            center=center,
            processor=processor,
            original_file_name=input_name,
            raw_video_hash=raw_video_hash,
            processed_video_hash=raw_video_hash,
            suffix=".mp4",
            processed_file=relative_name,
        )

    update_fields: list[str] = []
    if video.center_id != center.pk:
        raise ValueError("Preanonymized video belongs to another center")
    if processor is not None and video.processor_id != processor.pk:
        video.processor = processor
        update_fields.append("processor")
    if video.original_file_name != input_name:
        video.original_file_name = input_name
        update_fields.append("original_file_name")
    if video.processed_video_hash != raw_video_hash:
        video.processed_video_hash = raw_video_hash
        update_fields.append("processed_video_hash")
    if getattr(video.processed_file, "name", None) != relative_name:
        video.processed_file.name = relative_name
        update_fields.append("processed_file")
    if update_fields:
        video.save(update_fields=update_fields)
    return video


def _link_preanonymized_video_metadata(
    *,
    video: VideoFile,
    sensitive_meta: SensitiveMeta | None,
) -> None:
    if sensitive_meta is None:
        return

    update_fields: list[str] = []
    sensitive_meta_patient_id = cast(
        int | None, getattr(sensitive_meta, "pseudo_patient_id", None)
    )
    sensitive_meta_examination_id = cast(
        int | None, getattr(sensitive_meta, "pseudo_examination_id", None)
    )
    if video.sensitive_meta_id != sensitive_meta.pk:
        video.sensitive_meta = sensitive_meta
        update_fields.append("sensitive_meta")
    if video.patient_id != sensitive_meta_patient_id:
        video.patient = sensitive_meta.pseudo_patient
        update_fields.append("patient")
    if video.examination_id != sensitive_meta_examination_id:
        video.examination = sensitive_meta.pseudo_examination
        update_fields.append("examination")
    if update_fields:
        video.save(update_fields=update_fields)


def _mark_preanonymized_video_ready(
    *,
    video: VideoFile,
    resolve_case: bool,
    human_validated: bool = False,
) -> None:
    state = get_or_create_video_state(video)
    state.mark_processing_not_started()
    state.mark_processing_started()
    state.mark_anonymized()
    state.mark_sensitive_meta_processed()
    if human_validated:
        state.mark_anonymization_validated()

    if resolve_case:
        try:
            auto_resolve_media_case(media_type="video", media_obj=video)
        except Exception as exc:
            logger.warning(
                "Preanonymized video case resolution failed for %s: %s",
                video.raw_video_hash,
                exc,
            )
    sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=True,
        save=True,
    )


def _finalize_preanonymized_report(
    *,
    source_path: Path,
    center: Center,
    payload: PreanonymizedIngestPayload | None,
    delete_source: bool,
    expected_source_hash: str | None = None,
) -> RawPdfFile:
    from endoreg_db.import_files.report_import_service import ReportImportService

    approval_hash = _preanonymized_source_hash(source_path, expected_source_hash)
    converted_path: Path | None = None
    try:
        if source_path.suffix.lower() == ".txt":
            converted_path = ReportImportService.create_pdf_from_text(source_path)
        report = _publish_preanonymized_report(
            source_path=converted_path or source_path,
            center=center,
            payload=payload,
            approval_hash=approval_hash,
            artifact_hash=get_file_hash(converted_path)
            if converted_path is not None
            else approval_hash,
        )
    finally:
        if converted_path is not None:
            safe_unlink_file(converted_path, missing_ok=True)
    if delete_source:
        safe_unlink_file(source_path, missing_ok=True)
    return report


def _preanonymized_approval_matches(
    payload: PreanonymizedIngestPayload | None, source_hash: str
) -> bool:
    return bool(
        payload is not None
        and payload.human_anonymization_validated is True
        and payload.file_sha256 == source_hash
        and payload.validated_by
        and payload.validated_at is not None
    )


def _bind_preanonymized_report(
    report: RawPdfFile, center: Center, payload: PreanonymizedIngestPayload | None
) -> SensitiveMeta | None:
    sensitive_meta = _apply_preanonymized_metadata(
        sensitive_meta=report.sensitive_meta,
        center=center,
        payload=payload,
    )
    update_fields: list[str] = []
    sensitive_meta_patient_id = cast(
        int | None, getattr(sensitive_meta, "pseudo_patient_id", None)
    )
    sensitive_meta_examination_id = cast(
        int | None, getattr(sensitive_meta, "pseudo_examination_id", None)
    )
    if sensitive_meta is not None and report.sensitive_meta_id != sensitive_meta.pk:
        report.sensitive_meta = sensitive_meta
        update_fields.append("sensitive_meta")
    if sensitive_meta is not None and report.patient_id != sensitive_meta_patient_id:
        report.patient = sensitive_meta.pseudo_patient
        update_fields.append("patient")
    if (
        sensitive_meta is not None
        and report.examination_id != sensitive_meta_examination_id
    ):
        report.examination = sensitive_meta.pseudo_examination
        update_fields.append("examination")
    anonymized_text = payload.anonymized_text if payload is not None else None
    if isinstance(anonymized_text, str) and report.anonymized_text != anonymized_text:
        report.anonymized_text = anonymized_text
        update_fields.append("anonymized_text")
    if update_fields:
        report.save(update_fields=update_fields)

    return sensitive_meta


def _publish_preanonymized_report(
    *,
    source_path: Path,
    center: Center,
    payload: PreanonymizedIngestPayload | None,
    approval_hash: str,
    artifact_hash: str,
) -> RawPdfFile:
    pdf_hash = approval_hash
    existing_report = RawPdfFile.objects.filter(pdf_hash=pdf_hash).first()
    if existing_report is not None and existing_report.center_id != center.pk:
        raise ValueError("Preanonymized report belongs to another center")
    final_path = _processed_report_dir() / canonical_media_name(pdf_hash, ".pdf")
    stored_file = RawPdfFile().processed_file
    target_already_existed = stored_file.storage.exists(to_storage_relative(final_path))
    try:
        _persist_preanonymized_file(
            source_path=source_path,
            target_path=final_path,
            field_file=stored_file,
            expected_hash=artifact_hash,
        )

        relative_name = str(stored_file.name)
        with transaction.atomic():
            report = RawPdfFile.objects.filter(pdf_hash=pdf_hash).first()
            if report is None:
                report = RawPdfFile.objects.create(
                    pdf_hash=pdf_hash,
                    center=center,
                    processed_file=relative_name,
                )
            else:
                update_fields: list[str] = []
                if report.center_id != center.pk:
                    raise ValueError("Preanonymized report belongs to another center")
                if report.file.name and report.file.name == report.processed_file.name:
                    # Preanonymized legacy rows aliased their processed master as
                    # raw input. Human approval must never delete that master.
                    report.file.name = ""
                    update_fields.append("file")
                if getattr(report.processed_file, "name", None) != relative_name:
                    report.processed_file.name = relative_name
                    update_fields.append("processed_file")
                if update_fields:
                    report.save(update_fields=update_fields)

            sensitive_meta = _bind_preanonymized_report(report, center, payload)
            record_report_finding_presence(report)
            state = get_or_create_raw_pdf_state(report)
            actions: dict[str, Callable[[], None]] = {
                "reset": state.mark_processing_not_started,
                "start": state.mark_processing_started,
                "anonymize": state.mark_anonymized,
                "metadata": state.mark_sensitive_meta_processed,
                "approve": state.mark_anonymization_validated,
            }
            for event in native.preanonymized_report_events(
                _preanonymized_approval_matches(payload, approval_hash)
            ):
                if event == "bind":
                    update_media_state(
                        state, changes={"processed_file_sha256": artifact_hash}
                    )
                else:
                    actions[event]()

            if sensitive_meta is not None:
                try:
                    auto_resolve_media_case(media_type="pdf", media_obj=report)
                except Exception as exc:
                    logger.warning(
                        "Preanonymized report case resolution failed for %s: %s",
                        report.pdf_hash,
                        exc,
                    )
            return report
    except Exception:
        if not target_already_existed and not stored_media_name_referenced(
            str(stored_file.name)
        ):
            safe_delete_field_file(stored_file, missing_ok=True)
        raise


def _dispatch_uploaded_report(job: UploadJob) -> bool:
    from endoreg_db.schemas.import_processing import ImportProcessingEvent
    from endoreg_db.services.imports.processing import (
        update_import_processing_stack,
    )
    from endoreg_db.services.jobs.report_llm_jobs import dispatch_report_llm_import

    update_import_processing_stack(job.pk, ImportProcessingEvent.VALIDATE)
    mark_upload_job_processing(job)
    _update_upload_provenance(job, stored_upload_path=job.file.name)
    job.save(update_fields=["processing_provenance", "updated_at"])

    dispatch_result = dispatch_report_llm_import(
        upload_job_id=str(job.id),
        payload={"source": "upload_job"},
        resume_existing=True,
    )
    with transaction.atomic():
        current = UploadJob.objects.select_for_update().get(pk=job.pk)
        if not fence_matches(
            current.processing_fencing_token, job.processing_fencing_token
        ):
            raise UploadJobImportLeaseLost(
                "Report handoff belongs to a superseded import epoch"
            )
        # Inline/eager execution owns its terminal result. Do not overwrite
        # its provenance or attempt a second transition from our old snapshot.
        if current.status in {UploadJob.Status.ERROR, UploadJob.Status.LOST}:
            return False
        outcome = native.report_dispatch_outcome(dispatch_result.status)
        if current.status == UploadJob.Status.ANONYMIZED:
            return outcome == "accepted"
        raise_if_upload_job_import_interrupted(current)
        if current.status != job.status:
            raise UploadJobImportLeaseLost(
                "Report handoff upload status changed during dispatch"
            )
        _update_upload_provenance(
            current,
            processing_handoff="llm_inference",
            llm_job_id=dispatch_result.job_id,
            llm_task_id=dispatch_result.task_id,
            llm_queue=dispatch_result.queue,
        )
        current.save(update_fields=["processing_provenance", "updated_at"])
        if outcome == "accepted":
            return True
        if outcome == "lost":
            mark_upload_job_integrity_lost(
                current,
                dispatch_result.reason or "Report LLM source is missing",
            )
            return False
        mark_upload_job_error(
            current,
            dispatch_result.reason or "Report LLM dispatch failed",
        )
        return False


def dispatch_reserved_video_import(
    job_id: str, task_id: str, queue: str | None = None
) -> str:
    """Route both initial and recovered deliveries through the same transport guard."""
    queue = queue or queue_for_job_kind(HeavyJobKind.VIDEO_UPLOAD_IMPORT)
    ensure_secure_transport_for_job_kind(HeavyJobKind.VIDEO_UPLOAD_IMPORT)
    return str(
        _video_upload_import_task_dispatcher()
        .apply_async(args=(job_id,), queue=queue, routing_key=queue, task_id=task_id)
        .id
    )


def process_upload_job(job_id: str) -> bool:
    upload_job_manager = UploadJob.objects
    job = upload_job_manager.select_related("source_center", "sensitive_meta").get(
        id=job_id
    )
    raise_if_upload_job_import_interrupted(job)
    if job.error_code == UploadJob.ErrorCode.IDENTITY_REVIEW_REQUIRED:
        return False
    if job.status in {UploadJob.Status.CANCEL_REQUESTED, UploadJob.Status.CANCELLED}:
        return False
    if job.status == UploadJob.Status.ANONYMIZED.value:
        return True

    if not job.file or not job.file.name:
        mark_upload_job_integrity_lost(job, "Upload job has no stored file")
        return False

    center = job.source_center
    if center is None:
        mark_upload_job_error(
            job,
            "Upload job has no resolved source center",
            error_code=UploadJob.ErrorCode.INVALID_CONFIGURATION.value,
        )
        return False

    if job.content_type in {"application/pdf", "text/plain"}:
        return _dispatch_uploaded_report(job)

    reserved_lease: UploadJobImportLease | None = None
    try:
        queue = queue_for_job_kind(HeavyJobKind.VIDEO_UPLOAD_IMPORT)
        task_id = uuid.uuid4().hex
        reserved_job, reserved_lease, should_dispatch = (
            _reserve_video_upload_import_handoff(
                upload_job_id=str(job.id),
                queue=queue,
                task_id=task_id,
            )
        )
        if not should_dispatch:
            return reserved_job.status in {
                UploadJob.Status.PROCESSING,
                UploadJob.Status.ANONYMIZED,
            }
        dispatched_id = dispatch_reserved_video_import(str(job.id), task_id, queue)
        if dispatched_id != task_id:
            if reserved_lease is None:
                raise RuntimeError(
                    "Video import dispatch lost its ownership lease before "
                    "recording the broker task identifier."
                )
            with locked_upload_job_import_lease(reserved_lease) as owned_job:
                _update_upload_provenance(
                    owned_job,
                    video_import_task_id=dispatched_id,
                )
                owned_job.save(update_fields=["processing_provenance", "updated_at"])
        return True
    except UploadJobImportInterrupted:
        raise
    except Exception as exc:
        logger.exception("Video upload import handoff failed for %s: %s", job_id, exc)
        if reserved_lease is not None:
            try:
                with locked_upload_job_import_lease(reserved_lease) as owned_job:
                    if _is_celery_broker_connection_error(exc):
                        schedule_dispatch_retry(
                            owned_job,
                            technical_detail=f"Failed to start video import: {exc}",
                        )
                    else:
                        mark_upload_job_error(
                            owned_job,
                            f"Failed to start video import: {exc}",
                            error_code=UploadJob.ErrorCode.INVALID_CONFIGURATION.value,
                        )
                release_upload_job_import_lease(reserved_lease)
            except UploadJobImportLeaseLost:
                logger.warning(
                    "Video upload dispatch lease was already fenced: job=%s",
                    job_id,
                )
        elif _is_celery_broker_connection_error(exc):
            schedule_dispatch_retry(
                job,
                technical_detail=f"Failed to start video import: {exc}",
            )
        else:
            mark_upload_job_error(
                job,
                f"Failed to start video import: {exc}",
                error_code=UploadJob.ErrorCode.INVALID_CONFIGURATION.value,
            )
        return False


@dataclass
class _VideoUploadImportAttempt:
    job_id: str
    job: UploadJob
    lease: UploadJobImportLease
    owner: str
    source_materialized: bool = False


def _acquire_video_upload_import_lease(
    *,
    job: UploadJob,
    job_id: str,
    owner: str,
    reservation_owner: str | None = None,
    retry_on_busy: bool = False,
) -> UploadJobImportLease | None:
    try:
        return acquire_upload_job_import_lease(
            upload_job_id=str(job.pk),
            owner=owner,
            reservation_owner=reservation_owner,
        )
    except UploadJobImportLeaseBusy:
        logger.info("Video upload job already has a live owner: job=%s", job_id)
        if retry_on_busy:
            raise
        return None


def _validate_fenced_video_upload_source(
    lease: UploadJobImportLease,
) -> tuple[UploadJob, Center] | None:
    with locked_upload_job_import_lease(lease) as owned_job:
        if not owned_job.file or not owned_job.file.name:
            mark_upload_job_integrity_lost(
                owned_job,
                "Upload job has no stored file",
            )
            return None
        if owned_job.source_center is None:
            mark_upload_job_error(
                owned_job,
                "Upload job has no resolved source center",
                error_code=UploadJob.ErrorCode.INVALID_CONFIGURATION.value,
            )
            return None
        return owned_job, owned_job.source_center


def _mark_fenced_video_upload_processing(
    lease: UploadJobImportLease,
) -> tuple[UploadJob, UploadProvenance]:
    with locked_upload_job_import_lease(lease) as owned_job:
        mark_upload_job_processing(owned_job)
        stored_upload_path = owned_job.file.name or ""
        provenance = _update_upload_provenance(
            owned_job,
            stored_upload_path=stored_upload_path,
            video_import_fencing_epoch=lease.fencing_epoch,
        )
        provenance.setdefault("stored_upload_path", stored_upload_path)
        owned_job.save(update_fields=["processing_provenance", "updated_at"])
        return owned_job, provenance


def _required_video_upload_processor_name(
    provenance: UploadProvenance,
) -> str:
    processor_name = provenance.get("processor_name") or _default_processor_name()
    if not processor_name:
        raise ObjectDoesNotExist("No default EndoscopyProcessor is configured")
    return processor_name


def _import_fenced_video_upload(
    *,
    attempt: _VideoUploadImportAttempt,
    heartbeat: UploadJobImportLeaseHeartbeat,
    file_path: Path,
    center: Center,
    provenance: UploadProvenance,
) -> VideoFile | None:
    """Adapt the wrapper-owned heartbeat into the video service capability."""
    processor_name = _required_video_upload_processor_name(provenance)
    from endoreg_db.services.imports.execution import ImportExecutionFence
    from endoreg_db.services.video_files.direct_import import VideoImportService

    try:
        return VideoImportService().import_and_anonymize_fenced(
            file_path=file_path,
            center_name=center.name,
            center_key=center.center_key,
            processor_name=processor_name,
            retry=False,
            execution_fence=ImportExecutionFence(
                attempt_id=uuid.uuid5(uuid.NAMESPACE_URL, attempt.owner).hex,
                guard=heartbeat.guard,
                mutation_guard=heartbeat.mutation_guard,
            ),
        )
    except (IntegrityError, InsufficientStorageError):
        raise
    except Exception:
        heartbeat.guard()
        raise


def _complete_fenced_video_upload(
    *,
    lease: UploadJobImportLease,
    sensitive_meta: SensitiveMeta | None,
) -> UploadJob:
    with locked_upload_job_import_lease(lease) as owned_job:
        mark_upload_job_completed(owned_job, sensitive_meta=sensitive_meta)
        return owned_job


def _dispatch_video_upload_prediction(
    *,
    job_id: str,
    video: VideoFile | None,
    provenance: UploadProvenance,
    lease: UploadJobImportLease,
) -> None:
    prediction_model_name = provenance.get("prediction_model_name")
    if not prediction_model_name:
        return
    if not isinstance(video, VideoFile):
        raise RuntimeError("Required upload prediction has no imported video.")
    from endoreg_db.services.video_files.temporal_inference import (
        dispatch_video_temporal_inference,
    )

    with locked_upload_job_import_lease(lease) as owned_job:
        current_provenance = _upload_provenance(owned_job.processing_provenance)
        model_meta_id = current_provenance.get("prediction_model_meta_id")
        if model_meta_id is None:
            ai_model = AiModel.objects.get(name=str(prediction_model_name))
            model_meta_id = ai_model.get_latest_version().pk
            _update_upload_provenance(owned_job, prediction_model_meta_id=model_meta_id)
            owned_job.save(update_fields=["processing_provenance", "updated_at"])
    prediction_dispatch = dispatch_video_temporal_inference(
        video_id=video.pk,
        model_meta_id=model_meta_id,
        replace_prediction_segments=True,
        delete_frames_after=True,
        upload_job_id=job_id,
    )
    if prediction_dispatch.status not in {"queued", "already_queued", "completed"}:
        raise RuntimeError(
            f"Required upload prediction handoff failed: {prediction_dispatch.status}"
        )
    with locked_upload_job_import_lease(lease) as owned_job:
        _update_upload_provenance(
            owned_job,
            prediction_task_id=prediction_dispatch.task_id,
            prediction_history_id=prediction_dispatch.history_id,
            prediction_queue=prediction_dispatch.queue,
        )
        owned_job.save(update_fields=["processing_provenance", "updated_at"])


def _execute_video_upload_import_attempt(
    attempt: _VideoUploadImportAttempt,
) -> bool:
    """Own the heartbeat lifecycle around one persisted UploadJob attempt.

    The heartbeat context renews the database lease in the background. The
    service receives only ``heartbeat.guard`` and cannot renew or extend its
    own authority.
    """
    validated_source = _validate_fenced_video_upload_source(attempt.lease)
    if validated_source is None:
        release_upload_job_import_lease(attempt.lease)
        return False
    attempt.job, center = validated_source

    with UploadJobImportLeaseHeartbeat(attempt.lease) as heartbeat:
        attempt.job, provenance = _mark_fenced_video_upload_processing(heartbeat.lease)
        with (
            track_upload_job_files(attempt.job, guard=heartbeat.guard),
            _ensure_upload_job_local_file(
                attempt.job,
                lease=heartbeat.lease,
            ) as file_path,
        ):
            attempt.source_materialized = True
            video = _import_fenced_video_upload(
                attempt=attempt,
                heartbeat=heartbeat,
                file_path=file_path,
                center=center,
                provenance=provenance,
            )
            sensitive_meta = (
                video.sensitive_meta if isinstance(video, VideoFile) else None
            )
            if isinstance(video, VideoFile):
                record_media_files(attempt.job, video)

        heartbeat.guard()
        _dispatch_video_upload_prediction(
            job_id=attempt.job_id,
            video=video,
            provenance=provenance,
            lease=heartbeat.lease,
        )
        attempt.job = _complete_fenced_video_upload(
            lease=heartbeat.lease,
            sensitive_meta=sensitive_meta,
        )
    release_upload_job_import_lease(attempt.lease)
    cleanup_upload_job_source(attempt.job)
    return True


def _mutate_fenced_failed_video_upload(
    *,
    attempt: _VideoUploadImportAttempt,
    mutation: Callable[[UploadJob], object],
    fenced_message: str,
) -> None:
    try:
        with locked_upload_job_import_lease(attempt.lease) as owned_job:
            mutation(owned_job)
        release_upload_job_import_lease(attempt.lease)
    except UploadJobImportLeaseLost:
        logger.exception(fenced_message, attempt.job_id)


def _schedule_video_upload_storage_retry(
    attempt: _VideoUploadImportAttempt,
    exc: InsufficientStorageError,
) -> None:
    logger.warning(
        "Video upload job %s is waiting for pipeline storage: %s",
        attempt.job_id,
        exc,
    )
    _mutate_fenced_failed_video_upload(
        attempt=attempt,
        mutation=lambda owned_job: schedule_storage_retry(
            owned_job,
            technical_detail=str(exc),
        ),
        fenced_message="Storage-retry worker was fenced: job=%s",
    )


def _mark_duplicate_video_upload(
    attempt: _VideoUploadImportAttempt,
    exc: IntegrityError,
) -> None:
    logger.warning("Duplicate upload content rejected for job %s", attempt.job_id)
    _mutate_fenced_failed_video_upload(
        attempt=attempt,
        mutation=lambda owned_job: mark_upload_job_error(
            owned_job,
            str(exc),
            error_code=UploadJob.ErrorCode.DUPLICATE_CONTENT.value,
        ),
        fenced_message="Duplicate-content worker was fenced: job=%s",
    )


def _schedule_video_upload_processing_retry(
    attempt: _VideoUploadImportAttempt,
    exc: BaseException,
) -> None:
    logger.exception(
        "Upload job processing failed for %s: %s",
        attempt.job_id,
        exc,
    )
    _mutate_fenced_failed_video_upload(
        attempt=attempt,
        mutation=lambda owned_job: schedule_processing_retry(
            owned_job,
            technical_detail=str(exc),
        ),
        fenced_message="Failed worker was fenced: job=%s",
    )


def _mark_video_upload_source_lost(
    attempt: _VideoUploadImportAttempt,
    exc: OSError,
) -> None:
    error_detail = f"Upload source could not be materialized from storage. {exc}"
    logger.exception(
        "Upload job source missing for %s: %s",
        attempt.job_id,
        exc,
    )
    _mutate_fenced_failed_video_upload(
        attempt=attempt,
        mutation=lambda owned_job: mark_upload_job_integrity_lost(
            owned_job,
            error_detail,
        ),
        fenced_message="Missing-source worker was fenced: job=%s",
    )


def _handle_video_upload_os_error(
    attempt: _VideoUploadImportAttempt,
    exc: OSError,
) -> None:
    if attempt.source_materialized:
        _schedule_video_upload_processing_retry(attempt, exc)
        return
    _mark_video_upload_source_lost(attempt, exc)


def _handle_video_upload_import_failure(
    attempt: _VideoUploadImportAttempt,
    exc: Exception,
) -> bool:
    from endoreg_db.services.hub.upload_job_cancellation import (
        UploadJobCancellationCleanupFailed,
        UploadJobImportCancelled,
        finalize_upload_job_cancellation,
    )

    if isinstance(exc, UploadJobCancellationCleanupFailed):
        # Preserve the pending intent, lease evidence and source for explicit review.
        raise exc
    if isinstance(exc, UploadJobImportCancelled):
        finalize_upload_job_cancellation(attempt.lease)
        return False
    if database_recovery_reason(exc) is not None:
        # Keep the source and lease intact. Celery redelivers after repair and
        # must reacquire an expired lease rather than stealing a live epoch.
        raise exc
    if isinstance(exc, UploadJobImportLeaseLost):
        logger.exception(
            "Stale video upload worker fenced for %s: %s",
            attempt.job_id,
            exc,
        )
        return False
    if isinstance(exc, InsufficientStorageError):
        _schedule_video_upload_storage_retry(attempt, exc)
        return False
    if isinstance(exc, IntegrityError):
        cause = exc.__cause__
        if getattr(cause, "sqlstate", None) == "23505":
            _mark_duplicate_video_upload(attempt, exc)
        else:
            _schedule_video_upload_processing_retry(attempt, exc)
        return False
    if isinstance(exc, OSError):
        _handle_video_upload_os_error(attempt, exc)
        return False
    _schedule_video_upload_processing_retry(attempt, exc)
    return False


def run_video_upload_import_job(
    job_id: str,
    *,
    lease_owner: str | None = None,
    retry_on_busy: bool = False,
) -> bool:
    reservation_owner = (
        f"queued-task:{lease_owner.strip()}" if lease_owner is not None else None
    )
    owner = f"execution-{uuid.uuid4().hex}"
    # Completion and lease acquisition share the same row lock. A redelivery
    # must not revive a job completed between an unlocked read and acquisition.
    with transaction.atomic():
        job = UploadJob.objects.select_for_update().get(id=job_id)
        if job.status in {
            UploadJob.Status.CANCEL_REQUESTED,
            UploadJob.Status.CANCELLED,
        }:
            return False
        if job.status == UploadJob.Status.ANONYMIZED.value:
            integrity = check_upload_job_import_completion(job)
            if not integrity.ok:
                mark_upload_job_integrity_lost(
                    job,
                    integrity.reason,
                    error_code=UploadJob.ErrorCode.MEDIA_INTEGRITY_FAILED.value,
                )
                return False
            return True
        lease = _acquire_video_upload_import_lease(
            job=job,
            job_id=job_id,
            owner=owner,
            reservation_owner=reservation_owner,
            retry_on_busy=retry_on_busy,
        )
    if lease is None:
        return False

    attempt = _VideoUploadImportAttempt(
        job_id=job_id,
        job=job,
        lease=lease,
        owner=owner,
    )
    try:
        return _execute_video_upload_import_attempt(attempt)
    except Exception as exc:
        return _handle_video_upload_import_failure(attempt, exc)


# Compatibility alias for lx-annotate tests importing the former private name.
_run_video_upload_import_job = run_video_upload_import_job


_WATCHER_REVIEW_CODES = {
    UploadJob.ErrorCode.IMPORT_INTERRUPTED,
    UploadJob.ErrorCode.IDENTITY_REVIEW_REQUIRED,
}


def _run_watcher_upload_job_inline(
    *,
    upload_job: UploadJob,
    watched_path: Path,
    normalized_type: str,
    source_center: Center,
    processor_name: str | None = None,
) -> UploadJob:
    upload_job.refresh_from_db()
    if upload_job.source_center != source_center:
        raise ValueError("Watcher handoff center differs from persisted upload")
    if upload_job.error_code in _WATCHER_REVIEW_CODES:
        return upload_job
    if upload_job.status in {
        UploadJob.Status.CANCEL_REQUESTED,
        UploadJob.Status.CANCELLED,
    }:
        return upload_job
    _mark_watcher_upload_job_processing(
        upload_job=upload_job, watched_path=watched_path
    )
    _update_upload_provenance(
        upload_job,
        processing_handoff="inline",
        watcher_processing_path=str(watched_path),
    )
    upload_job.save(
        update_fields=[
            "processing_provenance",
            "updated_at",
        ]
    )

    if normalized_type == "report":
        from endoreg_db.services.jobs.report_llm_jobs import dispatch_report_llm_import

        result = dispatch_report_llm_import(
            upload_job_id=str(upload_job.pk),
            resume_existing=True,
            execute_inline=True,
        )
        upload_job.refresh_from_db()
        if result.status != "completed" or not upload_job.is_successful:
            raise RuntimeError("Fenced inline watcher report import did not complete")
        remove_verified_watcher_source(
            watched_path, expected_hash=upload_job.content_hash
        )
        return upload_job
    elif normalized_type == "video":
        if not processor_name:
            raise ObjectDoesNotExist("No default EndoscopyProcessor is configured")
        _update_upload_provenance(upload_job, processor_name=processor_name)
        upload_job.save(update_fields=["processing_provenance", "updated_at"])
        if not run_video_upload_import_job(str(upload_job.pk)):
            raise RuntimeError("Fenced inline watcher video import failed")
        upload_job.refresh_from_db()
        if not upload_job.is_successful:
            raise RuntimeError("Fenced inline watcher video import did not complete")
        remove_verified_watcher_source(
            watched_path, expected_hash=upload_job.content_hash
        )
        return upload_job
    else:
        raise ValueError(f"Unsupported watcher file type: {normalized_type}")


def start_upload_job_processing(
    *,
    upload_job: UploadJob,
    task_dispatcher: CeleryTaskDispatcher | DelayTaskDispatcher | None = None,
) -> str:
    provenance = _normalized_upload_provenance(
        ingest_mode=upload_job.ingest_mode,
        source_system=upload_job.source_system or "api",
        content_hash=upload_job.content_hash,
        source_center=upload_job.source_center,
        storage_class=upload_job.storage_class,
        storage_tier=upload_job.storage_tier,
        retention_policy=upload_job.retention_policy,
        processing_provenance=cast(
            UploadProvenance | None,
            upload_job.processing_provenance,
        ),
    )
    upload_job.processing_provenance = cast(JsonObject, provenance)
    handoff_mode = "celery" if task_dispatcher is not None else "inline"

    try:
        if task_dispatcher is not None:
            queue = queue_for_job_kind(HeavyJobKind.PIPELINE_INGEST)
            ensure_secure_transport_for_job_kind(HeavyJobKind.PIPELINE_INGEST)
            apply_async = getattr(task_dispatcher, "apply_async", None)
            if callable(apply_async):
                apply_async(
                    args=(str(upload_job.id),),
                    queue=queue,
                    routing_key=queue,
                )
            else:
                delay = getattr(task_dispatcher, "delay", None)
                if not callable(delay):
                    raise TypeError(
                        "Task dispatcher must provide apply_async or delay."
                    )
                delay(str(upload_job.id))
        else:
            processed = process_upload_job(str(upload_job.id))
            if not processed:
                refreshed_job = UploadJob.objects.filter(id=upload_job.id).first()
                error_detail = (
                    getattr(refreshed_job, "error_detail", "") if refreshed_job else ""
                )
                raise RuntimeError(error_detail or "Upload job processing failed")
    except Exception as exc:
        logger.exception(
            "Upload job processing handoff failed for %s: %s",
            upload_job.id,
            exc,
        )
        upload_job.refresh_from_db()
        if upload_job.error_code == UploadJob.ErrorCode.IDENTITY_REVIEW_REQUIRED:
            raise
        if upload_job.status in {
            UploadJob.Status.CANCEL_REQUESTED,
            UploadJob.Status.CANCELLED,
        }:
            raise
        if upload_job.status != UploadJob.Status.RETRYING.value:
            if _is_celery_broker_connection_error(exc):
                schedule_dispatch_retry(
                    upload_job,
                    technical_detail=f"Failed to start processing: {exc}",
                )
            else:
                mark_upload_job_error(
                    upload_job,
                    f"Failed to start processing: {exc}",
                    error_code=UploadJob.ErrorCode.INVALID_CONFIGURATION.value,
                )
        raise

    if provenance.get("processing_handoff") != handoff_mode:
        _update_upload_provenance(upload_job, processing_handoff=handoff_mode)
        upload_job.save(update_fields=["processing_provenance", "updated_at"])

    return handoff_mode


def process_watcher_file(
    *,
    file_path: Path | str,
    file_type: str,
    center: Center | None = None,
    processor_name: str | None = None,
    prediction_model_name: str | None = None,
    source_system: str = "watcher",
) -> UploadJob:
    watched_path = Path(file_path)
    if not watched_path.exists():
        raise FileNotFoundError(
            f"Watcher file not found; {watcher_path_reference_text(watched_path)}"
        )
    if local_study_server_mode_enabled():
        raise ValueError(
            "Raw watcher ingestion is disabled for local_study_server; "
            "use preanonymized_import with a validated sidecar."
        )

    _opportunistic_reap_watcher_sources()

    source_center = center or resolve_default_center()
    if source_center is None:
        raise ObjectDoesNotExist("No center is configured for watcher ingestion")
    emit_hub_audit_event(
        "hub.center_resolved",
        source_system=source_system,
        request_user=None,
        hub_mode=hub_mode_enabled(),
        declared_center_key=source_center.center_key if center is not None else None,
        declared_center_name=source_center.name if center is not None else None,
        resolved_center_key=source_center.center_key,
        allowed_center_id=None,
    )

    normalized_type, content_type = _watcher_file_contract(file_type, watched_path)
    settled_stat = _wait_for_watcher_file_ready(watched_path)
    upload_job, created = create_or_reuse_watcher_upload_job(
        file_path=watched_path,
        content_type=content_type,
        source_center=source_center,
        source_system=source_system,
        storage_tier=UploadJob.StorageTier.UPLOAD_WATCHER,
        retention_policy=UploadJob.RetentionPolicy.DELETE_AFTER_SUCCESS,
        processing_provenance={
            "file_type": normalized_type,
            "prediction_model_name": prediction_model_name,
        },
        settled_stat=settled_stat,
    )
    reused_job = _reuse_watcher_upload_job(
        upload_job=upload_job,
        created=created,
        watched_path=watched_path,
    )
    if reused_job is not None:
        return reused_job
    _mark_watcher_upload_job_processing(
        upload_job=upload_job,
        watched_path=watched_path,
    )
    effective_processor_name = processor_name
    if normalized_type == "video" and not effective_processor_name:
        effective_processor_name = _default_processor_name()

    try:
        _prepare_watcher_video_dispatch(
            upload_job=upload_job,
            watched_path=watched_path,
            normalized_type=normalized_type,
            effective_processor_name=effective_processor_name,
        )
        start_upload_job_processing(
            upload_job=upload_job,
            task_dispatcher=_upload_job_task_dispatcher(),
        )
        remove_verified_watcher_source(
            watched_path, expected_hash=upload_job.content_hash
        )
        return upload_job
    except Exception as exc:
        recovered_job = _handle_watcher_handoff_failure(
            upload_job=upload_job,
            watched_path=watched_path,
            normalized_type=normalized_type,
            source_center=source_center,
            effective_processor_name=effective_processor_name,
            exc=exc,
        )
        if recovered_job is not None:
            return recovered_job
        raise


def _watcher_file_contract(file_type: str, watched_path: Path) -> tuple[str, str]:
    normalized_type = file_type.strip().lower()
    if normalized_type == "report":
        if watched_path.suffix.lower() == ".pdf":
            return normalized_type, "application/pdf"
        if watched_path.suffix.lower() == ".txt":
            return normalized_type, "text/plain"
        raise ValueError(f"Unsupported watcher report suffix: {watched_path.suffix}")
    if normalized_type == "video":
        return normalized_type, "video/mp4"
    raise ValueError(f"Unsupported watcher file type: {file_type}")


def _reuse_watcher_upload_job(
    *,
    upload_job: UploadJob,
    created: bool,
    watched_path: Path,
    sidecar_path: Path | None = None,
    sidecar_hash: str | None = None,
) -> UploadJob | None:
    upload_job.refresh_from_db()
    if upload_job.error_code in _WATCHER_REVIEW_CODES:
        return upload_job
    if upload_job.status in {
        UploadJob.Status.CANCEL_REQUESTED,
        UploadJob.Status.CANCELLED,
    }:
        return upload_job
    if not created or (
        upload_job.is_complete and _upload_job_has_usable_media(upload_job)
    ):
        if upload_job.is_successful:
            if not _upload_job_has_usable_media(upload_job):
                raise WatcherFileNotReadyError(
                    "Completed upload has no verified media; incoming source retained"
                )
        else:
            try:
                retained_hash = get_file_hash(upload_job.file)
            except (OSError, ValueError) as exc:
                raise WatcherFileNotReadyError(
                    "Active upload has no readable source; incoming source retained"
                ) from exc
            if retained_hash != upload_job.content_hash:
                raise WatcherFileNotReadyError(
                    "Active upload source hash mismatch; incoming source retained"
                )
        removed = remove_verified_watcher_source(
            watched_path, expected_hash=upload_job.content_hash
        )
        if removed and sidecar_path is not None and sidecar_hash is not None:
            remove_verified_watcher_source(sidecar_path, expected_hash=sidecar_hash)
        return upload_job
    if not upload_job.is_complete:
        return None

    mark_upload_job_integrity_lost(
        upload_job,
        "Upload job marked complete but no usable media artifact was found. Forcing re-ingest.",
    )
    return None


def _mark_watcher_upload_job_processing(
    *,
    upload_job: UploadJob,
    watched_path: Path,
) -> None:
    from endoreg_db.services.hub.upload_job_cancellation import (
        raise_if_upload_job_cancellation_requested,
    )

    with transaction.atomic():
        owned_job = UploadJob.objects.select_for_update().get(pk=upload_job.pk)
        raise_if_upload_job_cancellation_requested(owned_job)
        mark_upload_job_processing(owned_job)
        _ = _update_upload_provenance(
            owned_job, watcher_processing_path=str(watched_path)
        )
        owned_job.save(update_fields=["processing_provenance", "updated_at"])
    upload_job.refresh_from_db()


def _prepare_watcher_video_dispatch(
    *,
    upload_job: UploadJob,
    watched_path: Path,
    normalized_type: str,
    effective_processor_name: str | None,
) -> None:
    if normalized_type != "video":
        return
    if not effective_processor_name:
        raise ObjectDoesNotExist("No default EndoscopyProcessor is configured")
    _ = _update_upload_provenance(
        upload_job,
        watcher_processing_path=str(watched_path),
        processor_name=effective_processor_name,
    )
    upload_job.save(update_fields=["processing_provenance", "updated_at"])


def _handle_watcher_handoff_failure(
    *,
    upload_job: UploadJob,
    watched_path: Path,
    normalized_type: str,
    source_center: Center,
    effective_processor_name: str | None,
    exc: Exception,
) -> UploadJob | None:
    technical_error = exc
    broker_error = _is_celery_broker_connection_error(exc)
    inline_fallback_enabled = bool(
        getattr(settings, "WATCHER_CELERY_INLINE_FALLBACK_ENABLED", False)
    )
    if broker_error and inline_fallback_enabled:
        emit_structured_event(
            logger,
            "watcher.celery_handoff_failed_inline",
            level=logging.WARNING,
            file=path_reference(watched_path),
            error=safe_log_value(exc, key="error"),
        )
        try:
            return _run_watcher_upload_job_inline(
                upload_job=upload_job,
                watched_path=watched_path,
                normalized_type=normalized_type,
                source_center=source_center,
                processor_name=(
                    effective_processor_name if normalized_type == "video" else None
                ),
            )
        except Exception as inline_exc:
            technical_error = inline_exc
    elif broker_error:
        emit_structured_event(
            logger,
            "watcher.celery_handoff_failed",
            level=logging.WARNING,
            file=path_reference(watched_path),
            inline_fallback_enabled=False,
            error=safe_log_value(exc, key="error"),
        )

    emit_structured_event(
        logger,
        "watcher.processing_handoff_failed",
        level=logging.ERROR,
        file=path_reference(watched_path),
        error=safe_log_value(technical_error, key="error"),
    )
    upload_job.refresh_from_db()
    if upload_job.error_code in _WATCHER_REVIEW_CODES:
        return upload_job
    if upload_job.status in {
        UploadJob.Status.CANCEL_REQUESTED,
        UploadJob.Status.CANCELLED,
    }:
        return upload_job
    if upload_job.status == UploadJob.Status.RETRYING.value:
        remove_verified_watcher_source(
            watched_path, expected_hash=upload_job.content_hash
        )
        return upload_job
    schedule_processing_retry(upload_job, technical_detail=str(technical_error))
    remove_verified_watcher_source(watched_path, expected_hash=upload_job.content_hash)
    return None


@dataclass(frozen=True)
class _PreanonymizedWatcherContext:
    media_hash: str
    normalized_type: str
    content_type: str
    source_center: Center
    metadata_payload: PreanonymizedIngestPayload | None
    sidecar_path: Path
    sidecar_hash: str | None = None


def _preanonymized_file_contract(watched_path: Path) -> tuple[str, str]:
    contracts = {
        ".pdf": ("report", "application/pdf"),
        ".mp4": ("video", "video/mp4"),
        ".txt": ("report", "export/txt"),
    }
    try:
        return contracts[watched_path.suffix.lower()]
    except KeyError as exc:
        raise ValueError(
            f"Unsupported preanonymized watcher file suffix: {watched_path.suffix}"
        ) from exc


def _resolve_strict_preanonymized_center(
    *,
    payload: PreanonymizedIngestPayload,
    watcher_center: Center | None,
) -> Center:
    source_center, center_error = resolve_declared_upload_center(
        center_key=payload.center_key,
        center_name=None,
    )
    if center_error:
        raise ValueError(center_error)
    if source_center is None:
        raise ObjectDoesNotExist(
            "No center is configured for preanonymized watcher ingestion"
        )
    if watcher_center is not None and watcher_center.pk != source_center.pk:
        raise ValueError("Declared sidecar center_key does not match watcher center")
    return source_center


def _resolve_optional_preanonymized_center(
    *,
    payload: PreanonymizedIngestPayload | None,
    watcher_center: Center | None,
) -> Center:
    declared_center = _resolve_sidecar_center(payload)
    source_center = _watcher_center_or_default(
        watcher_center=watcher_center,
        declared_center=declared_center,
    )
    if source_center is None:
        raise ObjectDoesNotExist("No center is configured for watcher ingestion")
    return source_center


def _resolve_sidecar_center(
    payload: PreanonymizedIngestPayload | None,
) -> Center | None:
    if payload is None:
        return None
    declared_center, center_error = resolve_declared_upload_center(
        center_key=payload.center_key,
        center_name=payload.center_name,
    )
    if center_error:
        raise ValueError(center_error)
    return declared_center


def _watcher_center_or_default(
    *,
    watcher_center: Center | None,
    declared_center: Center | None,
) -> Center | None:
    if watcher_center is not None:
        return watcher_center
    if declared_center is not None:
        return declared_center
    return resolve_default_center()


def _load_preanonymized_watcher_context(
    *,
    watched_path: Path,
    media_hash: str,
    center: Center | None,
) -> _PreanonymizedWatcherContext:
    normalized_type, content_type = _preanonymized_file_contract(watched_path)
    strict_local = local_study_server_mode_enabled()
    sidecar_hashes = {
        candidate: get_file_hash(candidate)
        for suffix in _PREANONYMIZED_SIDECAR_FORMATS
        if (candidate := watched_path.with_suffix(suffix)).exists()
    }
    metadata_payload, loaded_sidecar_path = _load_preanonymized_sidecar(
        watched_path,
        strict=strict_local,
    )
    sidecar_path = loaded_sidecar_path or watched_path.with_suffix(".json")
    sidecar_hash = sidecar_hashes.get(sidecar_path)
    if loaded_sidecar_path is not None and (
        sidecar_hash is None or get_file_hash(sidecar_path) != sidecar_hash
    ):
        raise WatcherFileNotReadyError("Preanonymized sidecar changed while loading")
    if strict_local:
        assert metadata_payload is not None
        _validate_local_preanonymized_drop_path(watched_path)
        if (metadata_payload.file_sha256 or "").strip().lower() != media_hash:
            raise ValueError(
                "Preanonymized sidecar file_sha256 does not match media file"
            )
        source_center = _resolve_strict_preanonymized_center(
            payload=metadata_payload,
            watcher_center=center,
        )
    else:
        source_center = _resolve_optional_preanonymized_center(
            payload=metadata_payload,
            watcher_center=center,
        )
    return _PreanonymizedWatcherContext(
        media_hash=media_hash,
        normalized_type=normalized_type,
        content_type=content_type,
        source_center=source_center,
        metadata_payload=metadata_payload,
        sidecar_path=sidecar_path,
        sidecar_hash=sidecar_hash,
    )


def _prepare_preanonymized_watcher_context(
    *,
    watched_path: Path,
    settled_stat: os.stat_result,
    center: Center | None,
    source_system: str,
) -> _PreanonymizedWatcherContext:
    sidecar_path = next(
        (
            candidate
            for suffix in (".json", ".yaml", ".yml")
            if (candidate := watched_path.with_suffix(suffix)).exists()
        ),
        watched_path.with_suffix(".json"),
    )
    media_hash = get_file_hash(watched_path)
    _assert_watcher_file_unchanged(
        file_path=watched_path,
        expected_stat=settled_stat,
        current_stat=watcher_file_stat(watched_path),
        stage="pre_sidecar_validation",
    )
    sidecar_hash: str | None = None
    if sidecar_path.exists():
        sidecar_stat = watcher_file_stat(sidecar_path)
        sidecar_hash = get_file_hash(sidecar_path)
        _assert_watcher_file_unchanged(
            file_path=sidecar_path,
            expected_stat=sidecar_stat,
            current_stat=watcher_file_stat(sidecar_path),
            stage="pre_sidecar_validation",
        )
    try:
        return _load_preanonymized_watcher_context(
            watched_path=watched_path,
            media_hash=media_hash,
            center=center,
        )
    except WatcherFileNotReadyError:
        raise
    except Exception as exc:
        _quarantine_preanonymized_drop(
            media_path=watched_path,
            sidecar_path=sidecar_path,
            media_hash=media_hash,
            sidecar_hash=sidecar_hash,
        )
        emit_hub_audit_event(
            "hub.preanonymized_drop_rejected",
            source_system=source_system,
            request_user=None,
            hub_mode=hub_mode_enabled(),
            watched_path=str(watched_path),
            sidecar_path=str(sidecar_path),
            reason=str(exc),
        )
        raise


def _finalize_preanonymized_watcher_media(
    *,
    context: _PreanonymizedWatcherContext,
    watched_path: Path,
    upload_job: UploadJob,
    processor_name: str | None,
) -> SensitiveMeta | None:
    with ensure_local_file(upload_job.file, suffix=watched_path.suffix) as source_path:
        return _finalize_preanonymized_stored_media(
            context=context,
            source_path=source_path,
            upload_job=upload_job,
            processor_name=processor_name,
        )


def _finalize_preanonymized_stored_media(
    *,
    context: _PreanonymizedWatcherContext,
    source_path: Path,
    upload_job: UploadJob,
    processor_name: str | None,
) -> SensitiveMeta | None:
    if context.normalized_type == "report":
        report = _finalize_preanonymized_report(
            source_path=source_path,
            center=context.source_center,
            payload=context.metadata_payload,
            delete_source=False,
            expected_source_hash=upload_job.content_hash,
        )
        record_media_files(upload_job, report)
        return report.sensitive_meta

    video = _finalize_preanonymized_video(
        source_path=source_path,
        center=context.source_center,
        processor_name=processor_name,
        payload=context.metadata_payload,
        delete_source=False,
        expected_source_hash=upload_job.content_hash,
        original_file_name=upload_job.original_filename,
    )
    record_media_files(upload_job, video)
    _update_upload_provenance(
        upload_job,
        watcher_processing_path=str(source_path),
        processor_name=processor_name or _default_processor_name(),
    )
    return video.sensitive_meta


def _complete_preanonymized_watcher_job(
    *,
    upload_job: UploadJob,
    sensitive_meta: SensitiveMeta | None,
    context: _PreanonymizedWatcherContext,
    watched_path: Path,
    source_system: str,
) -> UploadJob:
    upload_job.save(update_fields=["processing_provenance", "updated_at"])
    mark_upload_job_completed(upload_job, sensitive_meta=sensitive_meta)
    if remove_verified_watcher_source(
        watched_path, expected_hash=upload_job.content_hash
    ):
        if context.sidecar_hash is not None:
            remove_verified_watcher_source(
                context.sidecar_path, expected_hash=context.sidecar_hash
            )
    cleanup_upload_job_source(upload_job)
    emit_hub_audit_event(
        "hub.preanonymized_drop_accepted",
        upload_job_id=str(upload_job.id),
        source_system=source_system,
        request_user=None,
        center_key=context.source_center.center_key,
        watched_path=str(watched_path),
        sidecar_path=str(context.sidecar_path),
        content_hash=upload_job.content_hash,
    )
    return upload_job


def _quarantine_failed_preanonymized_media(
    *,
    upload_job: UploadJob,
    watched_path: Path,
) -> None:
    try:
        claimed_path = claim_verified_watcher_source(
            watched_path, expected_hash=upload_job.content_hash
        )
        if claimed_path is None:
            return
        quarantine_path = _quarantine_dir() / watched_path.name
        if quarantine_path.exists():
            quarantine_path = quarantine_path.with_name(
                f"{uuid.uuid4().hex}_{quarantine_path.name}"
            )
        atomic_move_file(source=claimed_path, destination=quarantine_path)
        _update_upload_provenance(upload_job, quarantined_path=str(quarantine_path))
        upload_job.save(update_fields=["processing_provenance"])
        emit_structured_event(
            logger,
            "watcher.quarantine_media_moved",
            level=logging.WARNING,
            source=path_reference(watched_path),
            destination=path_reference(quarantine_path),
        )
    except Exception as move_exc:
        emit_structured_event(
            logger,
            "watcher.quarantine_media_move_failed",
            level=logging.ERROR,
            source=path_reference(watched_path),
            error=safe_log_value(move_exc, key="error"),
        )


def _quarantine_failed_preanonymized_sidecar(
    *,
    upload_job: UploadJob,
    sidecar_path: Path,
    sidecar_hash: str | None,
) -> None:
    if sidecar_hash is None or not sidecar_path.exists():
        return
    try:
        claimed_path = claim_verified_watcher_source(
            sidecar_path, expected_hash=sidecar_hash
        )
        if claimed_path is None:
            return
        quarantine_sidecar_path = _quarantine_dir() / sidecar_path.name
        if quarantine_sidecar_path.exists():
            quarantine_sidecar_path = quarantine_sidecar_path.with_name(
                f"{uuid.uuid4().hex}_{quarantine_sidecar_path.name}"
            )
        atomic_move_file(
            source=claimed_path,
            destination=quarantine_sidecar_path,
        )
        _update_upload_provenance(
            upload_job,
            quarantined_sidecar_path=str(quarantine_sidecar_path),
        )
        upload_job.save(update_fields=["processing_provenance", "updated_at"])
        emit_structured_event(
            logger,
            "watcher.quarantine_sidecar_moved",
            level=logging.WARNING,
            source=path_reference(sidecar_path),
            destination=path_reference(quarantine_sidecar_path),
        )
    except Exception as move_exc:
        emit_structured_event(
            logger,
            "watcher.quarantine_sidecar_move_failed",
            level=logging.ERROR,
            source=path_reference(sidecar_path),
            error=safe_log_value(move_exc, key="error"),
        )


def _handle_preanonymized_watcher_failure(
    *,
    upload_job: UploadJob,
    context: _PreanonymizedWatcherContext,
    watched_path: Path,
    source_system: str,
    exc: Exception,
) -> None:
    emit_structured_event(
        logger,
        "watcher.preanonymized_processing_failed",
        level=logging.ERROR,
        file=path_reference(watched_path),
        error=safe_log_value(exc, key="error"),
    )
    mark_upload_job_error(upload_job, str(exc))
    emit_hub_audit_event(
        "hub.preanonymized_drop_rejected",
        upload_job_id=str(upload_job.id),
        source_system=source_system,
        request_user=None,
        center_key=context.source_center.center_key,
        watched_path=str(watched_path),
        sidecar_path=str(context.sidecar_path),
        reason=str(exc),
    )
    _quarantine_failed_preanonymized_media(
        upload_job=upload_job,
        watched_path=watched_path,
    )
    _quarantine_failed_preanonymized_sidecar(
        upload_job=upload_job,
        sidecar_path=context.sidecar_path,
        sidecar_hash=context.sidecar_hash,
    )
    _cleanup_persisted_watcher_source(upload_job)


def _settled_watcher_path(file_path: Path | str) -> tuple[Path, os.stat_result]:
    watched_path = Path(file_path)
    if not watched_path.exists():
        raise FileNotFoundError(
            f"Watcher file not found; {watcher_path_reference_text(watched_path)}"
        )
    return watched_path, _wait_for_watcher_file_ready(watched_path)


def _emit_preanonymized_center_resolved(
    *,
    context: _PreanonymizedWatcherContext,
    watcher_center: Center | None,
    source_system: str,
) -> None:
    explicitly_declared = watcher_center is not None
    emit_hub_audit_event(
        "hub.center_resolved",
        source_system=source_system,
        request_user=None,
        hub_mode=hub_mode_enabled(),
        declared_center_key=(
            context.source_center.center_key if explicitly_declared else None
        ),
        declared_center_name=(
            context.source_center.name if explicitly_declared else None
        ),
        resolved_center_key=context.source_center.center_key,
        allowed_center_id=None,
    )


def _preanonymized_processing_provenance(
    context: _PreanonymizedWatcherContext,
) -> UploadProvenance:
    sidecar_payload = (
        context.metadata_payload.model_dump(mode="json", exclude_none=True)
        if context.metadata_payload is not None
        else {}
    )
    return {
        "file_type": context.normalized_type,
        "ingest_variant": "preanonymized",
        "sidecar_path": str(context.sidecar_path),
        "sidecar_payload": sidecar_payload,
    }


def _create_preanonymized_upload_job(
    *,
    watched_path: Path,
    settled_stat: os.stat_result,
    context: _PreanonymizedWatcherContext,
    source_system: str,
) -> tuple[UploadJob, bool]:
    return create_or_reuse_watcher_upload_job(
        file_path=watched_path,
        content_type=context.content_type,
        source_center=context.source_center,
        source_system=source_system,
        storage_tier=UploadJob.StorageTier.UPLOAD_PREANONYMIZED,
        retention_policy=UploadJob.RetentionPolicy.DELETE_AFTER_SUCCESS,
        settled_stat=settled_stat,
        expected_content_hash=context.media_hash,
        processing_provenance=_preanonymized_processing_provenance(context),
    )


def process_preanonymized_watcher_file(
    *,
    file_path: Path | str,
    center: Center | None = None,
    processor_name: str | None = None,
    source_system: str = "watcher_preanonymized",
) -> UploadJob:
    watched_path, settled_stat = _settled_watcher_path(file_path)
    _opportunistic_reap_watcher_sources()
    context = _prepare_preanonymized_watcher_context(
        watched_path=watched_path,
        settled_stat=settled_stat,
        center=center,
        source_system=source_system,
    )

    _emit_preanonymized_center_resolved(
        context=context,
        watcher_center=center,
        source_system=source_system,
    )

    upload_job, created = _create_preanonymized_upload_job(
        watched_path=watched_path,
        settled_stat=settled_stat,
        context=context,
        source_system=source_system,
    )
    if not created and (
        _upload_provenance(upload_job.processing_provenance).get("sidecar_payload", {})
        != _preanonymized_processing_provenance(context).get("sidecar_payload", {})
    ):
        raise ValueError("Preanonymized replay has different sidecar metadata")
    reused_job = _reuse_watcher_upload_job(
        upload_job=upload_job,
        created=created,
        watched_path=watched_path,
        sidecar_path=context.sidecar_path,
        sidecar_hash=context.sidecar_hash,
    )
    if reused_job is not None:
        return reused_job

    _mark_watcher_upload_job_processing(
        upload_job=upload_job,
        watched_path=watched_path,
    )

    with track_upload_job_files(upload_job):
        try:
            sensitive_meta = _finalize_preanonymized_watcher_media(
                context=context,
                watched_path=watched_path,
                upload_job=upload_job,
                processor_name=processor_name,
            )
            return _complete_preanonymized_watcher_job(
                upload_job=upload_job,
                sensitive_meta=sensitive_meta,
                context=context,
                watched_path=watched_path,
                source_system=source_system,
            )
        except Exception as exc:
            _handle_preanonymized_watcher_failure(
                upload_job=upload_job,
                context=context,
                watched_path=watched_path,
                source_system=source_system,
                exc=exc,
            )
            raise
