from __future__ import annotations

from endoreg_db.services.hub.upload_job_state_machine import (
    mark_upload_job_error,
)

# Direct lifecycle boundary coverage is intentional.
# pyright: reportPrivateUsage=false

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from pytest import MonkeyPatch

from endoreg_db.config.env import EnvironmentValueError
from endoreg_db.models import Center, RawPdfFile, ReportLlmInferenceJob, UploadJob
from endoreg_db.schemas.report_llm import ReportLlmReimportRequestPayload
from endoreg_db.services.jobs.report_llm_jobs import (
    dispatch_report_llm_import,
    dispatch_report_llm_reimport,
    get_report_llm_dispatch_delay_seconds,
    get_report_llm_job_mode,
    report_llm_job_payload,
)
from endoreg_db.services.raw_pdf_files import ProcessedReportIntegrityError
from endoreg_db.import_files.report_import_service import ReportImportService
from endoreg_db.services.reports.import_fencing import (
    acquire_report_import_fence,
    report_import_finalization_guard,
)

pytestmark = pytest.mark.django_db


def test_report_llm_job_mode_rejects_unsupported_value(
    monkeypatch: MonkeyPatch,
) -> None:
    raw_value = "sensitive-invalid-report-llm-mode"
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", raw_value)

    with pytest.raises(EnvironmentValueError) as error:
        get_report_llm_job_mode()

    assert error.value.key == "REPORT_LLM_JOB_MODE"
    assert raw_value not in str(error.value)


def test_report_llm_dispatch_delay_rejects_negative_value(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("REPORT_LLM_DISPATCH_DELAY_SECONDS", "-1")

    with pytest.raises(EnvironmentValueError) as error:
        get_report_llm_dispatch_delay_seconds()

    assert error.value.key == "REPORT_LLM_DISPATCH_DELAY_SECONDS"


@pytest.fixture
def center() -> Center:
    return Center.objects.create(name="Report LLM Job Test Center")


def _make_report(center: Center) -> RawPdfFile:
    return RawPdfFile.objects.create(
        center=center,
        pdf_hash="report-llm-reimport-hash",
        file="reports/report-llm-reimport.pdf",
    )


def _make_upload_job(center: Center) -> UploadJob:
    return UploadJob.objects.create(
        file=SimpleUploadedFile(
            name="report-import.pdf",
            content=b"%PDF-1.4\n%%EOF\n",
            content_type="application/pdf",
        ),
        content_type="application/pdf",
        source_center=center,
        source_system="test",
        processing_provenance={"entrypoint": "test"},
    )


@pytest.mark.parametrize("complete", [False, True])
def test_import_callback_rejects_cross_center_report_without_binding_job(
    center: Center, complete: bool
) -> None:
    from endoreg_db.services.jobs.report_llm_jobs import _ReportJobLifecycle

    report = _make_report(center)
    upload = _make_upload_job(Center.objects.create(name="Other upload center"))
    job = ReportLlmInferenceJob.objects.create(
        upload_job=upload,
        operation=ReportLlmInferenceJob.OPERATION_IMPORT,
        config={"kind": "report_llm_import", "queue": "pipeline"},
    )
    before = ReportLlmInferenceJob.objects.values().get(pk=job.pk)
    lifecycle = _ReportJobLifecycle(job, reimport=False)
    with pytest.raises(ValueError, match="different center"):
        if complete:
            lifecycle.succeeded(report, reused=True)
        else:
            lifecycle.started(report)
    assert ReportLlmInferenceJob.objects.values().get(pk=job.pk) == before
    upload.refresh_from_db()
    assert upload.status == UploadJob.Status.PENDING
    assert upload.sensitive_meta is None


def test_report_reimport_dispatches_to_pipeline_queue(
    monkeypatch: MonkeyPatch, center: Center
) -> None:
    report = _make_report(center)
    captured: dict[str, object] = {}

    def apply_async(*args: object, **kwargs: object) -> SimpleNamespace:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(id="report-llm-reimport-task")

    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery")
    monkeypatch.setenv("CELERY_PIPELINE_QUEUE", "pipeline")
    monkeypatch.setattr(
        "endoreg_db.tasks.run_report_llm_reimport_task.apply_async",
        apply_async,
    )

    result = dispatch_report_llm_reimport(
        report_id=report.pk,
        payload=ReportLlmReimportRequestPayload(retry=False),
    )

    assert result.status == "queued"
    assert result.operation == ReportLlmInferenceJob.OPERATION_REIMPORT
    assert result.queue == "pipeline"
    assert result.task_id == "report-llm-reimport-task"
    assert result.poll_url is not None
    assert result.poll_url.endswith(f"/llm-jobs/{result.job_id}/")
    captured_kwargs = cast(dict[str, object], captured["kwargs"])
    assert captured_kwargs["queue"] == "pipeline"
    assert captured_kwargs["routing_key"] == "pipeline"
    job = ReportLlmInferenceJob.objects.get(pdf=report)
    assert job.config["request_payload"] == {"retry": False}


def test_report_reimport_duplicate_is_idempotent(
    monkeypatch: MonkeyPatch, center: Center
) -> None:
    report = _make_report(center)
    existing = ReportLlmInferenceJob.objects.create(
        pdf=report,
        operation=ReportLlmInferenceJob.OPERATION_REIMPORT,
        status=ReportLlmInferenceJob.STATUS_QUEUED,
        task_id="already-queued-task",
        queue="llm_inference",
        config={"kind": "report_llm_reimport", "queue": "llm_inference"},
    )
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery")

    result = dispatch_report_llm_reimport(
        report_id=report.pk,
        payload=ReportLlmReimportRequestPayload(),
    )

    assert result.status == "already_queued"
    assert result.task_id == existing.task_id
    assert result.job_id == existing.job_key


def test_report_reimport_recovers_stale_job(
    monkeypatch: MonkeyPatch, center: Center
) -> None:
    report = _make_report(center)
    existing = ReportLlmInferenceJob.objects.create(
        pdf=report,
        operation=ReportLlmInferenceJob.OPERATION_REIMPORT,
        status=ReportLlmInferenceJob.STATUS_RUNNING,
        task_id="stale-task",
        queue="llm_inference",
        config={"kind": "report_llm_reimport", "queue": "llm_inference"},
    )
    ReportLlmInferenceJob.objects.filter(pk=existing.pk).update(
        updated_at=timezone.now() - timedelta(hours=8)
    )
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "inline")

    def run_reimport(_job_id: int) -> bool:
        return True

    monkeypatch.setattr(
        "endoreg_db.services.jobs.report_llm_jobs._run_report_llm_reimport_job",
        run_reimport,
    )

    result = dispatch_report_llm_reimport(
        report_id=report.pk,
        payload=ReportLlmReimportRequestPayload(),
    )

    existing.refresh_from_db()
    assert existing.status == ReportLlmInferenceJob.STATUS_FAILURE
    assert result.status == "completed"


