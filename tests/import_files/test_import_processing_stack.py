"""Persisted native stack, automatic restart recovery and dispatcher priority."""
# pyright: reportPrivateUsage=false

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, local
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from endoreg_db import tasks
from endoreg_db.import_files.context.import_context import ImportContext
from endoreg_db.models import Center, PortalUserInfo, UploadJob, VideoFile
from endoreg_db.models.state.report_import_attempt import ReportImportAttempt
from endoreg_db.schemas.import_processing import (
    ImportProcessingEvent,
    ImportProcessingStack,
)
from endoreg_db.services.hub import upload_job_state_machine
from endoreg_db.services.hub.import_monitoring import dispatch_due_upload_job_retries
from endoreg_db.services.hub.upload_job_files import track_upload_job_files
from endoreg_db.services.hub.upload_job_import_lease import (
    reconcile_expired_upload_job_import_leases,
)
from endoreg_db.services.hub.upload_job_state_machine import mark_upload_job_completed
from endoreg_db.services.imports.checkpoints import (
    checkpoint_retry_media,
    clear_import_checkpoint,
    media_import_checkpoint,
    prepared_import_artifact,
)
from endoreg_db.services.imports.processing import (
    prioritize_checkpoint,
    record_published_import,
    update_import_processing_stack,
)
from endoreg_db.services.imports.recovery import (
    recover_persisted_import_stacks,
)
from endoreg_db.services.reports.import_fencing import acquire_report_import_fence
from endoreg_db.utils.hashs import get_bytes_hash
from endoreg_db.views.anonymization.overview import (
    UploadJobRetryView,
    _attach_overview_upload_jobs,
)
from tests.import_files.test_import_checkpoints import (
    context,
    failed_job,
    must_not_prepare,
    prepare,
)

__all__ = ["context"]
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("context", ["video"], indirect=True)
@pytest.mark.parametrize("hls_ready", [False, True])
def test_reused_video_adopts_native_publication_only_after_hls(
    context: ImportContext, monkeypatch: pytest.MonkeyPatch, hls_ready: bool
) -> None:
    from endoreg_db.import_files.video_import_service import VideoImportService

    video = context.current_video
    assert video is not None
    job = failed_job(context)
    job.status = UploadJob.Status.PROCESSING
    job.error_code = UploadJob.ErrorCode.NONE
    job.save()
    original = update_import_processing_stack(job.pk, ImportProcessingEvent.VALIDATE)
    service = object.__new__(VideoImportService)
    readiness = Mock(side_effect=None if hls_ready else RuntimeError("HLS pending"))
    monkeypatch.setattr(service, "_ensure_duplicate_streaming", readiness)
    monkeypatch.setattr(service, "_cleanup_duplicate_staging", Mock())

    with track_upload_job_files(job):
        if hls_ready:
            for _ in range(2):
                assert service._reuse_completed_import(context, video) == video
        else:
            with pytest.raises(RuntimeError, match="HLS pending"):
                service._reuse_completed_import(context, video)
    job.refresh_from_db()
    stack = ImportProcessingStack.model_validate(job.processing_stack)
    if not hls_ready:
        assert stack == original
        return
    assert stack.media_type == "video"
    assert stack.remaining == ["complete_upload"]
    assert stack.checkpoint is not None and stack.checkpoint.media_id == video.pk
    assert stack.source_sha256 == context.file_hash
    mark_upload_job_completed(job)
    job.refresh_from_db()
    assert ImportProcessingStack.model_validate(job.processing_stack).remaining == []


