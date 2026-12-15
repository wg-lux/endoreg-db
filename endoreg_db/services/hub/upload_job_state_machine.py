from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from django.db import transaction, IntegrityError
from django.db.models import F, Q, Field, UniqueConstraint
from django.utils import timezone

from endoreg_db.services.imports.lease import fence_matches
from endoreg_db.models.hub.upload_job import UploadJob, UploadJobSensitiveMeta
from endoreg_db.services.runtime.status_writers import (
    StatusMachine,
    validate_status_transition,
)
from endoreg_db.utils.rust_backend import decide_upload_job_retry


def validate_upload_job_status_transition(
    *,
    current_status: str,
    target_status: str,
) -> None:
    """Validate an existing upload through the authoritative native table."""
    try:
        UploadJob.Status(current_status)
        UploadJob.Status(target_status)
    except ValueError as exc:
        raise ValueError(f"unknown UploadJob status: {exc}") from exc
    validate_status_transition(
        StatusMachine.UPLOAD_JOB,
        current_status,
        target_status,
        error_message=f"invalid UploadJob status transition: {current_status} -> {target_status}",
    )


def _guard_interrupted_upload_job(
    upload_job: UploadJob, *, allow_interrupted: bool = False
) -> UploadJob:
    from endoreg_db.services.hub.upload_job_import_lease import (
        raise_if_upload_job_import_interrupted,
        UploadJobImportLeaseLost,
    )

    # Callers hold this lock through their transition; a stale in-memory object
    # must not erase a reconciliation decision committed by another worker.
    current = UploadJob.objects.select_for_update().get(pk=upload_job.pk)
    if not allow_interrupted:
        raise_if_upload_job_import_interrupted(current)
    if (
        not fence_matches(
            current.processing_fencing_token, upload_job.processing_fencing_token
        )
        or current.status != upload_job.status
    ):
        raise UploadJobImportLeaseLost(
            "Upload job snapshot belongs to a superseded import epoch or state"
        )
    return current


@transaction.atomic
def mark_upload_job_processing(upload_job: UploadJob) -> None:
    _guard_interrupted_upload_job(upload_job)
    validate_upload_job_status_transition(
        current_status=upload_job.status,
        target_status=UploadJob.Status.PROCESSING.value,
    )
    upload_job.mark_processing()


@transaction.atomic
def mark_upload_job_completed(
    upload_job: UploadJob,
    *,
    sensitive_meta: UploadJobSensitiveMeta = None,
) -> None:
    _guard_interrupted_upload_job(upload_job)
    validate_upload_job_status_transition(
        current_status=upload_job.status,
        target_status=UploadJob.Status.ANONYMIZED.value,
    )
    upload_job.mark_completed(sensitive_meta=sensitive_meta)
    from endoreg_db.services.imports.processing import complete_import_processing_stack

    complete_import_processing_stack(upload_job)


@transaction.atomic
def mark_upload_job_error(
    upload_job: UploadJob,
    error_detail: str,
    *,
    error_code: str = UploadJob.ErrorCode.PROCESSING_FAILED.value,
) -> None:
    _guard_interrupted_upload_job(upload_job)
    validate_upload_job_status_transition(
        current_status=upload_job.status,
        target_status=UploadJob.Status.ERROR.value,
    )
    upload_job.mark_error(error_detail, error_code=error_code)


@transaction.atomic
def mark_upload_job_integrity_lost(
    upload_job: UploadJob,
    error_detail: str,
    *,
    error_code: str = UploadJob.ErrorCode.SOURCE_MISSING.value,
) -> None:
    _guard_interrupted_upload_job(upload_job)
    validate_upload_job_status_transition(
        current_status=upload_job.status,
        target_status=UploadJob.Status.LOST.value,
    )
    upload_job.mark_lost(error_detail, error_code=error_code)


def validate_upload_job_interruption(*, current_status: str) -> None:
    """Authorize expired execution interruption through the native table."""
    applied = validate_status_transition(
        StatusMachine.UPLOAD_JOB_LEASE_RECOVERY,
        current_status,
        UploadJob.Status.ERROR,
        error_message=f"UploadJob has no active execution to interrupt: {current_status}",
    )

    if applied is not True:
        raise RuntimeError("native UploadJob interruption returned an unexpected no-op")


