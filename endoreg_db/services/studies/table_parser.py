"""Bounded table extraction into LX records, without database mutations."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid5
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import xlrd
from lx_dtypes.models.contracts.dtypes_record_persistence import (
    DtypesRecordClassificationChoiceDescriptorPayload,
    DtypesRecordClassificationChoicePayload,
    DtypesRecordClassificationGroupPayload,
    DtypesRecordFindingPayload,
    DtypesRecordPersistencePayload,
)
from lx_dtypes.models.contracts.table_import import (
    TableColumn,
    TableExtractionError,
    TableExtractor,
    TableMapping,
    TableRecord,
    TableSource,
)
from lx_dtypes.models.interface.KnowledgeBase import KnowledgeBase
from lx_dtypes.models.ledger.p_examination.Pydantic import PExamination
from lx_dtypes.models.meta.ReportMeta import ReportPatientInfo
from lx_dtypes.packages import load_registered_package
from lx_dtypes.utils.study_setup_yaml import MAX_SETUP_BYTES, parse_setup_yaml
from pydantic import BaseModel, ConfigDict, ValidationError
from xlrd.biffh import XLRDError

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.services.studies.table_prefill import (
    PatientExtractor,
    TablePrefill,
    TablePrefillRules,
    suggest_mapping,
)

if TYPE_CHECKING:
    from xlrd.sheet import Cell

MAX_TABLE_BYTES = 20 * 1024 * 1024
MAX_TABLE_ROWS = 10_000
MAX_TABLE_COLUMNS = 500
MAX_CELL_CHARS = 100_000


def load_table_mapping(mapping_file: Path) -> TableMapping:
    """The trusted local caller supplies a path; HTTP callers use owned mapping IDs."""
    with mapping_file.open("rb") as source:
        raw = source.read(MAX_SETUP_BYTES + 1)
    return parse_table_mapping(raw.decode("utf-8"))


def parse_table_mapping(raw: str) -> TableMapping:
    return TableMapping.model_validate(parse_setup_yaml(raw))


def spacy_patient_extractor(text: str) -> Mapping[str, object]:
    # PatientDataExtractor retains SensitiveMeta state. A fresh instance is
    # mandatory for each input so an unmatched row cannot inherit a prior name.
    from lx_anonymizer.ner.spacy_extractor import PatientDataExtractor

    return dict(PatientDataExtractor()(text))


def _table_rows(
    content: bytes, suffix: str, source: TableSource
) -> Iterable[list[str]]:
    try:
        yield from _read_table_rows(content, suffix, source)
    except (csv.Error, BadZipFile, XLRDError, ParseError, KeyError, OSError) as error:
        raise ValueError("Malformed table document") from error


def _checked_table_rows(
    content: bytes,
    suffix: str,
    source: TableSource,
    scanner: native.StudyTableScanner,
) -> Iterator[tuple[int, list[str]]]:
    for number, values in enumerate(_table_rows(content, suffix, source), start=1):
        if number < source.header_row:
            continue
        include, error = scanner.accept_row(number, values)
        if error is not None:
            raise TableExtractionError(number, *error)
        if include:
            yield number, values


def _read_table_rows(
    content: bytes, suffix: str, source: TableSource
) -> Iterable[list[str]]:
    if len(content) > MAX_TABLE_BYTES:
        raise ValueError("Table exceeds 20 MiB")
    if suffix == ".csv":
        reader = csv.reader(
            io.StringIO(content.decode(source.encoding), newline=""),
            delimiter=source.delimiter,
            strict=True,
        )
        for row in reader:
            yield native.normalize_study_table_row(iter(row), MAX_CELL_CHARS)
    elif suffix == ".xlsx":
        from openpyxl import load_workbook

        _check_workbook_expansion(content)
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
        try:
            if source.sheet is None and len(workbook.sheetnames) != 1:
                raise ValueError("Select a sheet for workbooks with multiple sheets")
            if source.sheet and source.sheet not in workbook.sheetnames:
                raise ValueError("Selected sheet is missing")
            sheet = workbook[source.sheet or workbook.sheetnames[0]]
            if sheet.max_column and sheet.max_column > MAX_TABLE_COLUMNS:
                raise ValueError("Workbook exceeds column limit")
            for cells in sheet.iter_rows():
                if any(cell.data_type in {"f", "e"} for cell in cells):
                    raise ValueError(
                        "Formula and error cells are not accepted; export values"
                    )
                yield native.normalize_study_table_row(
                    (cell.value for cell in cells), MAX_CELL_CHARS
                )
        finally:
            workbook.close()
    elif suffix == ".xls":
        workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        try:
            if source.sheet is None and workbook.nsheets != 1:
                raise ValueError("Select a sheet for workbooks with multiple sheets")
            sheet = (
                workbook.sheet_by_name(source.sheet)
                if source.sheet
                else workbook.sheet_by_index(0)
            )
            if (
                sheet.ncols > MAX_TABLE_COLUMNS
                or sheet.nrows > MAX_TABLE_ROWS + source.header_row
            ):
                raise ValueError("Workbook exceeds table limits")
            for number in range(sheet.nrows):
                yield native.normalize_study_table_row(
                    _read_legacy_cells(sheet.row(number), workbook.datemode),
                    MAX_CELL_CHARS,
                )
        finally:
            workbook.release_resources()
    else:
        raise ValueError("Supported table formats are .csv, .xlsx and .xls")


def _read_legacy_cells(
    cells: Iterable[Cell], date_mode: Literal[0, 1]
) -> Iterator[object]:
    for cell in cells:
        if cell.ctype == xlrd.XL_CELL_ERROR:
            raise ValueError("Spreadsheet error cells are not accepted")
        value: object = cell.value
        if cell.ctype == xlrd.XL_CELL_DATE:
            if not isinstance(value, float):
                raise ValueError("Invalid spreadsheet date cell")
            value = xlrd.xldate_as_datetime(value, date_mode)
        yield value


def _check_workbook_expansion(content: bytes) -> None:
    with ZipFile(io.BytesIO(content)) as archive:
        if sum(member.file_size for member in archive.infolist()) > MAX_TABLE_BYTES * 5:
            raise ValueError("Expanded workbook exceeds 100 MiB")


def table_sheet_names(content: bytes, suffix: str) -> list[str]:
    """Worksheet names of a bounded workbook; CSV files have none."""
    if len(content) > MAX_TABLE_BYTES:
        raise ValueError("Table exceeds 20 MiB")
    try:
        if suffix == ".csv":
            return []
        if suffix == ".xlsx":
            from openpyxl import load_workbook

            _check_workbook_expansion(content)
            workbook = load_workbook(io.BytesIO(content), read_only=True)
            try:
                return list(workbook.sheetnames)
            finally:
                workbook.close()
        if suffix == ".xls":
            legacy = xlrd.open_workbook(file_contents=content, on_demand=True)
            try:
                return list(legacy.sheet_names())
            finally:
                legacy.release_resources()
    except (BadZipFile, XLRDError, ParseError, KeyError, OSError) as error:
        raise ValueError("Malformed table document") from error
    raise ValueError("Supported table formats are .csv, .xlsx and .xls")


def _columns(spec: TableMapping) -> dict[str, TableColumn]:
    columns = {
        "row_id": spec.row_id,
        "first_name": spec.first_name,
        "last_name": spec.last_name,
        "dob": spec.dob,
        "gender": spec.gender,
        "examination_date": spec.examination_date,
        "examination": spec.examination,
    }
    for name, group in spec.finding_groups().items():
        columns[f"findings.{name}"] = group.finding
        for key, classification in group.classification_groups().items():
            columns[f"findings.{name}.{key}"] = classification.choice
            for name_descriptor, descriptor in classification.descriptors.items():
                columns[f"findings.{name}.{key}.descriptors.{name_descriptor}"] = (
                    descriptor.column
                )
    return columns


def _extract(
    column: TableColumn,
    value: str,
    *,
    target: str,
    number: int,
    extractors: Mapping[str, TableExtractor],
    cache: dict[tuple[str, str], Mapping[str, object]],
) -> str:
    if column.extractor is not None:
        key = (column.extractor, value)
        if key not in cache:
            cache[key] = extractors[column.extractor](value)
        extracted = cache[key].get(column.output or "")
        value = native.normalize_study_table_cell(extracted, MAX_CELL_CHARS)
    if not value:
        if column.required:
            raise TableExtractionError(number, target, "required_value_missing")
        return ""
    if column.values:
        if value not in column.values:
            raise TableExtractionError(number, target, "unmapped_value")
        value = column.values[value]
    if column.date_format:
        # Native Excel dates are normalized to ISO; text also accepts the
        # explicitly configured source format.
        try:
            parsed_date = date.fromisoformat(value)
        except ValueError:
            parsed_date = datetime.strptime(value, column.date_format).date()
        value = parsed_date.isoformat()
    return value


def parse_table_records(
    mapping_file: Path,
    source_file: Path,
    *,
    extractors: Mapping[str, TableExtractor] | None = None,
) -> list[TableRecord]:
    """Public file API: YAML + CSV/XLS/XLSX → validated LX records, no writes."""
    with source_file.open("rb") as source:
        content = source.read(MAX_TABLE_BYTES + 1)
    return extract_table_records(
        load_table_mapping(mapping_file),
        content,
        source_file.suffix.lower(),
        extractors=extractors,
    )


def _encode_mapping_value(value: str) -> bytes:
    return value.encode("utf-8", errors="surrogatepass")


def extract_table_records(
    spec: TableMapping,
    content: bytes,
    suffix: str,
    *,
    extractors: Mapping[str, TableExtractor] | None = None,
) -> list[TableRecord]:
    registered: dict[str, TableExtractor] = {"spacy_patient": spacy_patient_extractor}
    if extractors is not None:
        registered.update(extractors)
    columns = _columns(spec)
    if any(
        col.extractor is not None and col.extractor not in registered
        for col in columns.values()
    ):
        raise ValueError("Mapping requests an unregistered extractor")
    kb = load_registered_package(
        spec.knowledge_base.knowledge_base_module,
        version=spec.knowledge_base.knowledge_base_version,
    )
    records: list[TableRecord] = []
    scanner = native.StudyTableScanner(
        MAX_TABLE_ROWS + spec.source.header_row, MAX_TABLE_COLUMNS
    )
    rows = _checked_table_rows(content, suffix, spec.source, scanner)
    first = next(rows, None)
    if first is None:
        raise ValueError("Table contains no data rows")
    header_number, header = first
    fields = tuple(columns.items())
    projection = native.StudyRowProjection(
        header,
        [
            (
                [_encode_mapping_value(name) for name in column.columns],
                _encode_mapping_value(column.separator),
                _encode_mapping_value(column.value)
                if column.value is not None
                else None,
            )
            for _, column in fields
        ],
    )
    missing_field = projection.first_missing_field()
    if missing_field is not None:
        raise TableExtractionError(
            header_number, fields[missing_field][0], "source_column_missing"
        )
    for number, values in rows:
        projection.begin_row(values)
        extracted: dict[str, str] = {}
        cache: dict[tuple[str, str], Mapping[str, object]] = {}
        for index, (target, column) in enumerate(fields):
            try:
                value = projection.project_field(index).decode(
                    "utf-8", errors="surrogatepass"
                )
                extracted[target] = _extract(
                    column,
                    value if column.value is not None else value.strip(),
                    target=target,
                    number=number,
                    extractors=registered,
                    cache=cache,
                )
            except TableExtractionError:
                raise
            except (ValueError, TypeError) as error:
                raise TableExtractionError(
                    number, target, "invalid_extracted_value"
                ) from error
        if not projection.record_source_identity(
            _encode_mapping_value(extracted["row_id"])
        ):
            raise TableExtractionError(number, "row_id", "duplicate_source_identity")
        try:
            records.append(_lx_record(spec, extracted, number, kb))
        except TableExtractionError:
            raise
        except (ValueError, KeyError, ValidationError) as error:
            raise TableExtractionError(
                number, "record", "invalid_identity_or_terminology"
            ) from error
    if not records:
        raise ValueError("Table contains no data rows")
    return records


MAX_PREFILL_SAMPLES = 20
MAX_PREFILL_SAMPLE_CHARS = 1000
MAX_INSPECTED_VALUE_COLUMNS = 50
MAX_INSPECTED_VALUES = 200
MAX_INSPECTED_VALUE_CHARS = 255


class TableColumnValues(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    column: str
    values: list[str]
    truncated: bool


class TableInspection(BaseModel):
    """Headers and requested distinct cells for mapping authoring; nothing is stored.

    Values are normalized exactly as the importer reads them, so they can be
    used verbatim as ``values`` keys of a :class:`TableColumn`. They are a list
    rather than a mapping because column names are data, not field names.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sheets: list[str]
    sheet_required: bool
    columns: list[str]
    row_count: int
    values: list[TableColumnValues]
    prefill: TablePrefill | None = None