@pytest.mark.parametrize("llm_enabled", ["true", "false"])
def test_report_upload_import_dispatches_to_pipeline_queue(
    monkeypatch: MonkeyPatch, center: Center, llm_enabled: str
) -> None:
    upload_job = _make_upload_job(center)
    captured_kwargs: dict[str, object] = {}

    def apply_async(*_args: object, **kwargs: object) -> SimpleNamespace:
        captured_kwargs.update(kwargs)
        return SimpleNamespace(id="report-llm-import-task")

    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery")
    monkeypatch.setenv("LLM_ENABLED", llm_enabled)
    monkeypatch.setenv("CELERY_PIPELINE_QUEUE", "pipeline")
    monkeypatch.setattr(
        "endoreg_db.tasks.run_report_llm_import_task.apply_async",
        apply_async,
    )

    result = dispatch_report_llm_import(upload_job_id=str(upload_job.pk), payload={})

    assert result.status == "queued"
    assert result.operation == ReportLlmInferenceJob.OPERATION_IMPORT
    assert result.queue == "pipeline"
    assert captured_kwargs["queue"] == "pipeline"
    assert captured_kwargs["routing_key"] == "pipeline"
    assert result.report_id is None
    assert result.poll_url is None
    assert "/pdfs/0/" not in str(result.to_dict())
    assert ReportLlmInferenceJob.objects.filter(upload_job=upload_job).exists()


