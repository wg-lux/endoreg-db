from __future__ import annotations

import json

# Direct boundary coverage intentionally exercises the task/lifecycle adapters.
# pyright: reportPrivateUsage=false
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from lx_dtypes.models.contracts.report_anonymization import (
    ReportExtractionEvidence,
    ReportExtractionReceipt,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.pdf.report_llm_job import ReportLlmInferenceJob
from endoreg_db.models.state.report_import_attempt import ReportImportAttempt
from endoreg_db.schemas.report_llm import ReportImportAttemptReference
from endoreg_db.services.jobs import report_llm_jobs
from endoreg_db.services.reports.completion import (
    ReportCompletionUnverifiedError,
    report_completion_projection,
    require_report_job_completion,
)
from endoreg_db.services.reports.import_fencing import (
    acquire_report_import_fence,
    mark_report_import_fence_failed,
    report_import_finalization_guard,
)

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("offset", "canonical_succeeded", "job_succeeded", "expected"),
    [
        (0, False, False, "current"),
        (-1, True, True, "published"),
        (-1, True, False, "superseded"),
        (-1, False, True, "superseded"),
        (1, True, True, "superseded"),
    ],
)
def test_native_attempt_projection_preserves_exact_fencing_order(
    offset: int, canonical_succeeded: bool, job_succeeded: bool, expected: str
) -> None:
    canonical_token = 2**100

    assert (
        native.project_report_completion_attempt(
            canonical_token + offset,
            canonical_token,
            canonical_succeeded,
            job_succeeded,
        )
        == expected
    )


@pytest.mark.parametrize("processed_digest", [None, "c" * 64, "\ud800"])
def test_native_receipt_projection_refuses_unmatched_result_digest(
    processed_digest: str | None,
) -> None:
    receipt = ("a" * 64, "a" * 32, "b" * 64)

    assert (
        native.project_report_completion_extraction(
            "published", True, processed_digest, receipt, receipt
        )
        == "invalid"
    )


@pytest.fixture
def completed_job(monkeypatch: pytest.MonkeyPatch) -> ReportLlmInferenceJob:
    report = RawPdfFile.objects.create(
        center=Center.objects.create(name=f"completion-{uuid.uuid4().hex}"),
        pdf_hash="a" * 64,
        file="synthetic.pdf",
    )
    fence = acquire_report_import_fence(report.pdf_hash)
    receipt = ReportExtractionReceipt(
        attempt_id=fence.owner_id.hex,
        source_sha256=report.pdf_hash,
        staged_artifact_sha256="b" * 64,
        extraction_evidence=ReportExtractionEvidence(
            outcome="fallback",
            backend="spacy_regex",
            finding_count=0,
            provider_attempted=False,
        ),
    )
    report.raw_meta = {"report_extraction_receipt": receipt.model_dump(mode="json")}
    report.save(update_fields=["raw_meta"])
    reference = ReportImportAttemptReference(
        content_hash=report.pdf_hash,
        fencing_token=fence.fencing_token,
        owner_id=fence.owner_id.hex,
        extraction_attempt_id=receipt.attempt_id,
        staged_artifact_sha256=receipt.staged_artifact_sha256,
    )
    with report_import_finalization_guard(fence):
        job = ReportLlmInferenceJob.objects.create(
            pdf=report,
            status=ReportLlmInferenceJob.STATUS_SUCCESS,
            config={"kind": "report_llm_reimport", "queue": "pipeline"},
            result={
                "attempt_reference": reference.model_dump(mode="json"),
                "processed_file_sha256": "b" * 64,
            },
        )
    monkeypatch.setattr(
        "endoreg_db.services.reports.completion.require_usable_completed_report",
        Mock(return_value="b" * 64),
    )
    return job


def test_duplicate_completion_projects_native_state_without_mutation(
    completed_job: ReportLlmInferenceJob,
) -> None:
    before = ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk)
    assert report_llm_jobs._run_report_llm_reimport_job(completed_job.job_key)
    assert ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk) == before
    evidence = report_completion_projection(completed_job)
    assert evidence.attempt == "current"
    assert evidence.canonical_status == ReportImportAttempt.STATUS_SUCCEEDED
    assert evidence.extraction == "validated"
    assert report_llm_jobs.report_llm_job_payload(completed_job)[
        "completion_evidence"
    ] == evidence.model_dump(mode="json")


def test_successful_reuse_preserves_previous_published_completion(
    completed_job: ReportLlmInferenceJob,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = completed_job.pdf
    assert report is not None
    original = ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk)
    reused_job = ReportLlmInferenceJob.objects.create(
        pdf=report,
        config={"kind": "report_llm_reimport", "queue": "pipeline"},
    )
    monkeypatch.setattr(
        report_llm_jobs,
        "require_reusable_completed_report",
        Mock(return_value="b" * 64),
    )
    fence = acquire_report_import_fence(report.pdf_hash)
    with report_import_finalization_guard(fence):
        report_llm_jobs._ReportJobLifecycle(reused_job, reimport=True).succeeded(
            report, reused=True
        )
    reused_job.refresh_from_db()
    require_report_job_completion(reused_job)
    assert report_completion_projection(reused_job).attempt == "current"
    assert report_completion_projection(completed_job).attempt == "published"
    assert report_llm_jobs._run_report_llm_reimport_job(completed_job.job_key)
    assert ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk) == original


