from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Now

from endoreg_db.services.imports.lease import (
    ImportLeaseHeartbeat,
    database_now,
    owns_live_lease,
    lease_owner_present,
    LeaseVerdict,
    propose_lease_claim,
    lease_phase,
    heartbeat_interval,
)

from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.services.runtime.status_writers import set_upload_job_cleanup_status
from endoreg_db.services.hub.upload_job_state_machine import (
    admit_upload_job_recovery,
    retained_video_source_recovery_filter,
    upload_job_recovery_filter,
    validate_upload_job_interrupted_retry,
    validate_upload_job_interruption,
)
from endoreg_db.utils.structured_logging import emit_structured_event
from endoreg_db.utils.storage import file_exists

logger = logging.getLogger(__name__)
DEFAULT_VIDEO_IMPORT_LEASE_SECONDS = 300
MINIMUM_VIDEO_IMPORT_LEASE_SECONDS = 30
# A queued delivery has no worker to heartbeat. Its deadline only schedules
# rediscovery of a lost broker message, even across a multi-hour backlog.
QUEUE_REDELIVERY_INTERVAL = timedelta(hours=2)


def _queued(owner: str) -> bool:
    return bool(owner) and not lease_owner_present(owner, execution_only=True)


class UploadJobImportLeaseBusy(RuntimeError):
    """Raised when another live worker owns an upload import."""

    retry_after_seconds: int

    def __init__(self, message: str, *, retry_after_seconds: int = 30) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class UploadJobImportLeaseLost(RuntimeError):
    """Raised when a worker no longer owns the current fencing epoch."""


class UploadJobImportInterrupted(RuntimeError):
    """Interrupted ownership must pass recovery admission before another execution."""


def raise_if_upload_job_import_interrupted(job: UploadJob) -> None:
    if job.error_code == UploadJob.ErrorCode.IMPORT_INTERRUPTED.value:
        raise UploadJobImportInterrupted(
            "Interrupted import requires recovery admission before retry"
        )


class UploadJobCleanupInProgress(RuntimeError):
    """Raised when a durable cleanup receipt exclusively owns the source."""


@dataclass(frozen=True)
class UploadJobImportLease:
    upload_job_id: str
    owner: str
    fencing_epoch: int
    expires_at: datetime


def _lease_duration() -> timedelta:
    configured = int(
        getattr(
            settings,
            "VIDEO_IMPORT_LEASE_SECONDS",
            DEFAULT_VIDEO_IMPORT_LEASE_SECONDS,
        )
    )
    if configured < MINIMUM_VIDEO_IMPORT_LEASE_SECONDS:
        raise ValueError(
            "VIDEO_IMPORT_LEASE_SECONDS must be at least "
            f"{MINIMUM_VIDEO_IMPORT_LEASE_SECONDS}"
        )
    return timedelta(seconds=configured)


def _database_now(upload_job_id: str) -> datetime:
    return database_now(UploadJob.objects.filter(pk=upload_job_id))


def _locked_job(upload_job_id: str) -> UploadJob:
    return UploadJob.objects.select_for_update(of=("self",)).get(pk=upload_job_id)