def test_eager_report_task_failure_is_not_logged_as_dispatch_failure(
    monkeypatch: MonkeyPatch,
    center: Center,
    caplog: pytest.LogCaptureFixture,
) -> None:
    upload_job = _make_upload_job(center)

    class InvalidPdfForTest(ValueError):
        pass

    def apply_async(*_args: object, **kwargs: object) -> SimpleNamespace:
        task_args = cast(tuple[str], kwargs["args"])
        job = ReportLlmInferenceJob.objects.get(job_id=task_args[0])
        job.mark_failure("invalid PDF")
        mark_upload_job_error(
            upload_job,
            "invalid PDF",
            error_code=UploadJob.ErrorCode.INVALID_INPUT,
        )
        raise InvalidPdfForTest("invalid PDF")

    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery")
    monkeypatch.setattr(
        "endoreg_db.tasks.run_report_llm_import_task.apply_async",
        apply_async,
    )

    with caplog.at_level(
        "ERROR",
        logger="endoreg_db.services.jobs.report_llm_jobs",
    ):
        result = dispatch_report_llm_import(
            upload_job_id=str(upload_job.pk),
            payload={"retry": False},
        )

    assert result.status == "failed"
    structured_events = [
        getattr(record, "structured_event", {}) for record in caplog.records
    ]
    event = next(
        item
        for item in structured_events
        if item.get("event") == "report_llm.task_execution_failed"
    )
    assert event["job_id"] == result.job_id
    assert event["content_hash"] == upload_job.content_hash
    assert event["failure_class"] == "InvalidPdfForTest"
    assert event["retryable"] is False
    assert not any(
        item.get("event") == "report_llm.dispatch_failed" for item in structured_events
    )


@pytest.mark.parametrize("explicit_inline", [False, True])
def test_report_upload_import_inline_returns_report_poll_url_after_completion(
    monkeypatch: MonkeyPatch,
    center: Center,
    explicit_inline: bool,
) -> None:
    upload_job = _make_upload_job(center)
    report = RawPdfFile.objects.create(
        center=center,
        pdf_hash="b" * 64,
        file=SimpleUploadedFile(
            name="completed-report-import.pdf",
            content=b"%PDF-1.4\n%%EOF\n",
            content_type="application/pdf",
        ),
    )
    state = report.get_or_create_state()
    from endoreg_db.services.media.state import update_media_state

    update_media_state(
        state,
        changes={
            "anonymized": True,
            "sensitive_meta_processed": True,
            "processed_file_sha256": "a" * 64,
        },
    )

    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery" if explicit_inline else "inline")

    def fake_import_and_anonymize(
        service: ReportImportService, **_kwargs: object
    ) -> RawPdfFile:
        assert service.lifecycle is not None
        assert _kwargs["center_key"] == center.center_key
        fence = acquire_report_import_fence(report.pdf_hash)
        from lx_dtypes.models.contracts.report_anonymization import (
            ReportExtractionReceipt,
            ReportExtractionEvidence,
        )

        report.raw_meta = {
            "report_extraction_receipt": ReportExtractionReceipt(
                attempt_id=fence.owner_id.hex,
                source_sha256=report.pdf_hash,
                staged_artifact_sha256="a" * 64,
                extraction_evidence=ReportExtractionEvidence(
                    outcome="empty",
                    backend="configured_llm",
                    finding_count=0,
                    provider_attempted=True,
                ),
            ).model_dump(mode="json")
        }
        report.save(update_fields=["raw_meta"])
        with report_import_finalization_guard(fence):
            service.lifecycle.succeeded(report)
        return report

    monkeypatch.setattr(
        "endoreg_db.services.jobs.report_llm_jobs.ReportImportService.import_and_anonymize",
        fake_import_and_anonymize,
    )

    def fake_require_usable_completed_report(
        *_args: object,
        **_kwargs: object,
    ) -> str:
        return "a" * 64

    monkeypatch.setattr(
        "endoreg_db.services.jobs.report_llm_jobs.require_reusable_completed_report",
        fake_require_usable_completed_report,
    )

    monkeypatch.setattr(
        "endoreg_db.services.reports.completion.require_usable_completed_report",
        fake_require_usable_completed_report,
    )
    result = dispatch_report_llm_import(
        upload_job_id=str(upload_job.pk), payload={}, execute_inline=explicit_inline
    )

    assert result.status == "completed", result.reason
    assert result.report_id == report.pk
    assert (
        result.poll_url
        == f"/endoreg-api/media/pdfs/{report.pk}/llm-jobs/{result.job_id}/"
    )

    job = ReportLlmInferenceJob.objects.get(upload_job=upload_job)
    assert getattr(job, "pdf_id") == report.pk
    assert report_llm_job_payload(job)["report_id"] == report.pk
    assert job.result["anonymized"] is True
    assert job.result["processed_file_sha256"] == "a" * 64
    upload_job.refresh_from_db()
    assert upload_job.status == UploadJob.Status.ANONYMIZED