def test_same_display_name_center_cannot_claim_existing_success(
    completed_job: ReportLlmInferenceJob,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.report_import_service as service_module

    report = completed_job.pdf
    assert report is not None and report.center is not None
    other = Center.objects.create(name=report.center.name, center_key="other-owner")
    source = tmp_path / "redelivery.pdf"
    source.touch()
    monkeypatch.setattr(service_module, "validate_directories", Mock())
    monkeypatch.setattr(service_module, "ReportAnonymizer", Mock())
    monkeypatch.setattr(
        service_module.ProcessingHistory,
        "has_history_for_hash",
        Mock(return_value=True),
    )
    monkeypatch.setattr(
        service_module, "get_raw_pdf_by_content_hash", Mock(return_value=report)
    )
    service = service_module.ReportImportService()
    ctx = service._create_import_context(
        source, other.name, center_key=other.center_key
    )
    ctx.file_hash = report.pdf_hash
    before = ReportImportAttempt.objects.values().get(pk=report.pdf_hash)
    with pytest.raises(ValueError, match="different center"):
        service._get_existing_completed_report(ctx)
    assert ReportImportAttempt.objects.values().get(pk=report.pdf_hash) == before
    require_report_job_completion(completed_job)


@pytest.mark.parametrize("changed", ["receipt", "artifact", "missing_receipt"])
def test_later_success_cannot_validate_changed_publication(
    completed_job: ReportLlmInferenceJob,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    report = completed_job.pdf
    assert report is not None
    fence = acquire_report_import_fence(report.pdf_hash)
    with report_import_finalization_guard(fence):
        if changed == "receipt":
            receipt = ReportExtractionReceipt.model_validate_json(
                json.dumps((report.raw_meta or {})["report_extraction_receipt"])
            )
            report.raw_meta = {
                "report_extraction_receipt": receipt.model_copy(
                    update={"attempt_id": fence.owner_id.hex}
                ).model_dump(mode="json")
            }
            report.save(update_fields=["raw_meta"])
        elif changed == "missing_receipt":
            report.raw_meta = {}
            report.save(update_fields=["raw_meta"])
        else:
            monkeypatch.setattr(
                "endoreg_db.services.reports.completion.require_usable_completed_report",
                Mock(return_value="c" * 64),
            )
    with pytest.raises(ReportCompletionUnverifiedError):
        require_report_job_completion(completed_job)


@pytest.mark.parametrize(
    "defect",
    [
        "legacy",
        "missing_attempt",
        "superseded",
        "failed",
        "receipt_missing",
        "receipt_changed",
        "result_artifact_changed",
        "future_reference",
    ],
)
def test_unverified_delivery_preserves_historical_success(
    completed_job: ReportLlmInferenceJob, defect: str
) -> None:
    report = completed_job.pdf
    assert report is not None
    if defect == "legacy":
        completed_job.result = {"processed_file_sha256": "b" * 64}
        completed_job.save(update_fields=["result"])
    elif defect == "missing_attempt":
        ReportImportAttempt.objects.filter(pk=report.pdf_hash).delete()
    elif defect in {"superseded", "failed"}:
        newer = acquire_report_import_fence(report.pdf_hash)
        if defect == "failed":
            assert mark_report_import_fence_failed(newer)
    elif defect == "receipt_missing":
        report.raw_meta = {}
        report.save(update_fields=["raw_meta"])
    elif defect == "receipt_changed":
        payload = dict(report.raw_meta or {})
        receipt = ReportExtractionReceipt.model_validate_json(
            json.dumps(payload["report_extraction_receipt"])
        )
        payload["report_extraction_receipt"] = receipt.model_copy(
            update={"staged_artifact_sha256": "c" * 64}
        ).model_dump(mode="json")
        report.raw_meta = payload
        report.save(update_fields=["raw_meta"])
    elif defect == "future_reference":
        from endoreg_db.schemas.report_llm import ReportLlmJobResult

        result = ReportLlmJobResult.model_validate(completed_job.result)
        assert result.attempt_reference is not None
        reference = result.attempt_reference.model_copy(
            update={"fencing_token": result.attempt_reference.fencing_token + 1}
        )
        completed_job.result = result.model_copy(
            update={"attempt_reference": reference}
        ).model_dump(mode="json", exclude_none=True)
        completed_job.save(update_fields=["result"])
    else:
        result = dict(completed_job.result)
        result["processed_file_sha256"] = "c" * 64
        completed_job.result = result
        completed_job.save(update_fields=["result"])
    before = ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk)
    with pytest.raises(ReportCompletionUnverifiedError):
        report_llm_jobs._run_report_llm_reimport_job(completed_job.job_key)
    assert ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk) == before
    assert (
        report_llm_jobs.report_llm_job_payload(completed_job)["status"]
        == ReportLlmInferenceJob.STATUS_SUCCESS
    )