def acquire_upload_job_import_lease(
    *,
    upload_job_id: str,
    owner: str,
    reservation_owner: str | None = None,
) -> UploadJobImportLease:
    normalized_owner = owner.strip()
    if not normalized_owner:
        raise ValueError("Import lease owner must not be empty")
    if reservation_owner is not None and (
        not reservation_owner.strip() or reservation_owner == normalized_owner
    ):
        raise ValueError("Reservation and execution owners must be distinct")

    with transaction.atomic():
        job = _locked_job(upload_job_id)
        from endoreg_db.services.hub.upload_job_cancellation import (
            raise_if_upload_job_cancellation_requested,
        )

        raise_if_upload_job_cancellation_requested(job)
        raise_if_upload_job_import_interrupted(job)
        if job.cleanup_status == UploadJob.CleanupStatus.DELETING.value:
            emit_structured_event(
                logger,
                "video_import.lease_cleanup_blocked",
                level=logging.WARNING,
                upload_job_id=str(job.pk),
                fencing_epoch=int(job.processing_fencing_token),
            )
            raise UploadJobCleanupInProgress(
                f"Upload job {job.pk} source cleanup is in progress"
            )
        database_now = _database_now(upload_job_id)
        if (
            job.status == UploadJob.Status.RETRYING
            and job.next_retry_at is not None
            and job.next_retry_at > database_now
        ):
            raise UploadJobImportLeaseBusy(
                "Upload job is waiting for its scheduled retry",
                retry_after_seconds=max(
                    1, int((job.next_retry_at - database_now).total_seconds())
                ),
            )
        if (
            _queued(job.processing_lease_owner)
            and reservation_owner != job.processing_lease_owner
        ):
            raise UploadJobImportLeaseBusy("Video import reserved for another delivery")
        admission, next_fence = propose_lease_claim(
            job.processing_lease_owner,
            job.processing_fencing_token,
            job.processing_lease_expires_at,
            database_now,
            reservation_owner,
        )
        if next_fence is None:
            emit_structured_event(
                logger,
                "video_import.lease_busy",
                level=logging.WARNING,
                upload_job_id=str(job.pk),
                fencing_epoch=int(job.processing_fencing_token),
            )
            raise UploadJobImportLeaseBusy(
                f"Upload job {job.pk} has another active import owner",
                retry_after_seconds=int(
                    heartbeat_interval(_lease_duration().total_seconds())
                ),
            )

        if admission == LeaseVerdict.TAKEOVER:
            validate_upload_job_interrupted_retry(current_status=job.status)
        job.processing_fencing_token = next_fence

        duration = (
            QUEUE_REDELIVERY_INTERVAL
            if _queued(normalized_owner)
            else _lease_duration()
        )
        expires_at = database_now + duration
        job.processing_lease_owner = normalized_owner
        job.processing_lease_expires_at = expires_at
        job.processing_heartbeat_at = database_now
        job.save(
            update_fields=[
                "processing_lease_owner",
                "processing_lease_expires_at",
                "processing_heartbeat_at",
                "processing_fencing_token",
                "updated_at",
            ]
        )
        lease = UploadJobImportLease(
            upload_job_id=str(job.pk),
            owner=normalized_owner,
            fencing_epoch=int(job.processing_fencing_token),
            expires_at=expires_at,
        )

    emit_structured_event(
        logger,
        "video_import.lease_acquired",
        upload_job_id=lease.upload_job_id,
        fencing_epoch=lease.fencing_epoch,
        lease_seconds=int(duration.total_seconds()),
    )
    return lease


def _verify_locked_lease(
    job: UploadJob,
    lease: UploadJobImportLease,
    *,
    database_now: datetime,
) -> None:
    if not owns_live_lease(
        current_owner=job.processing_lease_owner,
        expected_owner=lease.owner,
        current_token=int(job.processing_fencing_token),
        expected_token=lease.fencing_epoch,
        expires_at=job.processing_lease_expires_at,
        now=database_now,
    ):
        emit_structured_event(
            logger,
            "video_import.fencing_rejected",
            level=logging.ERROR,
            upload_job_id=str(job.pk),
            attempted_fencing_epoch=lease.fencing_epoch,
            current_fencing_epoch=int(job.processing_fencing_token),
        )
        raise UploadJobImportLeaseLost(
            f"Upload job {job.pk} import lease is expired or fenced"
        )


def heartbeat_upload_job_import_lease(
    lease: UploadJobImportLease,
) -> UploadJobImportLease:
    with transaction.atomic():
        job = _locked_job(lease.upload_job_id)
        database_now = _database_now(lease.upload_job_id)
        _verify_locked_lease(job, lease, database_now=database_now)
        expires_at = database_now + _lease_duration()
        job.processing_heartbeat_at = database_now
        job.processing_lease_expires_at = expires_at
        job.save(
            update_fields=[
                "processing_heartbeat_at",
                "processing_lease_expires_at",
                "updated_at",
            ]
        )
    return UploadJobImportLease(
        upload_job_id=lease.upload_job_id,
        owner=lease.owner,
        fencing_epoch=lease.fencing_epoch,
        expires_at=expires_at,
    )


