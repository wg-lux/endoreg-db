from __future__ import annotations

import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import pytest
import yaml
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import Client
from lx_dtypes.models.contracts.table_import import TableExtractionError, TableMapping
from openpyxl import Workbook
from pytest import MonkeyPatch

from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.medical.examination.examination import Examination
from endoreg_db.models.medical.finding.finding import Finding
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.medical.patient.patient_finding import PatientFinding
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.other.gender import Gender
from endoreg_db.models.other.study_table_import import StudyTableImport
from endoreg_db.services.studies.table_import import import_table
from endoreg_db.services.studies.table_mappings import mapping_path, save_table_mapping
from endoreg_db.services.studies.table_parser import (
    extract_table_records,
    parse_table_mapping,
    spacy_patient_extractor,
)
from endoreg_db.utils.file_operations import atomic_write_file


SPEC = """
schema_version: '1.0'
mapping_id: aea05eec-5f48-4b1a-8a75-744e2c7deebf
name: Parser verification
knowledge_base:
  knowledge_base_module: dgvs_reporting
  knowledge_base_version: 0.1.0
row_id: id
first_name: first
last_name: last
dob: dob
gender: gender
examination_date: date
examination: {value: colonoscopy}
finding: {columns: [finding], required: false}
"""
HEADER = "id,first,last,dob,gender,date,finding\n"
ROW = "one,Erika,Mustermann,1980-02-01,female,2026-01-10,colon_polyp\n"


def test_parser_creates_stable_lx_records(packaged_registry: Path) -> None:
    del packaged_registry
    spec = parse_table_mapping(SPEC)
    first = extract_table_records(spec, (HEADER + ROW).encode(), ".csv")
    second = extract_table_records(spec, (HEADER + ROW).encode(), ".csv")
    assert first == second
    assert first[0].patient.dob == date(1980, 2, 1)
    assert first[0].record.patient_findings[0].finding == "colon_polyp"


@pytest.mark.parametrize(
    "content,code",
    [
        (HEADER + ROW + ROW, "duplicate_source_identity"),
        (HEADER + ROW + ROW.replace("Erika,", ","), "required_value_missing"),
        (HEADER.replace("first", "") + ROW, "empty_or_duplicate_header"),
        (HEADER + ROW.replace("Erika,", ","), "required_value_missing"),
        (
            HEADER + ROW.replace("1980-02-01", "1900-01-01"),
            "invalid_identity_or_terminology",
        ),
        (
            HEADER + ROW.replace("colon_polyp", "unregistered_finding"),
            "invalid_identity_or_terminology",
        ),
        (HEADER + ROW.replace(",colon_polyp", ""), "row_width_mismatch"),
    ],
)
def test_bad_rows_fail_without_cell_values(
    packaged_registry: Path, content: str, code: str
) -> None:
    del packaged_registry
    with pytest.raises(TableExtractionError, match=code) as error:
        extract_table_records(parse_table_mapping(SPEC), content.encode(), ".csv")
    assert "Erika" not in str(error.value)
    assert "Mustermann" not in str(error.value)


def test_legacy_duplicate_header_uses_last_occurrence(packaged_registry: Path) -> None:
    del packaged_registry
    content = HEADER.replace("first,", "first,first,") + ROW.replace(
        "Erika,", "Ignored,Erika,"
    )
    (record,) = extract_table_records(
        parse_table_mapping(SPEC), content.encode(), ".csv"
    )
    assert record.patient.first_name == "Erika"


BLOCK_SPEC = (
    SPEC.replace("schema_version: '1.0'", "schema_version: '1.1'")
    .replace("first_name: first", "first_name: ['kv:First']")
    .replace("last_name: last", "last_name: ['kv:Last']")
    .replace("dob: dob", "dob: ['kv:Birth']")
    .replace("gender: gender", "gender: ['kv:Sex']")
    + """
source:
  block: {anchor: A6, header_rows: 1}
  context: [{anchor: A1}]
  record_shape: {kind: grouped, key: [id]}
"""
)
BLOCK_SOURCE = (
    "First:,Erika\nLast:,Mustermann\nBirth:,1980-02-01\nSex:,female\n\n"
    "id,date,finding\n"
    "one,2026-01-10,colon_polyp\n"
    "one,2026-01-10,colon_polyp\n"
    "two,2026-01-11,colon_polyp\n"
)