def inspect_table(
    content: bytes,
    suffix: str,
    source: TableSource,
    *,
    value_columns: Sequence[str] = (),
    prefill_rules: TablePrefillRules | None = None,
    patient_extractor: PatientExtractor | None = None,
) -> TableInspection:
    """Read the header and distinct values of ``value_columns`` within import limits.

    With ``prefill_rules`` the first non-empty cells of each column are sampled
    in memory to suggest assignments; the samples are never returned.
    """
    if len(value_columns) > MAX_INSPECTED_VALUE_COLUMNS or len(
        set(value_columns)
    ) != len(value_columns):
        raise ValueError("Request at most 50 distinct value columns")
    sheets = table_sheet_names(content, suffix)
    if source.sheet is None and len(sheets) > 1:
        return TableInspection(
            sheets=sheets, sheet_required=True, columns=[], row_count=0, values=[]
        )
    scanner = native.StudyTableScanner(
        MAX_TABLE_ROWS + source.header_row, MAX_TABLE_COLUMNS
    )
    rows = _checked_table_rows(content, suffix, source, scanner)
    first = next(rows, None)
    if first is None:
        raise ValueError("Table has no header row")
    header_number, header = first
    header_positions = {name: index for index, name in enumerate(header)}
    if any(name not in header_positions for name in value_columns):
        raise TableExtractionError(header_number, "header", "source_column_missing")
    scanner.begin_inspection(
        [header_positions[name] for name in value_columns],
        (
            (MAX_INSPECTED_VALUES, MAX_INSPECTED_VALUE_CHARS),
            (MAX_PREFILL_SAMPLES, MAX_PREFILL_SAMPLE_CHARS)
            if prefill_rules is not None
            else None,
        ),
    )
    for _ in rows:
        pass
    row_count, inspected_values, samples = scanner.finish_inspection()
    return TableInspection(
        sheets=sheets,
        sheet_required=False,
        columns=header,
        row_count=row_count,
        values=[
            TableColumnValues(column=name, values=values, truncated=truncated)
            for name, (values, truncated) in zip(
                value_columns, inspected_values, strict=True
            )
        ],
        prefill=None
        if prefill_rules is None
        else suggest_mapping(
            header,
            dict(zip(header, samples, strict=True)),
            prefill_rules,
            extractor=patient_extractor,
        ),
    )