def test_report_upload_import_does_not_publish_success_without_usable_artifact(
    monkeypatch: MonkeyPatch,
    center: Center,
) -> None:
    upload_job = _make_upload_job(center)
    report = RawPdfFile.objects.create(
        center=center,
        pdf_hash="c" * 64,
        file=SimpleUploadedFile(
            name="unusable-report-import.pdf",
            content=b"%PDF-1.4\n%%EOF\n",
            content_type="application/pdf",
        ),
    )
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "inline")

    def fake_import(service: ReportImportService, **_kwargs: object) -> RawPdfFile:
        from endoreg_db.services.reports.import_fencing import (
            report_import_mutation_guard,
        )

        assert service.lifecycle is not None
        fence = acquire_report_import_fence(report.pdf_hash)
        with report_import_mutation_guard(fence):
            service.lifecycle.started(report)
        try:
            with report_import_finalization_guard(fence):
                service.lifecycle.succeeded(report)
        except ProcessedReportIntegrityError as exc:
            with report_import_mutation_guard(fence):
                service.lifecycle.failed(report, exc)
            raise
        return report

    monkeypatch.setattr(
        "endoreg_db.services.jobs.report_llm_jobs.ReportImportService.import_and_anonymize",
        fake_import,
    )

    def fail_completion(*_args: object, **_kwargs: object) -> str:
        raise ProcessedReportIntegrityError("processed report missing")

    monkeypatch.setattr(
        "endoreg_db.services.jobs.report_llm_jobs.require_reusable_completed_report",
        fail_completion,
    )

    result = dispatch_report_llm_import(upload_job_id=str(upload_job.pk), payload={})

    assert result.status == "failed"
    upload_job.refresh_from_db()
    assert upload_job.status == UploadJob.Status.ERROR
    assert "processed report missing" in upload_job.error_detail


def test_corrupted_pdf_is_quarantined_as_non_retryable_invalid_input(
    monkeypatch: MonkeyPatch,
    center: Center,
) -> None:
    upload_job = UploadJob.objects.create(
        file=SimpleUploadedFile(
            name="corrupted-report.pdf",
            content=b"%PDF-1.4 topology ingest",
            content_type="application/pdf",
        ),
        content_type="application/pdf",
        source_center=center,
        source_system="test",
        processing_provenance={"entrypoint": "test"},
    )
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "inline")

    result = dispatch_report_llm_import(
        upload_job_id=str(upload_job.pk),
        payload={"retry": False},
    )

    assert result.status == "failed"
    upload_job.refresh_from_db()
    assert upload_job.status == UploadJob.Status.ERROR
    assert upload_job.error_code == UploadJob.ErrorCode.INVALID_INPUT
    assert upload_job.storage_class == UploadJob.StorageClass.QUARANTINE
    assert upload_job.retryable is False
    assert upload_job.next_retry_at is None
    assert upload_job.file
    assert ReportLlmInferenceJob.objects.filter(upload_job=upload_job).count() == 1