def test_block_context_and_grouped_records(packaged_registry: Path) -> None:
    del packaged_registry
    spec = parse_table_mapping(BLOCK_SPEC)
    first, second = extract_table_records(spec, BLOCK_SOURCE.encode(), ".csv")
    assert [first.row_number, second.row_number] == [7, 9]
    assert first.patient.first_name == second.patient.first_name == "Erika"
    assert first.patient.dob == second.patient.dob == date(1980, 2, 1)
    assert len({item.uuid for item in first.record.patient_findings}) == 2
    assert len(second.record.patient_findings) == 1
    assert (
        first.source_id
        == extract_table_records(
            parse_table_mapping(SPEC), (HEADER + ROW).encode(), ".csv"
        )[0].source_id
    )

    with pytest.raises(TableExtractionError, match="group_not_contiguous") as order:
        extract_table_records(
            spec, (BLOCK_SOURCE + "one,2026-01-10,colon_polyp\n").encode(), ".csv"
        )
    assert order.value.row_number == 10
    with pytest.raises(TableExtractionError, match="source_column_missing") as header:
        extract_table_records(
            spec, BLOCK_SOURCE.replace("id,date,", "id,Changed,").encode(), ".csv"
        )
    assert header.value.row_number == 6
    assert "Changed" not in str(header.value)
    invalid = BLOCK_SOURCE.replace(
        "one,2026-01-10,colon_polyp\ntwo", "one,2026-01-10,unknown_finding\ntwo"
    )
    with pytest.raises(
        TableExtractionError, match="invalid_identity_or_terminology"
    ) as finding:
        extract_table_records(spec, invalid.encode(), ".csv")
    assert finding.value.row_number == 8


def test_transposed_records_preserve_source_column_coordinates(
    packaged_registry: Path,
) -> None:
    del packaged_registry
    raw = (
        SPEC.replace("schema_version: '1.0'", "schema_version: '1.1'")
        + """
source:
  block: {anchor: A1, header_rows: 1, orientation: columns, last_row: 7}
"""
    )
    content = "\n".join(
        ",".join(pair)
        for pair in zip(HEADER.strip().split(","), ROW.strip().split(","), strict=True)
    ).encode()
    (record,) = extract_table_records(parse_table_mapping(raw), content, ".csv")
    assert record.row_number == "B"
    with pytest.raises(TableExtractionError, match="required_value_missing") as empty:
        extract_table_records(
            parse_table_mapping(raw), content.replace(b"first,Erika", b"first,"), ".csv"
        )
    assert empty.value.row_number == "B"


@pytest.mark.parametrize(
    "raw",
    [
        SPEC + "first_name: other\n",
        SPEC + "unknown_field: column\n",
        SPEC.replace(
            "first_name: first", "first_name: &source first\nlast_name: *source"
        ),
        SPEC.replace("dob: dob", "dob: {columns: [dob], value: '1980-01-01'}"),
    ],
)
def test_invalid_mapping_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_table_mapping(raw)


def test_parser_reports_first_missing_source_column_in_mapping_order(
    packaged_registry: Path,
) -> None:
    del packaged_registry
    raw = SPEC.replace(
        "first_name: first", "first_name: [first, absent_first]"
    ).replace("last_name: last", "last_name: [last, absent_last]")

    with pytest.raises(TableExtractionError) as caught:
        extract_table_records(parse_table_mapping(raw), (HEADER + ROW).encode(), ".csv")

    error = caught.value
    assert (error.row_number, error.field, error.code) == (
        1,
        "first_name",
        "source_column_missing",
    )


@pytest.mark.parametrize("separator", [" ", "\u2002—\u00a0", "\x1c\x1f"])
def test_grouped_columns_and_injected_extractor(
    packaged_registry: Path, separator: str
) -> None:
    del packaged_registry
    raw = SPEC.replace(
        "first_name: first",
        "first_name: {columns: [first, last], "
        f"separator: {json.dumps(separator)}, extractor: names, output: first_name}}",
    )
    received: list[str] = []

    def names(text: str) -> dict[str, object]:
        received.append(text)
        return {"first_name": text.split()[0]}

    records = extract_table_records(
        parse_table_mapping(raw),
        (HEADER + ROW).encode(),
        ".csv",
        extractors={"names": names},
    )
    assert records[0].patient.first_name == "Erika"
    assert received == [f"Erika{separator}Mustermann"]


def test_spacy_adapter_does_not_reuse_patient_state() -> None:
    matched = spacy_patient_extractor("Patient: Mustermann, Erika geb. 01.02.1980")
    unmatched = spacy_patient_extractor("Keine Patientendaten enthalten.")
    assert matched["first_name"] == "Erika"
    assert matched["last_name"] == "Mustermann"
    assert unmatched["first_name"] in (None, "unknown")
    assert unmatched["dob"] != matched["dob"]