def validate_upload_job_interrupted_retry(*, current_status: str) -> None:
    """Validate immediate fenced recovery after an expired import owner."""
    applied = validate_status_transition(
        StatusMachine.UPLOAD_JOB_LEASE_RECOVERY,
        current_status,
        UploadJob.Status.PROCESSING,
        error_message=f"invalid operation lifecycle transition: {current_status} -> processing",
    )

    if applied is not True:
        raise RuntimeError(
            "native UploadJob interrupted retry returned an unexpected no-op"
        )


def idle_upload_job_recovery_filter() -> Q:
    """Shared ownership/cleanup policy for recovery hints and locked admission."""
    return Q(
        processing_lease_owner="",
        processing_lease_expires_at__isnull=True,
        cancellation_requested_at__isnull=True,
        cleanup_status__in=[
            UploadJob.CleanupStatus.PENDING,
            UploadJob.CleanupStatus.SKIPPED,
        ],
    )


def retained_source_recovery_filter() -> Q:
    """Shared admission for automatic recovery from a job's own retained source."""
    return (
        idle_upload_job_recovery_filter()
        & Q(
            source_center__isnull=False,
            source_file_persisted=True,
            overview_dismissed_at__isnull=True,
        )
        & ~Q(file="")
        & ~Q(storage_tier=UploadJob.StorageTier.UPLOAD_PREANONYMIZED)
    )


def retained_video_source_recovery_filter() -> Q:
    """Video jobs fenced by the upload-job lease with a verifiable source hash.

    Report execution is owned by ``ReportImportAttempt`` leases instead and is
    recovered only through ``recover_persisted_import_stacks``.
    """
    return retained_source_recovery_filter() & Q(
        content_type__startswith="video/",
        content_hash__regex=r"^[0-9a-f]{64}$",
    )


def upload_job_recovery_filter(*, include_queued: bool = False) -> Q:
    """Canonical persisted recovery policy; native reducers validate transitions."""
    eligible = Q(
        status=UploadJob.Status.ERROR,
        error_code__in=[
            UploadJob.ErrorCode.PROCESSING_FAILED,
            UploadJob.ErrorCode.IMPORT_INTERRUPTED,
        ],
        retry_count__lt=F("max_retries"),
    )
    if include_queued:
        eligible |= Q(status=UploadJob.Status.RETRYING, retryable=True) & (
            Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lt=F("next_retry_at"))
        )
    return idle_upload_job_recovery_filter() & eligible


def recovery_identity_conflict(upload_job: UploadJob) -> bool:
    """Query the model's authoritative conditional unique identities."""
    for constraint in UploadJob._meta.constraints:
        if not isinstance(constraint, UniqueConstraint) or constraint.condition is None:
            continue
        identity: dict[str, object] = {}
        for field in constraint.fields:
            model_field = UploadJob._meta.get_field(field)
            if not isinstance(model_field, Field):
                raise RuntimeError("Recovery identity must use concrete model fields")
            identity[field] = getattr(upload_job, model_field.attname)
        if constraint.nulls_distinct is not False and any(
            value is None for value in identity.values()
        ):
            continue
        if (
            UploadJob.objects.filter(constraint.condition, **identity)
            .exclude(pk=upload_job.pk)
            .exists()
        ):
            return True
    return False


@transaction.atomic
def admit_upload_job_recovery(
    upload_job: UploadJob, error_detail: str, *, delay_seconds: int
) -> bool:
    """Admit an idle failed snapshot without expanding its retry budget."""
    if delay_seconds < 1:
        raise ValueError("delay_seconds must be positive")
    _guard_interrupted_upload_job(upload_job, allow_interrupted=True)
    upload_job.refresh_from_db()
    if not UploadJob.objects.filter(
        upload_job_recovery_filter(), pk=upload_job.pk
    ).exists():
        return False
    # Reuse the model's unique identities and predicates; recovery must not
    # create a second active owner of content or an idempotency scope.
    if recovery_identity_conflict(upload_job):
        return False
    try:
        with transaction.atomic():
            return _persist_upload_job_retry(
                upload_job,
                error_detail,
                error_code=UploadJob.ErrorCode.PROCESSING_FAILED.value,
                delay_seconds=delay_seconds,
                retry_limit=upload_job.max_retries,
            )
    except IntegrityError:
        if not recovery_identity_conflict(upload_job):
            raise
        upload_job.refresh_from_db()
        return False