@pytest.mark.parametrize("reimport", [True, False])
@pytest.mark.parametrize("database_outage", [True, False])
def test_losing_report_delivery_leaves_job_and_metadata_unchanged(
    monkeypatch: MonkeyPatch,
    center: Center,
    reimport: bool,
    database_outage: bool,
) -> None:
    from unittest.mock import Mock
    from endoreg_db.services.jobs import report_llm_jobs
    from endoreg_db.services.reports.import_fencing import ReportImportBusyError

    report = _make_report(center)
    upload = _make_upload_job(center)
    job = ReportLlmInferenceJob.objects.create(
        pdf=report if reimport else None,
        upload_job=None if reimport else upload,
        operation="reimport" if reimport else "import",
        status=ReportLlmInferenceJob.STATUS_QUEUED,
        config={
            "kind": "report_llm_reimport" if reimport else "report_llm_import",
            "queue": "pipeline",
        },
    )
    before = ReportLlmInferenceJob.objects.values().get(pk=job.pk)
    from django.db import OperationalError

    error_type = OperationalError if database_outage else ReportImportBusyError
    clear = Mock()
    monkeypatch.setattr(report_llm_jobs, "_clear_existing_sensitive_meta", clear)
    from contextlib import nullcontext
    from pathlib import Path

    monkeypatch.setattr(
        report_llm_jobs,
        "ensure_local_file",
        Mock(return_value=nullcontext(Path("report.pdf"))),
    )
    monkeypatch.setattr(
        ReportImportService,
        "import_and_anonymize",
        Mock(side_effect=error_type("unavailable ownership")),
    )
    with pytest.raises(error_type):
        if reimport:
            report_llm_jobs._run_report_llm_reimport_job(job.job_key)
        else:
            report_llm_jobs._run_report_llm_import_job(job.job_key)
    clear.assert_not_called()
    assert ReportLlmInferenceJob.objects.values().get(pk=job.pk) == before
    upload.refresh_from_db()
    assert upload.status == UploadJob.Status.PENDING


@pytest.mark.parametrize("superseded", [False, True])
def test_reimport_metadata_reset_is_owned_and_transactional(
    center: Center,
    superseded: bool,
) -> None:
    from endoreg_db.models import SensitiveMeta
    from endoreg_db.models.state.report_import_attempt import ReportImportAttempt
    from endoreg_db.services.jobs.report_llm_jobs import _ReportJobLifecycle
    from endoreg_db.services.reports.import_fencing import (
        StaleReportImportAttemptError,
        report_import_mutation_guard,
    )

    report = _make_report(center)
    report.pdf_hash = "d" * 64
    meta = SensitiveMeta.objects.create(center=center)
    report.sensitive_meta = meta
    report.save(update_fields=["pdf_hash", "sensitive_meta"])
    job = ReportLlmInferenceJob.objects.create(
        pdf=report,
        operation=ReportLlmInferenceJob.OPERATION_REIMPORT,
        config={"kind": "report_llm_reimport", "queue": "pipeline"},
    )
    lifecycle = _ReportJobLifecycle(job, reimport=True)
    fence = acquire_report_import_fence(report.pdf_hash)
    if superseded:
        ReportImportAttempt.objects.filter(content_hash=report.pdf_hash).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1),
        )
        acquire_report_import_fence(report.pdf_hash)
    with pytest.raises(StaleReportImportAttemptError if superseded else ValueError):
        with report_import_mutation_guard(fence):
            lifecycle.started(report)
            assert not SensitiveMeta.objects.filter(pk=meta.pk).exists()
            raise ValueError("later preparation failed")
    report.refresh_from_db()
    job.refresh_from_db()
    assert report.sensitive_meta_id == meta.pk
    assert SensitiveMeta.objects.filter(pk=meta.pk).exists()
    assert job.status == ReportLlmInferenceJob.STATUS_QUEUED


@pytest.mark.parametrize("reimport", [False, True])
def test_identity_review_preserves_report_source_and_blocks_recovery(
    center: Center, reimport: bool, tmp_path: Path
) -> None:
    from endoreg_db.services.hub.ingest import (
        _handle_watcher_handoff_failure,
        _reuse_watcher_upload_job,
        _run_watcher_upload_job_inline,
        start_upload_job_processing,
    )
    from endoreg_db.services.hub.upload_job_state_machine import (
        admit_upload_job_recovery,
    )
    from endoreg_db.services.jobs.report_llm_jobs import _ReportJobLifecycle
    from endoreg_db.services.secret_rotation.identity import IdentityReviewRequired

    report = _make_report(center)
    upload = _make_upload_job(center)
    upload.content_hash = report.pdf_hash
    upload.save(update_fields=["content_hash"])
    job = ReportLlmInferenceJob.objects.create(
        pdf=report if reimport else None,
        upload_job=None if reimport else upload,
        operation=ReportLlmInferenceJob.OPERATION_REIMPORT
        if reimport
        else ReportLlmInferenceJob.OPERATION_IMPORT,
        config={
            "kind": "report_llm_reimport" if reimport else "report_llm_import",
            "queue": "pipeline",
        },
    )
    lifecycle = _ReportJobLifecycle(job, reimport=reimport)
    lifecycle.started(report)
    error = IdentityReviewRequired("Identity evidence requires review")
    lifecycle.failed(report, error)
    upload.refresh_from_db()
    assert upload.error_code == UploadJob.ErrorCode.IDENTITY_REVIEW_REQUIRED
    assert upload.status == UploadJob.Status.ERROR
    assert not upload.retryable and upload.next_retry_at is None
    assert not admit_upload_job_recovery(upload, "retry", delay_seconds=1)
    with pytest.raises(RuntimeError, match="Identity evidence requires review"):
        start_upload_job_processing(upload_job=upload)
    upload.refresh_from_db()
    assert upload.error_code == UploadJob.ErrorCode.IDENTITY_REVIEW_REQUIRED
    watched_path = tmp_path / "report.pdf"
    assert (
        _reuse_watcher_upload_job(
            upload_job=upload, created=False, watched_path=watched_path
        )
        == upload
    )
    assert (
        _run_watcher_upload_job_inline(
            upload_job=upload,
            watched_path=watched_path,
            normalized_type="report",
            source_center=center,
        )
        == upload
    )
    assert (
        _handle_watcher_handoff_failure(
            upload_job=upload,
            watched_path=watched_path,
            normalized_type="report",
            source_center=center,
            effective_processor_name=None,
            exc=error,
        )
        == upload
    )
    upload.refresh_from_db()
    assert upload.retry_count == 0
    assert upload.file.name and upload.file.storage.exists(upload.file.name)