@contextmanager
def locked_upload_job_import_lease(
    lease: UploadJobImportLease,
) -> Generator[UploadJob, None, None]:
    with transaction.atomic():
        job = _locked_job(lease.upload_job_id)
        _verify_locked_lease(
            job,
            lease,
            database_now=_database_now(lease.upload_job_id),
        )
        from endoreg_db.services.hub.upload_job_cancellation import (
            raise_if_upload_job_cancellation_requested,
        )

        raise_if_upload_job_cancellation_requested(job)
        yield job


def release_upload_job_import_lease(lease: UploadJobImportLease) -> None:
    with locked_upload_job_import_lease(lease) as job:
        job.processing_lease_owner = ""
        job.processing_lease_expires_at = None
        job.processing_heartbeat_at = None
        job.save(
            update_fields=[
                "processing_lease_owner",
                "processing_lease_expires_at",
                "processing_heartbeat_at",
                "updated_at",
            ]
        )
    emit_structured_event(
        logger,
        "video_import.lease_released",
        upload_job_id=lease.upload_job_id,
        fencing_epoch=lease.fencing_epoch,
    )


class UploadJobImportLeaseHeartbeat(ImportLeaseHeartbeat):
    """Upload-job renewal retains its cancellation and ownership checks."""

    def __init__(self, lease: UploadJobImportLease) -> None:
        self._lease = lease
        super().__init__(
            renew=self._renew_lease,
            lost_error=UploadJobImportLeaseLost,
            name=f"upload-import-heartbeat-{lease.upload_job_id}",
            interval_seconds=heartbeat_interval(_lease_duration().total_seconds()),
            on_failure=self._record_failure,
        )

    @property
    def lease(self) -> UploadJobImportLease:
        return self._lease

    def _renew_lease(self) -> None:
        self._lease = heartbeat_upload_job_import_lease(self._lease)

    def guard(self) -> None:
        super().guard()
        with locked_upload_job_import_lease(self._lease):
            pass

    @contextmanager
    def mutation_guard(self) -> Generator[None, None, None]:
        super().guard()
        with locked_upload_job_import_lease(self._lease):
            yield

    def _record_failure(self, error: BaseException) -> None:
        emit_structured_event(
            logger,
            "video_import.heartbeat_failed",
            level=logging.ERROR,
            upload_job_id=self._lease.upload_job_id,
            fencing_epoch=self._lease.fencing_epoch,
            error_type=error.__class__.__name__,
        )


def _redispatch_on_commit(job_id: str, task_id: str) -> None:
    from endoreg_db.services.hub.ingest import dispatch_reserved_video_import

    # Django logs broker failures without aborting reconciliation of other
    # jobs. The persisted reservation remains eligible at its next deadline.
    def publish() -> None:
        dispatch_reserved_video_import(job_id, task_id)

    transaction.on_commit(publish, robust=True)