@pytest.mark.parametrize("context", ["video"], indirect=True)
def test_video_reanonymization_uses_native_checkpoint_and_retry_skips_preparation(
    context: ImportContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    from django.core.files.base import ContentFile

    from endoreg_db.import_files import video_import_service as module
    from endoreg_db.services.imports.execution import ImportExecutionFence

    video = context.current_video
    assert video is not None
    context.processor_name = "processor"
    video.processed_file.save(
        "previous.mp4", ContentFile(b"previous master"), save=True
    )
    previous_name = video.processed_file.name
    job = failed_job(context)
    job.status = UploadJob.Status.PROCESSING
    job.error_code = UploadJob.ErrorCode.NONE
    job.save()
    preparation = Mock(side_effect=prepare)
    service = object.__new__(module.VideoImportService)
    service._anonymizer = Mock(anonymize_video=preparation)

    def import_names(_video: VideoFile) -> tuple[str, str]:
        return context.center_name, "processor"

    monkeypatch.setattr(
        module,
        "get_video_import_context_names",
        import_names,
    )
    monkeypatch.setattr(module, "_normalize_reimport_video_quality", Mock())
    publication = Mock(
        side_effect=[RuntimeError("HLS pending"), RuntimeError("HLS pending"), None]
    )
    monkeypatch.setattr(module, "finalize_video_success", publication)
    with track_upload_job_files(job):
        with pytest.raises(RuntimeError, match="HLS pending"):
            service.reanonymize_existing_video_fenced(
                video,
                source_path=context.file_path,
                execution_fence=ImportExecutionFence(
                    uuid4().hex, lambda: None, nullcontext
                ),
            )
        job.refresh_from_db()
        saved = ImportProcessingStack.model_validate(job.processing_stack)
        assert saved.remaining == ["publish_artifact", "complete_upload"]
        video.refresh_from_db()
        assert video.processed_file.name == previous_name
        with video.processed_file.open("rb") as source:
            assert source.read() == b"previous master"
        receipt = media_import_checkpoint(video)
        assert receipt is not None and receipt.normalization is not None
        assert receipt.extraction is None
        context.retry = True
        monkeypatch.setattr(service, "_prepare_video_artifact", must_not_prepare)
        with pytest.raises(RuntimeError, match="HLS pending"):
            service._anonymize_and_finalize(context)
        video.refresh_from_db()
        assert video.processed_file.name == previous_name
        assert media_import_checkpoint(video) is not None
        assert service._anonymize_and_finalize(context) == video
    preparation.assert_called_once()
    job.refresh_from_db()
    published = ImportProcessingStack.model_validate(job.processing_stack)
    assert published.remaining == ["complete_upload"]
    assert published.checkpoint == saved.checkpoint
    mark_upload_job_completed(job)
    job.refresh_from_db()
    assert ImportProcessingStack.model_validate(job.processing_stack).remaining == []


@pytest.fixture
def tracked(context: ImportContext) -> Generator[tuple[ImportContext, UploadJob]]:
    job = failed_job(context)
    job.status = UploadJob.Status.PROCESSING
    job.error_code = UploadJob.ErrorCode.NONE
    job.save()
    with track_upload_job_files(job):
        yield context, job


def prepared_stack(ctx: ImportContext, job: UploadJob) -> ImportProcessingStack:
    with pytest.raises(RuntimeError, match="worker stopped"):
        with prepared_import_artifact(ctx, prepare):
            raise RuntimeError("worker stopped")
    job.refresh_from_db()
    stack = ImportProcessingStack.model_validate(job.processing_stack)
    assert stack.reference == job.pk
    assert stack.checkpoint is not None and stack.checkpoint.reference == job.pk
    assert stack.remaining == ["publish_artifact", "complete_upload"]
    return stack


def test_new_delivery_uses_fixed_checkpoint_and_remaining_stack(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    saved = prepared_stack(ctx, job)
    instance = ctx.instance
    assert instance is not None
    instance.refresh_from_db()
    receipt = media_import_checkpoint(instance)
    assert receipt is not None and receipt.checkpoint_reference == job.pk
    # A new worker reads fresh model instances and has a different execution owner.
    restored = UploadJob.objects.get(pk=job.pk)
    ctx.attempt_id = uuid4().hex
    with track_upload_job_files(restored):
        with prepared_import_artifact(ctx, must_not_prepare):
            assert (
                ctx.anonymized_path is not None
                and ctx.anonymized_path.read_bytes() == b"prepared output"
            )
            clear_import_checkpoint(ctx)
    restored.refresh_from_db()
    published = ImportProcessingStack.model_validate(restored.processing_stack)
    assert (
        published.reference == saved.reference
        and published.checkpoint == saved.checkpoint
    )
    assert published.remaining == ["complete_upload"]
    mark_upload_job_completed(restored)
    restored.refresh_from_db()
    completed = ImportProcessingStack.model_validate(restored.processing_stack)
    assert completed.remaining == [] and completed.reference == saved.reference


def test_model_rejects_reordered_or_cross_job_stack(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    saved = prepared_stack(ctx, job)
    for change in (
        {"remaining": ["complete_upload", "publish_artifact"]},
        {"reference": str(uuid4())},
    ):
        job.processing_stack = {**saved.model_dump(mode="json"), **change}
        with pytest.raises(ValidationError):
            job.save(update_fields=["processing_stack"])
        job.refresh_from_db()
        assert job.processing_stack == saved.model_dump(mode="json")


def test_published_adoption_cannot_replace_native_checkpoint_identity(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    prepared_stack(ctx, job)
    assert ctx.instance is not None and ctx.file_hash is not None
    for _ in range(2):
        job.refresh_from_db()
        saved = job.processing_stack
        with pytest.raises(ValueError):
            record_published_import(
                job.pk, media_id=int(ctx.instance.pk) + 1, source_sha256=ctx.file_hash
            )
        job.refresh_from_db()
        assert job.processing_stack == saved
        record_published_import(
            job.pk, media_id=int(ctx.instance.pk), source_sha256=ctx.file_hash
        )
    job.refresh_from_db()
    assert ImportProcessingStack.model_validate(job.processing_stack).remaining == [
        "complete_upload"
    ]


def test_reimport_completion_is_atomic_with_the_native_stack(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    saved = prepared_stack(ctx, job)
    assert ctx.instance is not None
    media_id = int(ctx.instance.pk)
    with pytest.raises(ValueError):
        upload_job_state_machine.transition_reimport_upload_jobs(
            [job], status=UploadJob.Status.ANONYMIZED, published_media_id=media_id + 1
        )
    job.refresh_from_db()
    assert job.status == UploadJob.Status.PROCESSING
    assert job.processing_stack == saved.model_dump(mode="json")
    for _ in range(2):
        upload_job_state_machine.transition_reimport_upload_jobs(
            [job], status=UploadJob.Status.ANONYMIZED, published_media_id=media_id
        )
        job.refresh_from_db()
        assert job.status == UploadJob.Status.ANONYMIZED
        completed = ImportProcessingStack.model_validate(job.processing_stack)
        assert completed.checkpoint == saved.checkpoint
        assert completed.remaining == []


def test_priority_uses_the_persisted_normalized_report_identity(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    if ctx.current_report is None:
        pytest.skip("Text-to-PDF normalization is report-specific")
    saved = prepared_stack(ctx, job)
    job.content_type = "text/plain"
    job.content_hash = get_bytes_hash(b"original text before PDF normalization")
    job.status = UploadJob.Status.ERROR
    job.error_code = UploadJob.ErrorCode.IMPORT_INTERRUPTED
    job.save()
    _attach_overview_upload_jobs([ctx.current_report])
    assert getattr(ctx.current_report, "_overview_upload_job", None) == job
    assert checkpoint_retry_media(job) == ctx.current_report
    assert prioritize_checkpoint(job)
    job.refresh_from_db()
    stack = ImportProcessingStack.model_validate(job.processing_stack)
    assert stack.source_sha256 == saved.source_sha256 != job.content_hash
    assert stack.checkpoint == saved.checkpoint
    assert stack.priority == 1
    # The already-admitted final retry may still be prioritized without adding budget.
    job.retry_count = job.max_retries
    job.save(update_fields=["retry_count"])
    assert checkpoint_retry_media(job, include_queued=True) == ctx.current_report


def test_missing_receipt_cannot_repeat_a_completed_stage(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    prepared_stack(ctx, job)
    instance = ctx.instance
    assert instance is not None
    field = "meta" if ctx.current_video is not None else "raw_meta"
    payload = dict(getattr(instance, field) or {})
    payload.pop("import_checkpoint")
    setattr(instance, field, payload)
    instance.save(update_fields=[field])
    with pytest.raises(ValueError, match="prepare"):
        with prepared_import_artifact(ctx, must_not_prepare):
            pytest.fail(
                "Lost checkpoint receipt must not restart completed preparation"
            )


def test_restart_recovery_fences_expired_worker_and_retains_reference(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    saved = prepared_stack(ctx, job)
    expired = timezone.now() - timedelta(minutes=2)
    job.last_attempt_at = expired
    job.save(update_fields=["last_attempt_at"])
    if ctx.current_video is not None:
        job.processing_lease_owner = "terminated-worker"
        job.processing_fencing_token = 1
        job.processing_heartbeat_at = expired
        job.processing_lease_expires_at = expired
        job.save()
        assert reconcile_expired_upload_job_import_leases() == 1
    else:
        assert ctx.file_hash is not None
        # Text uploads claim the normalized PDF identity, not the raw upload hash.
        job.content_type = "text/plain"
        job.content_hash = get_bytes_hash(b"original text upload")
        job.save(update_fields=["content_type", "content_hash"])
        acquire_report_import_fence(ctx.file_hash)
        ReportImportAttempt.objects.filter(content_hash=ctx.file_hash).update(
            lease_expires_at=expired, heartbeat_at=expired
        )
    assert recover_persisted_import_stacks() == 1
    job.refresh_from_db()
    assert job.status == UploadJob.Status.RETRYING
    assert ImportProcessingStack.model_validate(job.processing_stack) == saved
    assert job.retry_count == 1
    if ctx.current_report is not None:
        assert ReportImportAttempt.objects.filter(
            content_hash=ctx.file_hash, status=ReportImportAttempt.STATUS_FAILED
        ).exists()
    assert recover_persisted_import_stacks() == 0


@pytest.mark.parametrize("context", ["report"], indirect=True)
def test_report_recovery_limits_candidates_after_ownership_checks(
    context: ImportContext,
) -> None:
    old = timezone.now() - timedelta(minutes=5)
    jobs: list[UploadJob] = []
    for index, name in enumerate(("live", "missing", "abandoned", "next")):
        job = failed_job(context)
        job.content_type = "text/plain"
        job.content_hash = get_bytes_hash(name.encode())
        job.status = UploadJob.Status.PROCESSING
        job.error_code = UploadJob.ErrorCode.NONE
        job.last_attempt_at = old
        job.save()
        if index < 2:
            update_import_processing_stack(
                job.pk,
                ImportProcessingEvent.BIND_SOURCE,
                source_sha256=get_bytes_hash(f"normalized-{name}".encode()),
            )
        else:
            update_import_processing_stack(job.pk, ImportProcessingEvent.VALIDATE)
        UploadJob.objects.filter(pk=job.pk).update(
            updated_at=old + timedelta(seconds=index)
        )
        jobs.append(job)

    live = acquire_report_import_fence(get_bytes_hash(b"normalized-live"))
    assert recover_persisted_import_stacks(limit=1) == 1
    for job in jobs:
        job.refresh_from_db()
    assert [job.retry_count for job in jobs] == [0, 0, 1, 0]
    assert jobs[2].status == UploadJob.Status.RETRYING
    assert recover_persisted_import_stacks(limit=1) == 1
    assert recover_persisted_import_stacks(limit=1) == 0
    assert ReportImportAttempt.objects.get().owner_id == live.owner_id
    for job in jobs[:2]:
        job.refresh_from_db()
        assert job.status == UploadJob.Status.PROCESSING
        assert job.retry_count == 0


def test_live_or_cancelled_report_cannot_be_recovered(
    tracked: tuple[ImportContext, UploadJob],
) -> None:
    ctx, job = tracked
    prepared_stack(ctx, job)
    if ctx.current_report is not None:
        assert ctx.file_hash is not None
        acquire_report_import_fence(ctx.file_hash)
    assert recover_persisted_import_stacks() == 0
    job.cancellation_requested_at = timezone.now()
    job.save(update_fields=["cancellation_requested_at"])
    assert recover_persisted_import_stacks() == 0


@pytest.mark.parametrize(
    ("retry_count", "payload", "code"),
    [
        (3, {}, "retry_exhausted"),
        (0, {}, "retry_unsafe"),
        (0, {"prioritize": True}, "prioritization_refused"),
    ],
)
def test_retry_refusals_return_stable_codes(
    retry_count: int, payload: dict[str, bool], code: str
) -> None:
    center = Center.objects.create(center_key="retry-refusal", name="Retry refusal")
    job = UploadJob.objects.create(
        source_center=center,
        content_type="video/mp4",
        status=UploadJob.Status.ERROR.value,
        error_code=UploadJob.ErrorCode.PROCESSING_FAILED.value,
        source_file_persisted=False,
        retry_count=retry_count,
        max_retries=3,
    )
    user = User.objects.create_user(username="import-retry-operator")
    PortalUserInfo.objects.create(user=user).centers.add(center)
    request = APIRequestFactory().post("/retry/", payload, format="json")
    force_authenticate(request, user=user)
    response = UploadJobRetryView.as_view(permission_classes=[])(request, job_id=job.pk)
    assert response.status_code == 409
    assert response.data["code"] == code
    job.refresh_from_db()
    assert job.retry_count == retry_count
    assert job.status == UploadJob.Status.ERROR.value


def test_priority_is_idempotent_and_precedes_other_dispatches(
    context: ImportContext,
) -> None:
    # Existing verified receipt can be adopted by a new durable upload stack.
    with prepared_import_artifact(context, prepare):
        pass
    boosted = failed_job(context)
    normal = UploadJob.objects.create(
        source_center=boosted.source_center,
        content_type=boosted.content_type,
        content_hash=get_bytes_hash(b"other-source"),
        file=SimpleUploadedFile("other" + context.file_path.suffix, b"other-source"),
    )
    normal.schedule_retry(
        "waiting", error_code=UploadJob.ErrorCode.PROCESSING_FAILED, delay_seconds=1
    )
    normal.next_retry_at = timezone.now() - timedelta(minutes=1)
    normal.save(update_fields=["next_retry_at"])
    update_import_processing_stack(normal.pk, ImportProcessingEvent.VALIDATE)
    user = User.objects.create_user(username="import-priority")
    instance = context.instance
    assert instance is not None
    PortalUserInfo.objects.create(user=user).centers.add(instance.center)
    for _ in range(2):
        request = APIRequestFactory().post(
            "/retry/", {"prioritize": True}, format="json"
        )
        force_authenticate(request, user=user)
        response = UploadJobRetryView.as_view(permission_classes=[])(
            request, job_id=boosted.pk
        )
        assert response.status_code == 202
    boosted.refresh_from_db()
    assert boosted.retry_count == 1
    stack = ImportProcessingStack.model_validate(boosted.processing_stack)
    assert stack.priority == 1
    boosted.next_retry_at = timezone.now() - timedelta(seconds=1)
    boosted.save(update_fields=["next_retry_at"])
    dispatcher = Mock()
    result = dispatch_due_upload_job_retries(
        dispatcher=dispatcher, queue="pipeline", limit=1
    )
    assert result.dispatched_count == 1
    assert dispatcher.apply_async.call_args.kwargs["args"] == (str(boosted.pk),)


@pytest.mark.django_db(transaction=True)
def test_two_failed_jobs_cannot_recover_the_same_content(
    context: ImportContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = failed_job(context), failed_job(context)
    barrier = Barrier(2)
    thread_state = local()
    check = upload_job_state_machine.recovery_identity_conflict

    def synchronize(job: UploadJob) -> bool:
        result = check(job)
        if not getattr(thread_state, "checked", False):
            thread_state.checked = True
            barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(
        upload_job_state_machine, "recovery_identity_conflict", synchronize
    )

    def admit(identifier: str) -> bool:
        close_old_connections()
        try:
            job = UploadJob.objects.get(pk=identifier)
            return upload_job_state_machine.admit_upload_job_recovery(
                job, "restart", delay_seconds=1
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(admit, (str(first.pk), str(second.pk))))
    assert sorted(results) == [False, True]
    assert (
        UploadJob.objects.filter(
            pk__in=[first.pk, second.pk], status=UploadJob.Status.RETRYING
        ).count()
        == 1
    )


def test_worker_ready_uses_existing_maintenance_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatch = Mock()
    monkeypatch.setattr(tasks.current_app, "send_task", dispatch)
    tasks.resume_import_stacks_on_worker_restart()
    assert dispatch.call_args.args == ("endoreg_db.retry_due_upload_jobs",)
    assert dispatch.call_args.kwargs["queue"] == "maintenance"


def test_native_capability_missing_never_uses_python_fallback(
    tracked: tuple[ImportContext, UploadJob], monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.utils import rust_backend

    ctx, job = tracked

    def no_capabilities() -> list[tuple[str, str, str]]:
        return []

    monkeypatch.setattr(rust_backend, "_native_capabilities", no_capabilities)
    with pytest.raises(RuntimeError, match="import_processing_stack_v1"):
        with prepared_import_artifact(ctx, must_not_prepare):
            pytest.fail("Native capability must be mandatory")
    job.refresh_from_db()
    assert job.processing_stack is None


def test_report_restart_republishes_the_same_persisted_task(
    context: ImportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if context.current_report is None:
        pytest.skip("Report-specific handoff recovery")
    from types import SimpleNamespace

    from endoreg_db.models import ReportLlmInferenceJob
    from endoreg_db.services.jobs.report_llm_jobs import dispatch_report_llm_import

    job = failed_job(context)
    job.status = UploadJob.Status.PROCESSING
    job.error_code = UploadJob.ErrorCode.NONE
    job.last_attempt_at = timezone.now() - timedelta(minutes=2)
    job.save()
    update_import_processing_stack(job.pk, ImportProcessingEvent.VALIDATE)

    def publish_task(**kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(id=kwargs["task_id"])

    publish = Mock(side_effect=publish_task)
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery")
    monkeypatch.setattr(tasks.run_report_llm_import_task, "apply_async", publish)
    first = dispatch_report_llm_import(upload_job_id=str(job.pk))
    assert first.status == "queued"
    assert recover_persisted_import_stacks() == 1
    resumed = dispatch_report_llm_import(
        upload_job_id=str(job.pk), resume_existing=True
    )
    assert resumed.status == "queued"
    assert resumed.job_id == first.job_id and resumed.task_id == first.task_id
    assert ReportLlmInferenceJob.objects.filter(upload_job=job).count() == 1
    assert publish.call_count == 2
    assert publish.call_args.kwargs["task_id"] == first.task_id


def test_report_claim_and_normalized_source_binding_commit_together(
    tracked: tuple[ImportContext, UploadJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, job = tracked
    if ctx.current_report is None:
        pytest.skip("Report-specific content claim")
    from endoreg_db.import_files import report_import_service

    service = report_import_service.ReportImportService.__new__(
        report_import_service.ReportImportService
    )
    service.lifecycle = None
    update = report_import_service.update_import_processing_stack

    def fail_after_binding(*args: object, **kwargs: object) -> None:
        raise RuntimeError("binding failed")

    monkeypatch.setattr(
        report_import_service, "update_import_processing_stack", fail_after_binding
    )
    with pytest.raises(RuntimeError, match="binding failed"):
        service._claim_import(ctx)
    assert not ReportImportAttempt.objects.filter(content_hash=ctx.file_hash).exists()
    monkeypatch.setattr(report_import_service, "update_import_processing_stack", update)
    fence = service._claim_import(ctx)
    job.refresh_from_db()
    assert fence.content_hash == ctx.file_hash
    assert (
        ImportProcessingStack.model_validate(job.processing_stack).source_sha256
        == ctx.file_hash
    )
