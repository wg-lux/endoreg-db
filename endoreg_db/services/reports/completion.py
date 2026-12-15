"""Read-only report completion evidence projected from the canonical native attempt."""

import json
from typing import cast

from django.db import transaction
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile

from pydantic import ValidationError
from lx_dtypes.models.contracts.report_anonymization import ReportExtractionReceipt

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.media.pdf.report_llm_job import ReportLlmInferenceJob
from endoreg_db.models.state.report_import_attempt import ReportImportAttempt
from endoreg_db.schemas.report_llm import (
    ReportCompletionProjection,
    ReportLlmJobResult,
)
from endoreg_db.services.raw_pdf_files import require_usable_completed_report


class ReportCompletionUnverifiedError(RuntimeError):
    """Delivery completion lacks current evidence; never mutate or retry history."""


def report_completion_projection(
    job: ReportLlmInferenceJob,
) -> ReportCompletionProjection:
    try:
        result = ReportLlmJobResult.model_validate(job.result or {})
    except ValidationError:
        return ReportCompletionProjection(attempt="invalid", extraction="invalid")
    reference = result.attempt_reference
    if reference is None:
        return ReportCompletionProjection(
            attempt="legacy_unverified"
            if job.status == ReportLlmInferenceJob.STATUS_SUCCESS
            else "not_recorded"
        )
    report = cast(RawPdfFile | None, job.pdf)
    if report is None or report.pdf_hash != reference.content_hash:
        return ReportCompletionProjection(attempt="invalid", extraction="invalid")
    attempt = ReportImportAttempt.objects.filter(
        content_hash=reference.content_hash
    ).first()
    if attempt is None:
        return ReportCompletionProjection(attempt="missing")
    projected_attempt = native.project_report_completion_attempt(
        reference.fencing_token,
        attempt.fencing_token,
        attempt.status == ReportImportAttempt.STATUS_SUCCEEDED,
        job.status == ReportLlmInferenceJob.STATUS_SUCCESS,
    )
    if projected_attempt == "superseded":
        return ReportCompletionProjection(attempt=projected_attempt)
    # No state reduction here: expose precisely the canonical persisted value.
    status = str(attempt.status)
    receipt_payload = (report.raw_meta or {}).get("report_extraction_receipt")
    receipt: ReportExtractionReceipt | None = None
    if receipt_payload is not None:
        try:
            receipt = ReportExtractionReceipt.model_validate_json(
                json.dumps(receipt_payload)
            )
        except (ValidationError, TypeError, ValueError):
            return ReportCompletionProjection(
                attempt=projected_attempt, canonical_status=status, extraction="invalid"
            )
    extraction = native.project_report_completion_extraction(
        projected_attempt,
        reference.reused,
        result.processed_file_sha256,
        (
            reference.content_hash,
            reference.extraction_attempt_id,
            reference.staged_artifact_sha256,
        ),
        (receipt.source_sha256, receipt.attempt_id, receipt.staged_artifact_sha256)
        if receipt is not None
        else None,
    )
    if receipt is None or extraction != "validated":
        return ReportCompletionProjection(
            attempt=projected_attempt, canonical_status=status, extraction=extraction
        )
    evidence = receipt.extraction_evidence
    return ReportCompletionProjection(
        attempt=projected_attempt,
        canonical_status=status,
        extraction=extraction,
        extraction_outcome=evidence.outcome,
        provider_failure=evidence.provider_failure.value
        if evidence.provider_failure
        else None,
    )


@transaction.atomic
def require_report_job_completion(job: ReportLlmInferenceJob) -> None:
    """A successful task is a projection of committed native state and evidence."""
    report = cast(RawPdfFile | None, job.pdf)
    if report is not None:
        ReportImportAttempt.objects.select_for_update().filter(
            content_hash=report.pdf_hash
        ).first()
        report.refresh_from_db()
    projection = report_completion_projection(job)
    if not native.report_completion_is_verified(
        job.status == ReportLlmInferenceJob.STATUS_SUCCESS,
        projection.attempt,
        projection.canonical_status == ReportImportAttempt.STATUS_SUCCEEDED,
        projection.extraction,
    ):
        raise ReportCompletionUnverifiedError(
            "Report completion is unverified "
            f"(attempt={projection.attempt}, extraction={projection.extraction})"
        )
    report = cast(RawPdfFile | None, job.pdf)
    if report is None:
        raise ReportCompletionUnverifiedError("Report completion has no report")
    digest = require_usable_completed_report(
        report, source_sha256=report.pdf_hash, require_artifact=False
    )
    result = ReportLlmJobResult.model_validate(job.result)
    if digest != result.processed_file_sha256:
        raise ReportCompletionUnverifiedError(
            "Report completion artifact identity changed"
        )