def test_xlsx_and_formula_rejection(packaged_registry: Path) -> None:
    del packaged_registry
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(HEADER.strip().split(","))
    sheet.append(ROW.strip().split(","))
    stream = io.BytesIO()
    workbook.save(stream)
    records = extract_table_records(
        parse_table_mapping(SPEC), stream.getvalue(), ".xlsx"
    )
    assert records[0].record.patient_findings[0].finding == "colon_polyp"
    sheet["B2"] = '=CONCAT("Eri", "ka")'
    stream = io.BytesIO()
    workbook.save(stream)
    with pytest.raises(ValueError, match="Formula"):
        extract_table_records(parse_table_mapping(SPEC), stream.getvalue(), ".xlsx")
    sheet["B2"] = "Erika"
    sheet.insert_rows(1)
    sheet["A1"] = "=1+1"
    stream = io.BytesIO()
    workbook.save(stream)
    with pytest.raises(ValueError, match="Formula"):
        extract_table_records(
            parse_table_mapping(SPEC + "\nsource: {header_row: 2}\n"),
            stream.getvalue(),
            ".xlsx",
        )


def test_xls_matches_csv_numeric_row_identity(packaged_registry: Path) -> None:
    del packaged_registry
    # Synthetic BIFF8 workbook with the same seven columns as HEADER; generated
    # using xlwt, with a numeric row ID, and contains no real patient data.
    content = (Path(__file__).parents[1] / "assets/study_import.xls").read_bytes()
    spec = parse_table_mapping(SPEC)
    excel = extract_table_records(spec, content, ".xls")
    csv = extract_table_records(
        spec, (HEADER + ROW.replace("one,", "1,")).encode(), ".csv"
    )
    assert excel == csv


@pytest.mark.parametrize(
    "suffix,content",
    [(".xls", b"not a workbook"), (".xlsx", b"not a zip"), (".csv", b'"unclosed')],
)
def test_corrupt_document_is_a_validation_error(
    packaged_registry: Path, suffix: str, content: bytes
) -> None:
    del packaged_registry
    with pytest.raises(ValueError, match="Malformed table"):
        extract_table_records(parse_table_mapping(SPEC), content, suffix)


def test_named_classification_group(packaged_registry: Path) -> None:
    del packaged_registry
    raw = SPEC.replace(
        "finding: {columns: [finding], required: false}",
        """findings:
  lesion_1:
    finding: finding
    classifications:
      lesion_planarity_default:
        columns: [shape]
        values: {flach: lesion_planarity_flat}
""",
    )
    content = HEADER.rstrip() + ",shape\n" + ROW.rstrip() + ",flach\n"
    records = extract_table_records(parse_table_mapping(raw), content.encode(), ".csv")
    finding = records[0].record.patient_findings[0]
    choice = finding.patient_finding_classifications[
        0
    ].patient_finding_classification_choices[0]
    assert choice.classification_choice == "lesion_planarity_flat"
    assert choice.patient_finding_classifications == str(finding.uuid)


def test_xlsx_container_without_workbook_is_rejected(packaged_registry: Path) -> None:
    del packaged_registry
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("unrelated.txt", "Not an Excel document")
    with pytest.raises(ValueError, match="Malformed table"):
        extract_table_records(parse_table_mapping(SPEC), stream.getvalue(), ".xlsx")


@pytest.fixture
def import_context(
    tmp_path: Path, packaged_registry: Path
) -> tuple[User, Center, Path, Path]:
    del packaged_registry
    owner = User.objects.create_user(username="table-owner", is_superuser=True)
    center = Center.objects.create(name="Table import center")
    Gender.objects.get_or_create(name="female")
    examination, _ = Examination.objects.get_or_create(name="colonoscopy")
    finding, _ = Finding.objects.get_or_create(name="colon_polyp")
    examination.findings.add(finding)
    spec = save_table_mapping(cast(int, owner.pk), SPEC)
    source = tmp_path / "source.csv"
    atomic_write_file(destination=source, content=[(HEADER + ROW).encode()])
    return owner, center, mapping_path(cast(int, owner.pk), spec.mapping_id), source