def _lx_record(
    spec: TableMapping, values: Mapping[str, str], number: int, kb: KnowledgeBase
) -> TableRecord:
    source_id = uuid5(spec.mapping_id, values["row_id"])
    examination_date = date.fromisoformat(values["examination_date"])
    timestamp = datetime.combine(examination_date, datetime.min.time(), tzinfo=UTC)
    examination = values["examination"]
    kb.get_examination(examination)
    findings: list[DtypesRecordFindingPayload] = []
    for group_name, group in spec.finding_groups().items():
        finding_name = values[f"findings.{group_name}"]
        if not finding_name:
            if any(
                value
                for key, value in values.items()
                if key.startswith(f"findings.{group_name}.")
            ):
                raise ValueError("Classification without finding")
            continue
        finding_id = uuid5(source_id, group_name)
        choices: list[DtypesRecordClassificationChoicePayload] = []
        for classification, mapping in group.classification_groups().items():
            target = f"findings.{group_name}.{classification}"
            choice_name = values[target]
            descriptor_values = {
                name: values[f"{target}.descriptors.{name}"]
                for name in mapping.descriptors
            }
            if not choice_name:
                if any(descriptor_values.values()):
                    raise ValueError("Descriptor without classification choice")
                continue
            choice_id = uuid5(finding_id, classification)
            kb_choice = kb.get_classification_choice(choice_name)
            descriptors: list[DtypesRecordClassificationChoiceDescriptorPayload] = []
            for name, mapping_descriptor in mapping.descriptors.items():
                value = descriptor_values[name]
                if not value:
                    continue
                if name not in kb_choice.classification_choice_descriptors:
                    raise ValueError(
                        "Descriptor is not allowed for classification choice"
                    )
                try:
                    typed_value = mapping_descriptor.parse_value(
                        value, kb.get_classification_choice_descriptor(name)
                    )
                except ValueError as error:
                    raise TableExtractionError(
                        number,
                        f"{target}.descriptors.{name}",
                        "invalid_descriptor_value",
                    ) from error
                descriptors.append(
                    DtypesRecordClassificationChoiceDescriptorPayload(
                        uuid=uuid5(choice_id, name),
                        created_at=timestamp,
                        descriptor_value=typed_value,
                        classification_choice_descriptor=name,
                        patient_finding_classification_choice=str(choice_id),
                    )
                )
            choices.append(
                DtypesRecordClassificationChoicePayload(
                    uuid=choice_id,
                    created_at=timestamp,
                    classification=classification,
                    classification_choice=choice_name,
                    patient_finding_classifications=str(finding_id),
                    patient_finding_classification_choice_descriptors=descriptors,
                )
            )
        findings.append(
            DtypesRecordFindingPayload(
                uuid=finding_id,
                created_at=timestamp,
                finding=finding_name,
                patient_examination=examination,
                patient_finding_classifications=[
                    DtypesRecordClassificationGroupPayload(
                        uuid=finding_id,
                        created_at=timestamp,
                        patient_finding=str(finding_id),
                        patient_finding_classification_choices=choices,
                    )
                ],
            )
        )
    record = DtypesRecordPersistencePayload(
        uuid=source_id,
        created_at=timestamp,
        patient=str(source_id),
        date=timestamp,
        examination=examination,
        patient_findings=findings,
        knowledge_base_module=spec.knowledge_base.knowledge_base_module,
        knowledge_base_version=spec.knowledge_base.knowledge_base_version,
    )
    kb.assert_examination_admissibility(
        PExamination.model_validate(record.model_dump(mode="python"))
    )
    return TableRecord(
        row_number=number,
        source_id=source_id,
        examination_date=examination_date,
        patient=ReportPatientInfo(
            first_name=values["first_name"],
            last_name=values["last_name"],
            dob=date.fromisoformat(values["dob"]),
            gender=values["gender"],
        ),
        record=record,
    )