def reconcile_expired_upload_job_import_leases(*, limit: int = 100) -> int:
    """Republish overdue reservations and count only fenced execution attempts.

    Expiry revokes publication authority, but does not prove the process exited
    or its plaintext workspaces were removed. Preserve all artifacts for review.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    active_statuses = (UploadJob.Status.PROCESSING, UploadJob.Status.CANCEL_REQUESTED)
    candidates = tuple(
        UploadJob.objects.filter(
            status__in=active_statuses,
            content_type__startswith="video/",
            processing_lease_expires_at__lte=Now(),
        )
        .exclude(storage_tier=UploadJob.StorageTier.UPLOAD_PREANONYMIZED)
        .exclude(processing_lease_owner="")
        .exclude(cleanup_status=UploadJob.CleanupStatus.DELETING)
        .order_by("processing_lease_expires_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    reconciled = 0
    for job_id in candidates:
        with transaction.atomic():
            job = _locked_job(str(job_id))
            now = _database_now(str(job_id))
            # Re-read after the lock: a heartbeat, new owner or finalizer may
            # have committed since candidate selection.
            if (
                job.status not in active_statuses
                or not lease_owner_present(job.processing_lease_owner)
                or lease_phase(job.processing_lease_expires_at, now)
                != LeaseVerdict.EXPIRED
                or job.cleanup_status == UploadJob.CleanupStatus.DELETING
            ):
                continue
            cancellation = job.status == UploadJob.Status.CANCEL_REQUESTED
            if not cancellation and _queued(job.processing_lease_owner):
                # Keep the original delivery valid. The row lock serializes
                # duplicate deliveries and only one can claim execution.
                job.processing_lease_expires_at = now + QUEUE_REDELIVERY_INTERVAL
                job.save(update_fields=["processing_lease_expires_at"])
                task_id = job.processing_lease_owner.removeprefix("queued-task:")
                _redispatch_on_commit(str(job.pk), task_id)
                continue
            validate_upload_job_interruption(current_status=job.status)
            job.processing_fencing_token += 1
            job.processing_lease_owner = ""
            job.processing_lease_expires_at = None
            job.processing_heartbeat_at = None
            set_upload_job_cleanup_status(job, UploadJob.CleanupStatus.SKIPPED.value)
            job.save(
                update_fields=[
                    "processing_fencing_token",
                    "processing_lease_owner",
                    "processing_lease_expires_at",
                    "processing_heartbeat_at",
                    "cleanup_status",
                    "updated_at",
                ]
            )
            job.mark_error(
                "Import lease expired; previous owner fenced. "
                + ("Cancellation cleanup is unverified. " if cancellation else "")
                + "Media retained; review attempt artifacts before explicit recovery.",
                error_code=UploadJob.ErrorCode.IMPORT_INTERRUPTED.value,
            )
            emit_structured_event(
                logger,
                "video_import.expired_lease_reconciled",
                upload_job_id=str(job.pk),
                fencing_epoch=int(job.processing_fencing_token),
                cancellation_requested=cancellation,
            )
            reconciled += 1
    return reconciled


def recover_interrupted_upload_jobs(*, limit: int = 100) -> int:
    """Admit bounded retries of fenced raw imports with retained source identity.

    Only the recurring recovery coordinator may clear an interruption. Workers
    still enter through the ordinary source, capacity and publication gates;
    neither a candidate master nor ready streaming proves import completion.
    """
    from endoreg_db.services.hub.import_monitoring import retry_delay_seconds

    if limit < 1:
        raise ValueError("limit must be positive")
    eligible = UploadJob.objects.filter(
        upload_job_recovery_filter(),
        retained_video_source_recovery_filter(),
        error_code=UploadJob.ErrorCode.IMPORT_INTERRUPTED,
        processing_fencing_token__gt=0,
    )
    candidates = tuple(
        eligible.order_by("updated_at", "pk").values_list("pk", flat=True)[:limit]
    )
    recovered = 0
    for job_id in candidates:
        with transaction.atomic():
            # Recheck every admission condition after concurrent recovery,
            # cancellation, cleanup or another worker has released the row.
            job = eligible.select_for_update(of=("self",)).filter(pk=job_id).first()
            if job is None or not file_exists(job.file):
                continue
            # This coordinator owns the locked interruption, unlike ordinary
            # worker transitions which must continue rejecting that marker.
            if not admit_upload_job_recovery(
                job,
                "Automatically retrying a fenced interrupted import from its retained source.",
                delay_seconds=retry_delay_seconds(job.retry_count),
            ):
                continue
            emit_structured_event(
                logger,
                "video_import.interrupted_retry_scheduled",
                upload_job_id=str(job.pk),
                fencing_epoch=job.processing_fencing_token,
                retry_count=job.retry_count,
                max_retries=job.max_retries,
            )
            recovered += 1
    return recovered