@transaction.atomic
def schedule_upload_job_retry(
    upload_job: UploadJob,
    error_detail: str,
    *,
    error_code: str,
    delay_seconds: int,
    max_retries: int | None = None,
) -> bool:
    """Persist a native retry decision for the current locked upload snapshot."""
    from endoreg_db.services.hub.upload_job_import_lease import UploadJobImportLeaseLost

    current = _guard_interrupted_upload_job(upload_job)
    if (
        current.retry_count != upload_job.retry_count
        or current.max_retries != upload_job.max_retries
        or current.cleanup_status != upload_job.cleanup_status
    ):
        raise UploadJobImportLeaseLost("Upload job retry snapshot was superseded")
    retry_limit = upload_job.max_retries if max_retries is None else max_retries
    return _persist_upload_job_retry(
        upload_job,
        error_detail,
        error_code=error_code,
        delay_seconds=delay_seconds,
        retry_limit=retry_limit,
    )


def _persist_upload_job_retry(
    upload_job: UploadJob,
    error_detail: str,
    *,
    error_code: str,
    delay_seconds: int,
    retry_limit: int,
) -> bool:
    """Apply the native result while the owning service holds the row lock."""
    upload_job.require_cleanup_not_in_progress()
    if delay_seconds < 1:
        raise ValueError("delay_seconds must be positive")
    next_retry_count = decide_upload_job_retry(
        upload_job.status, upload_job.retry_count, retry_limit
    )
    if next_retry_count is None:
        upload_job.mark_error(error_detail, error_code=error_code)
        return False

    next_retry_at = timezone.now() + timedelta(seconds=delay_seconds)
    upload_job.max_retries = retry_limit
    upload_job.retry_count = next_retry_count
    upload_job.status = UploadJob.Status.RETRYING.value
    upload_job.error_detail = error_detail
    upload_job.error_code = error_code
    upload_job.retryable = True
    upload_job.next_retry_at = next_retry_at
    upload_job.save(
        update_fields=[
            "status",
            "error_detail",
            "error_code",
            "retryable",
            "retry_count",
            "max_retries",
            "next_retry_at",
            "updated_at",
        ]
    )
    return True


@transaction.atomic
def transition_reimport_upload_jobs(
    jobs: Iterable[UploadJob],
    *,
    status: UploadJob.Status,
    error_detail: str = "",
    error_code: str = UploadJob.ErrorCode.PROCESSING_FAILED.value,
    sensitive_meta_id: int | None = None,
    published_media_id: int | None = None,
) -> int:
    """Transition locked reimport jobs through the canonical model operations."""
    if status not in {
        UploadJob.Status.PROCESSING,
        UploadJob.Status.ANONYMIZED,
        UploadJob.Status.ERROR,
        UploadJob.Status.LOST,
    }:
        raise ValueError("Unsupported reimport upload job transition")
    selected = tuple(jobs)
    for job in selected:
        _guard_interrupted_upload_job(job)
        validate_upload_job_status_transition(
            current_status=job.status,
            target_status=status.value,
        )
    for job in selected:
        if status == UploadJob.Status.PROCESSING:
            mark_upload_job_processing(job)
        elif status == UploadJob.Status.ANONYMIZED:
            job.sensitive_meta_id = sensitive_meta_id
            if published_media_id is None:
                raise ValueError(
                    "Reimport completion requires the published media identifier"
                )
            from endoreg_db.services.imports.processing import record_published_import

            # Callers selected these locked jobs by the published media source hash.
            # Legacy jobs without a durable stack retain their original representation.
            if UploadJob.objects.filter(
                pk=job.pk, processing_stack__isnull=False
            ).exists():
                record_published_import(
                    job.pk, media_id=published_media_id, source_sha256=job.content_hash
                )
            mark_upload_job_completed(job)
        elif status == UploadJob.Status.ERROR:
            job.mark_error(error_detail, error_code=error_code)
        else:
            job.mark_lost(error_detail)
    return len(selected)