def test_completion_refusal_is_not_retried_or_recorded_as_handoff_failure(
    completed_job: ReportLlmInferenceJob,
) -> None:
    from endoreg_db.tasks import _run_report_task

    error = ReportCompletionUnverifiedError("legacy evidence")
    task = Mock()
    before = ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk)
    with pytest.raises(ReportCompletionUnverifiedError):
        _run_report_task(task, completed_job.job_key, Mock(side_effect=error))
    task.retry.assert_not_called()
    report_llm_jobs._record_celery_handoff_failure(
        job=completed_job,
        operation="report_llm_reimport",
        content_hash="a" * 64,
        retryable=False,
        exc=error,
    )
    assert ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk) == before


@pytest.mark.parametrize("reused", [False, True])
def test_legacy_reuse_is_explicit_and_fresh_missing_receipt_cannot_publish(
    completed_job: ReportLlmInferenceJob,
    monkeypatch: pytest.MonkeyPatch,
    reused: bool,
) -> None:
    report = completed_job.pdf
    assert report is not None
    report.raw_meta = {}
    report.save(update_fields=["raw_meta"])
    job = ReportLlmInferenceJob.objects.create(
        pdf=report,
        status=ReportLlmInferenceJob.STATUS_QUEUED,
        config={"kind": "report_llm_reimport", "queue": "pipeline"},
    )
    monkeypatch.setattr(
        report_llm_jobs,
        "require_reusable_completed_report",
        Mock(return_value="b" * 64),
    )
    lifecycle = report_llm_jobs._ReportJobLifecycle(job, reimport=True)
    fence = acquire_report_import_fence(report.pdf_hash)
    if reused:
        with report_import_finalization_guard(fence):
            lifecycle.succeeded(report, reused=True)
        job.refresh_from_db()
        require_report_job_completion(job)
        assert report_completion_projection(job).extraction == "legacy_unverified"
        from endoreg_db.schemas.report_llm import ReportLlmJobResult

        reference = ReportLlmJobResult.model_validate(job.result).attempt_reference
        assert reference is not None and reference.reused
    else:
        with (
            pytest.raises(ReportCompletionUnverifiedError),
            report_import_finalization_guard(fence),
        ):
            lifecycle.succeeded(report)
        job.refresh_from_db()
        assert job.status == ReportLlmInferenceJob.STATUS_QUEUED
        assert (
            ReportImportAttempt.objects.get(pk=report.pdf_hash).status
            == ReportImportAttempt.STATUS_ACTIVE
        )


@pytest.mark.parametrize("retry", [False, True])
def test_stale_queued_delivery_does_not_claim_a_new_epoch(
    completed_job: ReportLlmInferenceJob,
    monkeypatch: pytest.MonkeyPatch,
    retry: bool,
) -> None:
    from endoreg_db.import_files.context import ImportContext
    from endoreg_db.import_files.report_import_service import ReportImportService

    report = cast(RawPdfFile, completed_job.pdf)
    winner_before = ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk)
    attempt_before = ReportImportAttempt.objects.values().get(pk=report.pdf_hash)
    # This delivery read queued before the winner committed. The database now
    # contains the winning immutable result; its local object remains stale.
    stale_job = ReportLlmInferenceJob.objects.get(pk=completed_job.pk)
    stale_job.status = ReportLlmInferenceJob.STATUS_QUEUED
    stale_job.config = {
        "kind": "report_llm_reimport",
        "queue": "pipeline",
        "retry": retry,
    }
    monkeypatch.setattr(
        report_llm_jobs,
        "_get_report_llm_job",
        Mock(side_effect=[stale_job, completed_job]),
    )
    monkeypatch.setattr(
        report_llm_jobs,
        "ensure_local_file",
        Mock(return_value=nullcontext(Path("synthetic.pdf"))),
    )
    monkeypatch.setattr(ReportImportService, "_validate_ocr_runtime", Mock())

    def enter_pipeline(
        service: ReportImportService, **kwargs: object
    ) -> RawPdfFile | None:
        ctx = ImportContext(
            file_path=Path("synthetic.pdf"),
            center_name="test",
            file_type="report",
            file_hash=report.pdf_hash,
        )
        if retry:
            return service._run_owned_import(ctx, True)
        return service._reuse_completed_import(ctx, report)

    monkeypatch.setattr(ReportImportService, "import_and_anonymize", enter_pipeline)
    assert report_llm_jobs._run_report_llm_reimport_job(completed_job.job_key)
    assert (
        ReportLlmInferenceJob.objects.values().get(pk=completed_job.pk) == winner_before
    )
    assert (
        ReportImportAttempt.objects.values().get(pk=report.pdf_hash) == attempt_before
    )


def test_fresh_reference_rejects_previous_owner_receipt() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="claimed owner"):
        ReportImportAttemptReference(
            content_hash="a" * 64,
            fencing_token=1,
            owner_id="a" * 32,
            extraction_attempt_id="b" * 32,
            staged_artifact_sha256="c" * 64,
        )