@pytest.mark.parametrize(
    ("change", "tampered"),
    [
        ({}, False),
        ({"last_name": "Other"}, False),
        ({"examination_date": "2026-09-22"}, False),
        ({}, True),
    ],
)
def test_reimport_keeps_identity_evidence_through_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, str],
    tampered: bool,
) -> None:
    from django.test import override_settings
    from endoreg_db.models import SensitiveMeta
    from endoreg_db.services.jobs.report_llm_jobs import _ReportJobLifecycle
    from tests.import_files.test_report_anonymization_contract import (
        _persistence_result,
    )
    from endoreg_db.import_files.processing.report_processing.report_anonymization import (
        persist_report_anonymization_result,
    )
    from endoreg_db.services.secret_rotation.identity import IdentityReviewRequired
    from tests.conftest import gen_salt_pair
    from tests.services.test_identity_salt_rotation import make_identity
    from tests.services.test_secret_rotation import write_ring

    _, old = gen_salt_pair()
    _, new = gen_salt_pair()
    with override_settings(DJANGO_SALT=old.decode()):
        original = make_identity()
    assert original.center is not None
    report = _make_report(original.center)
    report.sensitive_meta = original
    report.save(update_fields=["sensitive_meta"])
    job = ReportLlmInferenceJob.objects.create(
        pdf=report,
        operation=ReportLlmInferenceJob.OPERATION_REIMPORT,
        config={"kind": "report_llm_reimport", "queue": "pipeline"},
    )
    before = report.text
    if tampered:
        SensitiveMeta.objects.filter(pk=original.pk).update(
            identity_fingerprint="0" * 64
        )
        old, new = new, old
    ring = write_ring(tmp_path, new, (old,), kind="identity")
    monkeypatch.setenv("DJANGO_IDENTITY_SALT_KEYRING_FILE", str(ring))
    _ReportJobLifecycle(job, reimport=True).started(report)
    report.refresh_from_db()
    assert report.sensitive_meta_id == original.pk
    result = _persistence_result(
        original_text="new",
        anonymized_text="new-anon",
        extracted_metadata={
            "first_name": "Ada",
            "last_name": "Lovelace",
            "dob": "1980-01-02",
            "examination_date": "2026-09-21",
            **change,
        },
    )
    rejected = bool(change) or tampered
    if rejected:
        with pytest.raises(IdentityReviewRequired):
            persist_report_anonymization_result(report_id=report.pk, result=result)
    else:
        persist_report_anonymization_result(report_id=report.pk, result=result)
    report.refresh_from_db()
    current = SensitiveMeta.objects.get(pk=original.pk)
    assert report.sensitive_meta_id == original.pk
    assert current.pseudo_patient_id == original.pseudo_patient_id
    assert current.pseudo_examination_id == original.pseudo_examination_id
    assert (current.patient_hash == original.patient_hash) == rejected
    if tampered:
        assert current.identity_fingerprint == "0" * 64
    assert report.text == (before if rejected else "new")
