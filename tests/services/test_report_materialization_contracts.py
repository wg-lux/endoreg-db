from __future__ import annotations

# pyright: reportUnknownMemberType=false

from datetime import date, datetime

import pytest
from django.utils import timezone
from lx_dtypes.models.contracts import DocumentType

from endoreg_db.models import (
    AnonymExaminationReport,
    Center,
    Patient,
    PatientExamination,
    RawPdfFile,
    SensitiveMeta,
)
from endoreg_db.services.reports.materialization import (
    DOCUMENT_TYPE_VALUES,
    build_report_context_from_validation,
    resolve_pdf_document_type_name,
    resolve_report_text,
    upsert_anonym_examination_report_from_pdf,
)


@pytest.mark.no_db
@pytest.mark.parametrize("kind", list(DocumentType) + ["", "pathology_draft"])
def test_explicit_and_stored_pdf_types_use_the_same_choices(kind: str) -> None:
    pdf = RawPdfFile(raw_meta={"document_type": str(kind)})
    if kind in DOCUMENT_TYPE_VALUES:
        assert resolve_pdf_document_type_name(pdf) == kind
        assert resolve_pdf_document_type_name(pdf, kind) == kind
    else:
        with pytest.raises(ValueError, match="Unsupported document_type"):
            resolve_pdf_document_type_name(pdf)
        pdf.raw_meta = {"document_type": "report_final"}
        with pytest.raises(ValueError, match="Unsupported document_type"):
            resolve_pdf_document_type_name(pdf, kind)


class _UnreadablePayload(dict[str, object]):
    def get(self, key: str, default: object = None, /) -> object:
        raise AssertionError("payload called before stored report text was considered")


@pytest.mark.no_db
def test_stored_report_text_does_not_read_payload() -> None:
    pdf = RawPdfFile(anonymized_text="  stored\n")
    payload = _UnreadablePayload(anonymized_text="lower-priority text")

    assert resolve_report_text(pdf, payload) == "  stored\n"


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("stored", "payload", "expected"),
    [
        ("  stored\n", "  payload\t", "  stored\n"),
        ("\x1c\u2003", "\n\ud800 report\t", "\n\ud800 report\t"),
        (None, "  payload\t", "  payload\t"),
    ],
)
def test_report_text_uses_first_nonblank_value_without_loading_sensitive_meta(
    stored: str | None,
    payload: str,
    expected: str,
) -> None:
    pdf = RawPdfFile(anonymized_text=stored, sensitive_meta_id=123)

    assert resolve_report_text(pdf, {"anonymized_text": payload}) == expected


@pytest.mark.no_db
def test_report_text_consults_sensitive_meta_after_nonstring_payload() -> None:
    metadata_text = "\t anonymisiertes Ergebnis \n"
    pdf = RawPdfFile(
        anonymized_text=" \r",
        sensitive_meta=SensitiveMeta(anonymized_text=metadata_text),
    )

    assert resolve_report_text(pdf, {"anonymized_text": ["Text"]}) == metadata_text


@pytest.mark.no_db
def test_report_text_empty_selection_preserves_the_public_error() -> None:
    pdf = RawPdfFile(anonymized_text="\x1f", text="unredacted source")

    assert resolve_report_text(pdf, allow_empty=True) == ""
    with pytest.raises(ValueError, match="without non-empty anonymized text") as error:
        resolve_report_text(pdf)
    assert type(error.value) is ValueError


@pytest.mark.django_db
def test_build_report_context_from_validation_uses_contract_fields(
    base_db_data: bool,
) -> None:
    center = Center.objects.create(name="contract-center")
    sensitive_meta = SensitiveMeta.objects.create(
        center=center,
        patient_first_name="Ada",
        patient_last_name="Lovelace",
        patient_dob=timezone.make_aware(datetime(1980, 1, 2)),
        examination_date=date(2024, 2, 15),
    )

    pdf = RawPdfFile.objects.create(
        center=center,
        sensitive_meta=sensitive_meta,
        text="raw report text",
    )

    report_context = build_report_context_from_validation(
        pdf=pdf,
        payload={"anonymized_text": "validated report text"},
        document_type_name="report_final",
    )

    sensitive_meta.refresh_from_db()
    assert report_context.patient_id == sensitive_meta.pseudo_patient_id
    assert report_context.patient_examination_id == sensitive_meta.pseudo_examination_id
    assert report_context.document_type.value == "report_final"
    assert report_context.anonymized_text == "validated report text"
    assert report_context.patient_hash == sensitive_meta.patient_hash
    assert report_context.examination_hash == sensitive_meta.examination_hash
    assert report_context.source_pdf_id == pdf.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="no-payload"),
        pytest.param({}, id="missing-anonymized-text"),
        pytest.param(
            {"anonymized_text": "   "},
            id="blank-anonymized-text",
        ),
    ],
)
def test_materialization_never_falls_back_to_raw_report_text(
    payload: dict[str, str] | None,
) -> None:
    raw_text_sentinel = "RAW-PHI-SENTINEL-MUST-NOT-BE-MATERIALIZED"
    center = Center.objects.create(name="fail-closed-materialization-center")
    patient = Patient.objects.create(
        patient_hash="fail-closed-patient-hash",
        center=center,
    )
    patient_examination = PatientExamination.objects.create(patient=patient)
    sensitive_meta = SensitiveMeta.objects.create(
        center=center,
        examination_date=date(2024, 2, 15),
        patient_hash="fail-closed-patient-hash",
        examination_hash="fail-closed-exam-hash",
        pseudo_patient=patient,
        pseudo_examination=patient_examination,
        anonymized_text="",
    )
    pdf = RawPdfFile.objects.create(
        center=center,
        examination=patient_examination,
        sensitive_meta=sensitive_meta,
        text=raw_text_sentinel,
        anonymized_text="",
    )

    with pytest.raises(ValueError, match="without non-empty anonymized text"):
        upsert_anonym_examination_report_from_pdf(
            pdf=pdf,
            payload=payload,
            document_type_name="report_final",
        )

    pdf.refresh_from_db()
    assert pdf.anonym_examination_report_id is None
    assert not AnonymExaminationReport.objects.filter(
        text__contains=raw_text_sentinel
    ).exists()