@pytest.mark.django_db
def test_atomic_import_replay_and_conflict(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, mapping, source = import_context
    result = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert result.created_count == 1
    assert result.receipt_ids == [StudyTableImport.objects.get().pk]
    examination = PatientExamination.objects.get(pk=result.patient_examination_ids[0])
    assert examination.patient.is_real_person is False
    assert len(examination.patient.patient_hash or "") == 64
    assert examination.dtypes_record["patient"] == str(examination.patient_id)
    receipt_count = StudyTableImport.objects.count()
    meta_count = SensitiveMeta.objects.count()
    replay = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert replay.replayed_count == 1
    assert replay.receipt_ids == result.receipt_ids
    assert StudyTableImport.objects.count() == receipt_count
    assert SensitiveMeta.objects.count() == meta_count
    assert PatientFinding.objects.filter(patient_examination=examination).count() == 1
    atomic_write_file(
        destination=source, content=[(HEADER + ROW.replace("Erika", "Anna")).encode()]
    )
    with pytest.raises(TableExtractionError):
        import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert StudyTableImport.objects.count() == receipt_count


@pytest.mark.django_db
def test_grouped_block_import_persists_clinical_content_and_replays(
    import_context: tuple[User, Center, Path, Path],
    monkeypatch: MonkeyPatch,
) -> None:
    from lx_dtypes.models.contracts.dtypes_record_persistence import (
        DtypesRecordPersistencePayload,
    )
    from lx_dtypes.models.interface.KnowledgeBase import KnowledgeBase
    from lx_dtypes.packages import load_registered_package

    from endoreg_db.models.medical.examination.examination_indication import (
        ExaminationIndication,
        ExaminationIndicationClassification,
        ExaminationIndicationClassificationChoice,
    )
    from endoreg_db.models.medical.finding.finding_intervention import (
        FindingIntervention,
    )
    from endoreg_db.services.studies import table_parser

    owner, center, _, source = import_context
    intervention, _ = FindingIntervention.objects.get_or_create(
        name="endoscopy_cold_snare_resection_generic"
    )
    Finding.objects.get(name="colon_polyp").finding_interventions.add(intervention)
    indication, _ = ExaminationIndication.objects.get_or_create(
        name="colonoscopy_screening"
    )
    classification, _ = ExaminationIndicationClassification.objects.get_or_create(
        name="lesion_size_mm"
    )
    choice, _ = ExaminationIndicationClassificationChoice.objects.get_or_create(
        name="lesion_size_oval_mm"
    )
    classification.choices.add(choice)
    indication.classifications.add(classification)
    Examination.objects.get(name="colonoscopy").indications.add(indication)

    kb = load_registered_package("dgvs_reporting", version="0.1.0").model_copy(
        deep=True
    )
    # Give the synthetic indication a taxonomy with an existing typed descriptor.
    # The parser still runs the actual vocabulary and admissibility checks.
    kb.indication[indication.name] = kb.get_indication(indication.name).model_copy(
        update={"classifications": [classification.name]}
    )

    def clinical_kb(module: str, *, version: str) -> KnowledgeBase:
        assert (module, version) == ("dgvs_reporting", "0.1.0")
        return kb

    monkeypatch.setattr(table_parser, "load_registered_package", clinical_kb)
    raw = BLOCK_SPEC.replace(
        "aea05eec-5f48-4b1a-8a75-744e2c7deebf", "aea05eec-5f48-4b1a-8a75-744e2c7deeb1"
    ).replace(
        "finding: {columns: [finding], required: false}",
        """
findings:
  lesion:
    finding: finding
    interventions:
      treatment: {value: endoscopy_cold_snare_resection_generic}
indications:
  reason:
    indication: {value: colonoscopy_screening}
    classifications:
      lesion_size_mm:
        choice: {value: lesion_size_oval_mm}
        descriptors:
          lesion_size_mm_value: {column: {value: '12.5'}, value_type: number}
examiners:
  primary: {value: staff_014}
""",
    )
    spec = save_table_mapping(cast(int, owner.pk), raw)
    mapping = mapping_path(cast(int, owner.pk), spec.mapping_id)
    atomic_write_file(destination=source, content=[BLOCK_SOURCE.encode()])

    dry_run = import_table(mapping, source, owner=owner, center=center)
    assert dry_run.dry_run and dry_run.row_count == 2
    assert not StudyTableImport.objects.exists()
    result = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert result.created_count == 2
    assert PatientFinding.objects.count() == 3
    examination = PatientExamination.objects.get(date_start=date(2026, 1, 10))
    assert examination.indications.filter(indication_choice=choice).count() == 1
    assert (
        examination.patient_findings.filter(
            interventions__intervention=intervention
        ).count()
        == 2
    )

    edited = PatientFinding.objects.filter(patient_examination=examination).first()
    assert edited is not None
    client = Client()
    client.force_login(owner)
    response = client.patch(
        f"/dtypes-api/patient-findings/{edited.pk}/",
        data=json.dumps({"is_active": False}),
        content_type="application/json",
        secure=True,
    )
    assert response.status_code == 200, response.content
    examination.refresh_from_db()
    clinical = DtypesRecordPersistencePayload.model_validate(examination.dtypes_record)
    assert clinical.examiners == ["staff_014"]
    (persisted_indication,) = clinical.patient_indications
    (selected,) = persisted_indication.patient_indication_classifications
    (descriptor,) = selected.patient_indication_classification_descriptors
    assert descriptor.descriptor_value == 12.5
    assert descriptor.patient_indication_classification == str(selected.uuid)

    replay = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert replay.replayed_count == 2
    assert replay.receipt_ids == result.receipt_ids
    changed = BLOCK_SOURCE.replace("Erika", "Other")
    atomic_write_file(destination=source, content=[changed.encode()])
    with pytest.raises(
        TableExtractionError, match="identity_terminology_or_reimport_conflict"
    ):
        import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert StudyTableImport.objects.count() == 2


@pytest.mark.django_db
def test_block_import_rolls_back_after_late_persistence_error(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, _, source = import_context
    raw = BLOCK_SPEC.replace(
        "aea05eec-5f48-4b1a-8a75-744e2c7deebf", "aea05eec-5f48-4b1a-8a75-744e2c7deeb2"
    ).replace("gender: ['kv:Sex']", "gender: sex")
    spec = save_table_mapping(cast(int, owner.pk), raw)
    mapping = mapping_path(cast(int, owner.pk), spec.mapping_id)
    prefix, _, _ = BLOCK_SOURCE.partition("id,date,finding\n")
    rows = (
        "id,date,finding,sex\n"
        "one,2026-01-10,colon_polyp,female\n"
        "two,2026-01-11,colon_polyp,unknown_gender\n"
    )
    atomic_write_file(destination=source, content=[(prefix + rows).encode()])
    with pytest.raises(
        TableExtractionError, match="identity_terminology_or_reimport_conflict"
    ) as failure:
        import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert failure.value.row_number == 8
    assert not StudyTableImport.objects.exists()
    assert not PatientExamination.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("legacy", [False, True])
def test_replay_checks_gender_including_historical_receipts(
    import_context: tuple[User, Center, Path, Path],
    legacy: bool,
) -> None:
    owner, center, mapping, source = import_context
    Gender.objects.get_or_create(name="male")
    first = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    receipt = StudyTableImport.objects.get()
    assert receipt.payload["gender"] == "female"
    if legacy:
        historical = dict(receipt.payload)
        del historical["gender"]
        StudyTableImport.objects.filter(pk=receipt.pk).update(payload=historical)
    replay = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert replay.receipt_ids == first.receipt_ids
    atomic_write_file(
        destination=source, content=[(HEADER + ROW.replace("female", "male")).encode()]
    )
    with pytest.raises(TableExtractionError, match="reimport_conflict"):
        import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert StudyTableImport.objects.count() == 1


@pytest.mark.django_db
def test_dry_run_and_late_failure_rollback(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, mapping, source = import_context
    before = (
        Patient.objects.count(),
        SensitiveMeta.objects.count(),
        PatientFinding.objects.count(),
    )
    result = import_table(mapping, source, owner=owner, center=center)
    assert result.dry_run and not result.patient_examination_ids
    assert result.receipt_ids == []
    assert (
        Patient.objects.count(),
        SensitiveMeta.objects.count(),
        PatientFinding.objects.count(),
    ) == before
    later = ROW.replace("one,", "two,").replace("female", "missing_gender")
    atomic_write_file(destination=source, content=[(HEADER + ROW + later).encode()])
    with pytest.raises(TableExtractionError):
        import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert (
        Patient.objects.count(),
        SensitiveMeta.objects.count(),
        PatientFinding.objects.count(),
    ) == before
    assert not StudyTableImport.objects.exists()


@pytest.mark.django_db
def test_media_linking_preserves_unrelated_findings(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, mapping, source = import_context
    result = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    examination = PatientExamination.objects.get(pk=result.patient_examination_ids[0])
    meta = SensitiveMeta.objects.get(pseudo_examination=examination)
    video = VideoFile.objects.create(center=center, sensitive_meta=meta)
    report = RawPdfFile.objects.create(center=center, sensitive_meta=meta)
    original = PatientFinding.objects.get(patient_examination=examination)
    atomic_write_file(
        destination=source, content=[(HEADER + ROW.replace("one,", "two,")).encode()]
    )
    result = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    video.refresh_from_db()
    report.refresh_from_db()
    original.refresh_from_db()
    assert video.patient_id == examination.patient_id
    assert video.examination_id == examination.pk
    assert report.examination_id == examination.pk
    assert report.patient_id == examination.patient_id
    assert original.is_active
    assert result.matched_video_count == 1
    assert result.matched_report_count == 1
    assert (
        PatientFinding.objects.filter(
            patient_examination=examination, is_active=True
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_conflicting_media_link_rolls_back_new_source_row(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, mapping, source = import_context
    first = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    examination = PatientExamination.objects.get(pk=first.patient_examination_ids[0])
    meta = SensitiveMeta.objects.get(pseudo_examination=examination)
    other = PatientExamination.objects.create(patient=examination.patient)
    video = VideoFile.objects.create(
        center=center, sensitive_meta=meta, examination=other
    )
    atomic_write_file(
        destination=source, content=[(HEADER + ROW.replace("one,", "two,")).encode()]
    )
    with pytest.raises(TableExtractionError):
        import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert StudyTableImport.objects.count() == 1
    assert PatientFinding.objects.filter(patient_examination=examination).count() == 1
    video.refresh_from_db()
    assert video.examination_id == other.pk


@pytest.mark.django_db
def test_center_access_and_receipt_validation(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, mapping, source = import_context
    other = User.objects.create_user(username="table-no-center")
    with pytest.raises(PermissionError):
        import_table(mapping, source, owner=other, center=center, dry_run=False)
    import_table(mapping, source, owner=owner, center=center, dry_run=False)
    receipt = StudyTableImport.objects.get()
    with pytest.raises(ValidationError, match="immutable"):
        receipt.save()


def test_mapping_owner_scope_immutability_and_permissions(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from endoreg_db.utils import paths

    monkeypatch.setattr(
        paths, "get_runtime_paths", lambda: paths.EndoregPathsModel.from_root(tmp_path)
    )
    # The storage service imports the resolver directly; patch that public boundary too.
    monkeypatch.setattr(
        "endoreg_db.services.studies.table_mappings.get_runtime_paths",
        paths.get_runtime_paths,
    )
    spec = save_table_mapping(1, SPEC)
    assert save_table_mapping(1, SPEC) == spec
    assert not mapping_path(2, spec.mapping_id).exists()
    with pytest.raises(FileExistsError):
        save_table_mapping(1, SPEC.replace("Parser verification", "Different mapping"))
    assert mapping_path(1, spec.mapping_id).stat().st_mode & 0o777 == 0o600


def test_documented_mapping_validates() -> None:
    import endoreg_db

    example = Path(endoreg_db.__file__).parent / "data/study_import/colonoscopy.yml"
    spec = TableMapping.model_validate(yaml.safe_load(example.read_text()))
    assert spec.first_name.columns == ["Patient.Vorname"]
    assert spec.finding is None
    assert spec.findings == {}
    assert spec.examination.value is None


@pytest.mark.django_db(transaction=True)
def test_concurrent_imports_create_one_receipt(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    owner, center, mapping, source = import_context

    def run_import(_index: int) -> int:
        close_old_connections()
        try:
            return import_table(
                mapping, source, owner=owner, center=center, dry_run=False
            ).created_count
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as workers:
        counts = list(workers.map(run_import, range(2)))
    assert sum(counts) == 1
    assert StudyTableImport.objects.count() == 1
    assert PatientFinding.objects.count() == 1


DESCRIPTOR_SPEC = SPEC.replace(
    "finding: {columns: [finding], required: false}",
    """findings:
  lesion_1:
    finding: finding
    classifications:
      lesion_size_mm:
        choice: {value: lesion_size_oval_mm}
        descriptors:
          lesion_size_mm_value:
            column: {columns: [Durchmesser], values: {'zwölf': '12.5'}}
            value_type: number
""",
)


def test_descriptor_mapping_custom_words_and_stable_identity(
    packaged_registry: Path,
) -> None:
    del packaged_registry
    content = HEADER.rstrip() + ",Durchmesser\n" + ROW.rstrip() + ",zwölf\n"
    records = extract_table_records(
        parse_table_mapping(DESCRIPTOR_SPEC), content.encode(), ".csv"
    )
    assert records == extract_table_records(
        parse_table_mapping(DESCRIPTOR_SPEC), content.encode(), ".csv"
    )
    choice = (
        records[0]
        .record.patient_findings[0]
        .patient_finding_classifications[0]
        .patient_finding_classification_choices[0]
    )
    descriptor = choice.patient_finding_classification_choice_descriptors[0]
    assert descriptor.descriptor_value == 12.5
    assert descriptor.patient_finding_classification_choice == str(choice.uuid)


@pytest.mark.parametrize(
    "value,code",
    [
        ("unbekannt", "unmapped_value"),
        ("nan", "invalid_descriptor_value"),
        ("201", "invalid_descriptor_value"),
        ("-1", "invalid_descriptor_value"),
        ("12,5", "invalid_descriptor_value"),
    ],
)
def test_invalid_descriptor_mapping_values(
    packaged_registry: Path, value: str, code: str
) -> None:
    del packaged_registry
    spec = (
        DESCRIPTOR_SPEC
        if value == "unbekannt"
        else DESCRIPTOR_SPEC.replace(
            "{columns: [Durchmesser], values: {'zwölf': '12.5'}}", "Durchmesser"
        )
    )
    content = HEADER.rstrip() + ",Durchmesser\n" + ROW.rstrip() + ',"' + value + '"\n'
    with pytest.raises(TableExtractionError, match=code):
        extract_table_records(parse_table_mapping(spec), content.encode(), ".csv")


@pytest.mark.parametrize("replacement", ["text", "boolean", "integer"])
def test_descriptor_type_is_owned_by_kb(
    packaged_registry: Path, replacement: str
) -> None:
    del packaged_registry
    content = HEADER.rstrip() + ",Durchmesser\n" + ROW.rstrip() + ",zwölf\n"
    with pytest.raises(TableExtractionError, match="invalid_descriptor_value"):
        extract_table_records(
            parse_table_mapping(
                DESCRIPTOR_SPEC.replace(
                    "value_type: number", f"value_type: {replacement}"
                )
            ),
            content.encode(),
            ".csv",
        )


def test_classification_alias_rejects_unknown_choice_word(
    packaged_registry: Path,
) -> None:
    del packaged_registry
    raw = DESCRIPTOR_SPEC.replace(
        "choice: {value: lesion_size_oval_mm}",
        "choice: {columns: [finding], values: {Polyp: lesion_size_oval_mm}}",
    )
    content = HEADER.rstrip() + ",Durchmesser\n" + ROW.rstrip() + ",zwölf\n"
    with pytest.raises(TableExtractionError, match="unmapped_value"):
        extract_table_records(parse_table_mapping(raw), content.encode(), ".csv")


@pytest.mark.django_db
def test_descriptors_survive_import_replay_and_host_rebuild(
    import_context: tuple[User, Center, Path, Path],
) -> None:
    from endoreg_db.models.medical.finding.finding_classification import (
        FindingClassification,
        FindingClassificationChoice,
    )
    from endoreg_db.services.reports.finding_sync import sync_report_findings
    from endoreg_db.services.reports.structured_records import (
        persist_patient_examination_dtypes_record_from_ledger,
    )
    from lx_dtypes.models.contracts.dtypes_record_persistence import (
        DtypesRecordPersistencePayload,
    )

    owner, center, _, source = import_context
    classification, _ = FindingClassification.objects.get_or_create(
        name="lesion_size_mm"
    )
    choice, _ = FindingClassificationChoice.objects.get_or_create(
        name="lesion_size_oval_mm"
    )
    classification.choices.add(choice)
    Finding.objects.get(name="colon_polyp").finding_classifications.add(classification)
    raw = DESCRIPTOR_SPEC.replace(
        "aea05eec-5f48-4b1a-8a75-744e2c7deebf", "aea05eec-5f48-4b1a-8a75-744e2c7deeb0"
    )
    # The two columns describe different occurrences of the same canonical finding.
    second_lesion = (
        raw[raw.index("  lesion_1:") :]
        .replace("lesion_1:", "lesion_2:")
        .replace("{columns: [Durchmesser], values: {'zwölf': '12.5'}}", "Durchmesser_2")
    )
    spec = save_table_mapping(cast(int, owner.pk), raw + second_lesion)
    mapping = mapping_path(cast(int, owner.pk), spec.mapping_id)
    content = (
        HEADER.rstrip() + ",Durchmesser,Durchmesser_2\n" + ROW.rstrip() + ",zwölf,23\n"
    )
    atomic_write_file(destination=source, content=[content.encode()])
    result = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    examination = PatientExamination.objects.get(pk=result.patient_examination_ids[0])

    def observations(payload: object) -> dict[str, object]:
        record = DtypesRecordPersistencePayload.model_validate(payload)
        return {
            str(finding.uuid): finding.patient_finding_classifications[0]
            .patient_finding_classification_choices[0]
            .patient_finding_classification_choice_descriptors[0]
            .descriptor_value
            for finding in record.patient_findings
        }

    imported = observations(examination.dtypes_record)
    assert set(imported.values()) == {12.5, 23}
    client = Client()
    client.force_login(owner)
    response = client.get(
        "/dtypes-api/patient-findings/",
        {"patient_examination": examination.pk, "reporting_fields": True},
        secure=True,
    )
    assert response.status_code == 200, response.content
    findings = response.json()
    assert len(findings) == 2
    submission: list[dict[str, object]] = []
    for finding in reversed(findings):
        [saved_choice] = finding["classifications"]
        [saved_descriptor] = saved_choice["stored_descriptors"]
        assert (
            saved_descriptor["classification_choice_descriptor"]
            == "lesion_size_mm_value"
        )
        assert saved_descriptor["descriptor_value"] == imported[finding["instance_id"]]
        assert finding["interventions"] == []
        submission.append(
            {
                "finding": "colon_polyp",
                "instance_id": finding["instance_id"],
                "patient_finding_id": finding["id"],
                "classifications": [
                    {
                        "classification": saved_choice["classification_name"],
                        "classification_choice": saved_choice[
                            "classification_choice_name"
                        ],
                    }
                ],
                "interventions": [],
            }
        )
    sync_report_findings(examination, submission, user=owner)
    assert (
        observations(persist_patient_examination_dtypes_record_from_ledger(examination))
        == imported
    )
    replay = import_table(mapping, source, owner=owner, center=center, dry_run=False)
    assert replay.replayed_count == 1


def test_coloreg_custom_text_linkage_uses_exact_package(
    packaged_registry: Path,
) -> None:
    del packaged_registry
    raw = (
        DESCRIPTOR_SPEC.replace("dgvs_reporting", "coloreg")
        .replace("0.1.0", "0.3.0")
        .replace("lesion_size_mm:", "coloreg_lesion_id:")
        .replace("lesion_size_oval_mm", "coloreg_lesion_id_documented")
        .replace("lesion_size_mm_value", "coloreg_lesion_id_value")
        .replace(
            "{columns: [Durchmesser], values: {'zwölf': '12.5'}}",
            "Meine_Laesionskennung",
        )
        .replace("value_type: number", "value_type: text")
    )
    content = (
        HEADER.rstrip()
        + ",Meine_Laesionskennung\n"
        + ROW.replace("colon_polyp", "coloreg_polyp_resection").rstrip()
        + ",lesion-A\n"
    )
    record = extract_table_records(parse_table_mapping(raw), content.encode(), ".csv")[
        0
    ].record
    descriptor = (
        record.patient_findings[0]
        .patient_finding_classifications[0]
        .patient_finding_classification_choices[0]
        .patient_finding_classification_choice_descriptors[0]
    )
    assert descriptor.descriptor_value == "lesion-A"
    assert record.knowledge_base_version == "0.3.0"


@pytest.mark.parametrize(
    "value_type,kb_type,value,expected",
    [
        ("integer", "numeric", "12", 12),
        ("number", "numeric", "1.25e1", 12.5),
        ("boolean", "boolean", "false", False),
        ("boolean", "boolean", "true", True),
        ("selection", "selection", '["a"]', ["a"]),
        ("text", "text", "source-A", "source-A"),
    ],
)
def test_descriptor_representation_retains_typed_values(
    value_type: str,
    kb_type: str,
    value: str,
    expected: object,
) -> None:
    from lx_dtypes.models.contracts.table_import import TableDescriptor
    from lx_dtypes.models.knowledge_base.classification_choice_descriptor.ClassificationChoiceDescriptor import (
        ClassificationChoiceDescriptor,
    )

    mapping = TableDescriptor.model_validate(
        {"column": "custom", "value_type": value_type}
    )
    descriptor = ClassificationChoiceDescriptor.model_validate(
        {
            "name": "test",
            "classification_choice_descriptor_type": kb_type,
            "selection_options": ["a", "b"],
        }
    )
    parsed = mapping.parse_value(value, descriptor)
    assert parsed == expected
    assert type(parsed) is type(expected)


@pytest.mark.parametrize(
    "value_type,kb_type,value",
    [
        ("boolean", "boolean", "yes"),
        ("number", "numeric", "1_000"),
        ("integer", "numeric", "12.5"),
        ("selection", "selection", '["missing"]'),
        ("selection", "selection", '["a", "a"]'),
        ("selection", "selection", '["a", "b"]'),
        ("selection", "selection", "[1]"),
        ("selection", "selection", "[" * 2000 + "]" * 2000),
        ("text", "text", "x" * 256),
    ],
)
def test_descriptor_representation_rejects_ambiguous_or_invalid_values(
    value_type: str,
    kb_type: str,
    value: str,
) -> None:
    from lx_dtypes.models.contracts.table_import import TableDescriptor
    from lx_dtypes.models.knowledge_base.classification_choice_descriptor.ClassificationChoiceDescriptor import (
        ClassificationChoiceDescriptor,
    )

    mapping = TableDescriptor.model_validate(
        {"column": "custom", "value_type": value_type}
    )
    descriptor = ClassificationChoiceDescriptor.model_validate(
        {
            "name": "test",
            "classification_choice_descriptor_type": kb_type,
            "selection_options": ["a", "b"],
        }
    )
    with pytest.raises(ValueError):
        mapping.parse_value(value, descriptor)
