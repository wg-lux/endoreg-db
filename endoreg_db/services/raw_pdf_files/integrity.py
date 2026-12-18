from __future__ import annotations

import string
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pymupdf

from endoreg_db.services.media.state import update_media_state
from endoreg_db.utils.hashs import get_file_hash

from .state import get_or_create_raw_pdf_state
from .types import PdfDocument

if TYPE_CHECKING:
    from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile


class ProcessedReportIntegrityError(RuntimeError):
    """Raised when a report is marked complete without a usable processed PDF."""


def _normalized_sha256(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return ""
    if len(normalized) != 64 or any(
        character not in string.hexdigits for character in normalized
    ):
        raise ProcessedReportIntegrityError(
            "Stored processed report SHA-256 is not a valid hexadecimal digest."
        )
    return normalized


def verify_processed_report_path(
    path: Path, *, contains_identifier: Callable[[str], bool] | None = None
) -> None:
    """Validate a local processed PDF before publication or after materialization."""
    if not path.is_file():
        raise ProcessedReportIntegrityError(
            "Processed report artifact is not a regular file."
        )
    size = path.stat().st_size
    if size <= 0:
        raise ProcessedReportIntegrityError("Processed report artifact is empty.")

    with path.open("rb") as handle:
        if handle.read(5) != b"%PDF-":
            raise ProcessedReportIntegrityError(
                "Processed report artifact does not have a PDF header."
            )
        handle.seek(max(0, size - 8192))
        if b"%%EOF" not in handle.read():
            raise ProcessedReportIntegrityError(
                "Processed report artifact does not contain a PDF end marker."
            )
    try:
        document = cast(PdfDocument, pymupdf.open(filename=str(path)))
        try:
            if document.needs_pass or document.page_count < 1 or document.is_repaired:
                raise ProcessedReportIntegrityError(
                    "Processed report PDF is encrypted, empty, or requires repair."
                )
            for index in range(document.page_count):
                page = document[index]
                page.get_displaylist()
                if contains_identifier and contains_identifier(page.get_text()):
                    raise ProcessedReportIntegrityError(
                        "Processed PDF contains a known identifier."
                    )
        finally:
            document.close()
    except ProcessedReportIntegrityError:
        raise
    except (pymupdf.FileDataError, RuntimeError, ValueError) as exc:
        raise ProcessedReportIntegrityError(
            "Processed report PDF cannot be parsed completely."
        ) from exc


def verify_processed_report_artifact(
    report: "RawPdfFile",
    *,
    expected_sha256: str | None = None,
    contains_identifier: Callable[[str], bool] | None = None,
) -> str:
    """Return the plaintext SHA-256 after verifying the stored processed PDF."""
    field_file = report.processed_file
    if not field_file:
        raise ProcessedReportIntegrityError(
            "Report has no stored anonymized processed PDF."
        )

    try:
        with field_file.ensure_local() as local_path:
            verify_processed_report_path(
                local_path, contains_identifier=contains_identifier
            )
            actual_sha256 = get_file_hash(local_path)
    except ProcessedReportIntegrityError:
        raise
    except Exception as exc:
        raise ProcessedReportIntegrityError(
            "Stored anonymized report PDF is missing or unreadable."
        ) from exc

    expected = _normalized_sha256(expected_sha256)
    if expected and actual_sha256 != expected:
        raise ProcessedReportIntegrityError(
            "Stored anonymized report PDF does not match its persisted SHA-256."
        )
    return actual_sha256


def verify_and_persist_processed_report_sha256(
    report: "RawPdfFile", *, contains_identifier: Callable[[str], bool] | None = None
) -> str:
    """Verify the processed PDF and persist its digest on RawPdfState."""
    state = get_or_create_raw_pdf_state(report)
    expected_sha256 = _normalized_sha256(state.processed_file_sha256)
    actual_sha256 = verify_processed_report_artifact(
        report,
        expected_sha256=expected_sha256 or None,
        contains_identifier=contains_identifier,
    )
    if not expected_sha256:
        update_media_state(state, changes={"processed_file_sha256": actual_sha256})
    return actual_sha256


def has_completed_report_record(report: "RawPdfFile") -> bool:
    """Retained anonymized text and clinical identity survive PDF cleanup."""
    state = report.state
    meta = report.sensitive_meta
    return bool(
        report.pk
        and state
        and state.anonymized
        and state.sensitive_meta_processed
        and not state.processing_error
        and report.anonymized_text
        and report.anonymized_text.strip()
        and meta
        and meta.patient_hash
    )


def require_usable_completed_report(
    report: "RawPdfFile",
    *,
    source_sha256: str | None = None,
    require_artifact: bool = True,
    contains_identifier: Callable[[str], bool] | None = None,
) -> str:
    """Validate completion; record reuse returns the retained digest, possibly empty."""
    expected_source_sha256 = _normalized_sha256(source_sha256)
    report_source_sha256 = str(getattr(report, "pdf_hash", "") or "").strip().lower()
    if expected_source_sha256 and report_source_sha256 != expected_source_sha256:
        raise ProcessedReportIntegrityError(
            "RawPdfFile source hash does not match the imported report content."
        )

    state = getattr(report, "state", None)
    if state is None or getattr(state, "pk", None) is None:
        raise ProcessedReportIntegrityError(
            "Completed report import has no persisted RawPdfState."
        )
    if bool(getattr(state, "processing_error", False)):
        raise ProcessedReportIntegrityError(
            "Completed report import is marked with a processing error."
        )
    if not bool(getattr(state, "anonymized", False)):
        raise ProcessedReportIntegrityError(
            "Completed report import is not marked anonymized."
        )
    if not bool(getattr(state, "sensitive_meta_processed", False)):
        raise ProcessedReportIntegrityError(
            "Completed report import has not processed sensitive metadata."
        )
    if getattr(report, "sensitive_meta", None) is None:
        raise ProcessedReportIntegrityError(
            "Completed report import has no sensitive metadata record."
        )

    if not require_artifact:
        if not has_completed_report_record(report):
            raise ProcessedReportIntegrityError(
                "Completed report lacks anonymized text or patient identity hash."
            )
        return _normalized_sha256(state.processed_file_sha256)
    return verify_and_persist_processed_report_sha256(
        report, contains_identifier=contains_identifier
    )


def require_reusable_completed_report(
    report: "RawPdfFile", *, source_sha256: str
) -> str:
    """New import completion requires retained clinical evidence and usable bytes."""
    require_usable_completed_report(
        report, source_sha256=source_sha256, require_artifact=False
    )
    return verify_and_persist_processed_report_sha256(report)


__all__ = [
    "ProcessedReportIntegrityError",
    "require_usable_completed_report",
    "require_reusable_completed_report",
    "verify_and_persist_processed_report_sha256",
    "verify_processed_report_artifact",
    "verify_processed_report_path",
]
