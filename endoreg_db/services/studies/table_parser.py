"""Bounded table extraction into LX records, without database mutations."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, time
from itertools import groupby
from math import isfinite
from pathlib import Path
from typing import Never
from uuid import UUID, uuid5

from lx_dtypes.models.contracts.dtypes_record_persistence import (
    DtypesRecordClassificationChoiceDescriptorPayload,
    DtypesRecordClassificationChoicePayload,
    DtypesRecordClassificationGroupPayload,
    DtypesRecordFindingPayload,
    DtypesRecordIndicationClassificationDescriptorPayload,
    DtypesRecordIndicationClassificationPayload,
    DtypesRecordIndicationPayload,
    DtypesRecordInterventionGroupPayload,
    DtypesRecordInterventionPayload,
    DtypesRecordPersistencePayload,
)
from lx_dtypes.models.contracts.table_blocks import TableLayout
from lx_dtypes.models.contracts.table_import import (
    TableClassification,
    TableColumn,
    TableExtractionError,
    TableExtractor,
    TableMapping,
    TableRecord,
    TableSource,
)
from lx_dtypes.models.descriptor_value import DescriptorValue
from lx_dtypes.models.interface.KnowledgeBase import KnowledgeBase
from lx_dtypes.models.ledger.p_examination.Pydantic import PExamination
from lx_dtypes.models.meta.ReportMeta import ReportPatientInfo
from lx_dtypes.packages import load_registered_package
from lx_dtypes.utils.study_setup_yaml import MAX_SETUP_BYTES, parse_setup_yaml
from pydantic import BaseModel, ConfigDict, Field

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.services.studies.table_prefill import (
    PatientExtractor,
    TablePrefill,
    TablePrefillRules,
    suggest_mapping,
)

MAX_TABLE_BYTES = 20 * 1024 * 1024
MAX_TABLE_ROWS = 10_000
MAX_TABLE_COLUMNS = 500
MAX_CELL_CHARS = 100_000
SUPPORTED_TABLE_SUFFIXES = frozenset(
    {
        ".csv",
        ".tsv",
        ".xlsx",
        ".xlsm",
        ".xlsb",
        ".xls",
        ".ods",
        ".html",
        ".htm",
        ".docx",
    }
)

SourceCoordinate = int | str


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


_SOURCE_ERRORS = {
    "malformed_table_document": "Malformed table document",
    "format_mismatch": "Malformed table document",
    "table_too_large": "Table exceeds 20 MiB",
    "workbook_expanded_too_large": "Expanded workbook exceeds 100 MiB",
    "table_limit_exceeded": "Workbook exceeds table limits",
    "formula_or_error_cell": "Formula and error cells are not accepted; export values",
    "sheet_required": "Select a sheet for workbooks with multiple sheets",
    "sheet_missing": "Selected sheet is missing",
    "unsupported_cell_type": "Unsupported spreadsheet cell type",
    "table_header_selection_mismatch": "Table header selection does not match an available table",
    "block_source_column_missing": "Requested values must name a listed table column",
    "too_many_value_columns": "Request at most 50 distinct value columns",
    "cell_too_long": "Cell exceeds limits or contains a null character",
    "nul_character": "Cell exceeds limits or contains a null character",
    "non_finite_number": "Non-finite numeric cell",
}


def _position(number: int, transposed: bool) -> SourceCoordinate:
    if not transposed:
        return number
    letters: list[str] = []
    while number:
        number, index = divmod(number - 1, 26)
        letters.append(chr(ord("A") + index))
    return "".join(reversed(letters))


def _raise_native(
    error: native.NativeValidationError,
    *,
    no_header: str = "Table has no header row",
) -> Never:
    code: object = error.args[0]
    if not isinstance(code, str):
        raise error
    if code == "no_header":
        raise ValueError(no_header) from error
    if len(error.args) == 3:
        number: object = error.args[1] if error.args[1] is not None else error.args[2]
        if isinstance(number, (int, str)):
            field = {
                "empty_or_duplicate_header": "header",
                "source_column_missing": "header",
                "group_not_contiguous": "table",
            }.get(code, "table")
            raise TableExtractionError(number, field, code) from error
    raise ValueError(_SOURCE_ERRORS.get(code, "Malformed table document")) from error


def _table_document(
    content: bytes, suffix: str, source: TableSource
) -> native.TableDocument:
    if suffix not in SUPPORTED_TABLE_SUFFIXES:
        supported = ", ".join(sorted(SUPPORTED_TABLE_SUFFIXES))
        raise ValueError(f"Supported table formats are {supported}")
    return native.TableDocument(
        content,
        suffix,
        source.delimiter,
        source.encoding,
        MAX_TABLE_BYTES,
        MAX_TABLE_BYTES * 5,
        MAX_TABLE_ROWS + source.header_row,
        MAX_TABLE_COLUMNS,
        MAX_CELL_CHARS,
    )


def table_sheet_names(content: bytes, suffix: str) -> list[str]:
    """Worksheet names of a bounded workbook; delimited files have none."""
    source = TableSource()
    try:
        return _table_document(content, suffix, source).sheet_names()
    except native.NativeValidationError as error:
        _raise_native(error)


def normalize_extractor_value(value: object, max_chars: int = MAX_CELL_CHARS) -> str:
    """Keep the registered Python extractor's scalar contract unchanged."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return (
            value.date().isoformat() if value.time() == time.min else value.isoformat()
        )
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("Non-finite numeric cell")
        if value.is_integer():
            value = int(value)
    if not isinstance(value, (str, int, float)):
        raise ValueError("Unsupported spreadsheet cell type")
    text = str(value).strip()
    if len(text) > max_chars or "\0" in text:
        raise ValueError("Cell exceeds limits or contains a null character")
    return text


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
        target = f"findings.{name}"
        columns[target] = group.finding
        columns.update(_classification_columns(target, group.classification_groups()))
        columns.update(
            {
                f"{target}.interventions.{key}": col
                for key, col in group.interventions.items()
            }
        )
    for name, group in spec.indications.items():
        target = f"indications.{name}"
        columns[target] = group.indication
        columns.update(_classification_columns(target, group.classification_groups()))
    columns.update({f"examiners.{key}": col for key, col in spec.examiners.items()})
    return columns


def _classification_columns(
    prefix: str, classifications: Mapping[str, TableClassification]
) -> Iterator[tuple[str, TableColumn]]:
    for name, classification in classifications.items():
        target = f"{prefix}.{name}"
        yield target, classification.choice
        for key, descriptor in classification.descriptors.items():
            yield f"{target}.descriptors.{key}", descriptor.column


def _extract(
    column: TableColumn,
    value: str,
    *,
    target: str,
    number: SourceCoordinate,
    extractors: Mapping[str, TableExtractor],
    cache: dict[tuple[str, str], Mapping[str, object]],
) -> str:
    if column.extractor is not None:
        key = (column.extractor, value)
        if key not in cache:
            cache[key] = extractors[column.extractor](value)
        extracted = cache[key].get(column.output or "")
        value = normalize_extractor_value(extracted, MAX_CELL_CHARS)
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
    """Read a mapping and table into validated LX records."""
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
    fields = tuple(columns.items())
    required_keys = list(
        dict.fromkeys(key for column in columns.values() for key in column.columns)
    )
    try:
        rows = _table_document(content, suffix, spec.source).rows(
            spec.source.model_dump_json(), required_keys, spec.source.sheet
        )
        projection = native.StudyRowProjection(
            rows.header,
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
                rows.header_row, fields[missing_field][0], "source_column_missing"
            )
        records: list[TableRecord] = []
        members = _project_members(rows, projection, fields, registered)
        grouped = spec.source.record_shape.kind == "grouped"
        for _, group in groupby(members, key=lambda member: member[0]):
            _, number, extracted = next(group)
            if not projection.record_source_identity(
                _encode_mapping_value(extracted["row_id"])
            ):
                raise TableExtractionError(
                    number, "row_id", "duplicate_source_identity"
                )
            try:
                records.append(_lx_record(spec, extracted, number, kb, group, grouped))
            except TableExtractionError:
                raise
            except (ValueError, KeyError) as error:
                if isinstance(error, native.NativeValidationError):
                    raise
                raise TableExtractionError(
                    number, "record", "invalid_identity_or_terminology"
                ) from error
    except native.NativeValidationError as error:
        _raise_native(error, no_header="Table contains no data rows")
    if not records:
        raise ValueError("Table contains no data rows")
    return records


def _project_members(
    rows: native.RowStream,
    projection: native.StudyRowProjection,
    fields: tuple[tuple[str, TableColumn], ...],
    extractors: Mapping[str, TableExtractor],
) -> Iterator[tuple[int, SourceCoordinate, dict[str, str]]]:
    group_number = 0
    transposed = rows.is_transposed
    while (member := rows.next_member()) is not None:
        starts_group, coordinate, values = member
        group_number += int(starts_group)
        number = _position(coordinate, transposed)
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
                    extractors=extractors,
                    cache=cache,
                )
            except TableExtractionError:
                raise
            except (ValueError, TypeError) as error:
                raise TableExtractionError(
                    number, target, "invalid_extracted_value"
                ) from error
        yield group_number, number, extracted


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


class BlockValueColumn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    block_id: str = Field(pattern=r"^tb_[a-f0-9]{16}$")
    key: str = Field(min_length=1, max_length=MAX_CELL_CHARS)


class TableBlockPrefill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    block_id: str
    prefill: TablePrefill


class TableInspection(BaseModel):
    """Headers, layout and explicitly requested values for mapping authoring."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sheets: list[str]
    sheet_required: bool
    columns: list[str]
    row_count: int
    values: list[TableColumnValues]
    prefill: TablePrefill | None = None
    layout: TableLayout
    prefill_by_block: list[TableBlockPrefill] = Field(
        default_factory=list[TableBlockPrefill]
    )


def _legacy_inspection(
    rows: native.RowStream,
    value_columns: Sequence[str],
    sample: bool,
) -> tuple[int, list[TableColumnValues], dict[str, list[str]]]:
    header_positions = {name: index for index, name in enumerate(rows.header)}
    if any(name not in header_positions for name in value_columns):
        raise TableExtractionError(rows.header_row, "header", "source_column_missing")
    inspected = {name: set[str]() for name in value_columns}
    requested_positions = [(name, header_positions[name]) for name in value_columns]
    truncated: set[str] = set()
    row_count = 0
    samples: dict[str, list[str]] = (
        {name: [] for name in header_positions} if sample else {}
    )
    while (member := rows.next_member()) is not None:
        _, _, values = member
        row_count += 1
        for name, position in requested_positions:
            value = values[position]
            seen = inspected[name]
            if not value or value in seen:
                continue
            if (
                len(seen) >= MAX_INSPECTED_VALUES
                or len(value) > MAX_INSPECTED_VALUE_CHARS
            ):
                truncated.add(name)
            else:
                seen.add(value)
        for name, kept in samples.items():
            value = values[header_positions[name]]
            if (
                value
                and len(kept) < MAX_PREFILL_SAMPLES
                and len(value) <= MAX_PREFILL_SAMPLE_CHARS
            ):
                kept.append(value)
    return (
        row_count,
        [
            TableColumnValues(
                column=name, values=sorted(seen), truncated=name in truncated
            )
            for name, seen in inspected.items()
        ],
        samples,
    )


def inspect_table(
    content: bytes,
    suffix: str,
    source: TableSource,
    *,
    value_columns: Sequence[str] = (),
    block_value_columns: Sequence[BlockValueColumn] = (),
    layout_only: bool = False,
    prefill_rules: TablePrefillRules | None = None,
    patient_extractor: PatientExtractor | None = None,
) -> TableInspection:
    """Inspect a grid and use bounded samples only for server-side suggestions."""
    block_requests = [(column.block_id, column.key) for column in block_value_columns]
    if (
        len(value_columns) + len(block_requests) > MAX_INSPECTED_VALUE_COLUMNS
        or len(set(value_columns)) != len(value_columns)
        or len(set(block_requests)) != len(block_requests)
        or (layout_only and value_columns)
    ):
        raise ValueError("Request at most 50 distinct value columns")
    header: list[str] = []
    values: list[TableColumnValues] = []
    row_count = 0
    prefill: TablePrefill | None = None
    try:
        document = _table_document(content, suffix, source)
        sheets = document.sheet_names()
        sheet_required = source.sheet is None and len(sheets) > 1
        if not sheet_required and not layout_only:
            legacy_source = TableSource(header_row=source.header_row)
            rows = document.rows(legacy_source.model_dump_json(), [], source.sheet)
            header = rows.header
            row_count, values, samples = _legacy_inspection(
                rows, value_columns, prefill_rules is not None
            )
            if prefill_rules is not None:
                prefill = suggest_mapping(
                    header, samples, prefill_rules, extractor=patient_extractor
                )
        layout_json, block_samples = document.layout(
            block_requests,
            (
                MAX_INSPECTED_VALUE_COLUMNS,
                MAX_INSPECTED_VALUES,
                MAX_INSPECTED_VALUE_CHARS,
            ),
            source.sheet,
            (MAX_PREFILL_SAMPLES, MAX_PREFILL_SAMPLE_CHARS)
            if prefill_rules is not None
            else None,
            (source.block.anchor, source.block.header_rows, source.block.orientation)
            if source.block is not None
            else None,
        )
    except native.NativeValidationError as error:
        _raise_native(error)
    return TableInspection(
        sheets=sheets,
        sheet_required=sheet_required,
        columns=header,
        row_count=row_count,
        values=values,
        prefill=prefill,
        layout=TableLayout.model_validate_json(layout_json),
        prefill_by_block=[
            TableBlockPrefill(
                block_id=block_id,
                prefill=suggest_mapping(
                    [key for key, _ in entries],
                    dict(entries),
                    prefill_rules,
                    extractor=patient_extractor,
                ),
            )
            for block_id, entries in block_samples
        ]
        if prefill_rules is not None
        else [],
    )


def _classifications(
    prefix: str,
    mapping: Mapping[str, TableClassification],
    values: Mapping[str, str],
    number: SourceCoordinate,
    kb: KnowledgeBase,
) -> Iterator[tuple[str, str, dict[str, DescriptorValue]]]:
    for classification, rule in mapping.items():
        target = f"{prefix}.{classification}"
        choice_name = values[target]
        if not choice_name:
            if any(values[f"{target}.descriptors.{name}"] for name in rule.descriptors):
                raise ValueError("Descriptor without classification choice")
            continue
        descriptors: dict[str, DescriptorValue] = {}
        for name, descriptor in rule.descriptors.items():
            value = values[f"{target}.descriptors.{name}"]
            if not value:
                continue
            kb_choice = kb.get_classification_choice(choice_name)
            if name not in kb_choice.classification_choice_descriptors:
                raise ValueError("Descriptor is not allowed for classification choice")
            try:
                descriptors[name] = descriptor.parse_value(
                    value, kb.get_classification_choice_descriptor(name)
                )
            except ValueError as error:
                raise TableExtractionError(
                    number, f"{target}.descriptors.{name}", "invalid_descriptor_value"
                ) from error
        yield classification, choice_name, descriptors


def _finding_records(
    spec: TableMapping,
    values: Mapping[str, str],
    number: SourceCoordinate,
    kb: KnowledgeBase,
    source_id: UUID,
    timestamp: datetime,
    member_index: int | None,
) -> Iterator[DtypesRecordFindingPayload]:
    for group_name, group in spec.finding_groups().items():
        target = f"findings.{group_name}"
        finding_name = values[target]
        if not finding_name:
            _reject_orphan_fields(target, values)
            continue
        finding_key = (
            group_name
            if member_index is None
            else f"member:{member_index}:{group_name}"
        )
        finding_id = uuid5(source_id, finding_key)
        choices: list[DtypesRecordClassificationChoicePayload] = []
        for classification, choice_name, descriptors in _classifications(
            target, group.classification_groups(), values, number, kb
        ):
            choice_id = uuid5(finding_id, classification)
            choices.append(
                DtypesRecordClassificationChoicePayload(
                    uuid=choice_id,
                    created_at=timestamp,
                    classification=classification,
                    classification_choice=choice_name,
                    patient_finding_classifications=str(finding_id),
                    patient_finding_classification_choice_descriptors=[
                        DtypesRecordClassificationChoiceDescriptorPayload(
                            uuid=uuid5(choice_id, name),
                            created_at=timestamp,
                            descriptor_value=value,
                            classification_choice_descriptor=name,
                            patient_finding_classification_choice=str(choice_id),
                        )
                        for name, value in descriptors.items()
                    ],
                )
            )
        intervention_group_id = uuid5(finding_id, "interventions")
        interventions = [
            DtypesRecordInterventionPayload(
                uuid=uuid5(intervention_group_id, name),
                created_at=timestamp,
                intervention=values[f"{target}.interventions.{name}"],
                patient_finding_interventions=str(intervention_group_id),
            )
            for name in group.interventions
            if values[f"{target}.interventions.{name}"]
        ]
        yield DtypesRecordFindingPayload(
            uuid=finding_id,
            created_at=timestamp,
            finding=finding_name,
            patient_examination=values["examination"],
            patient_finding_classifications=[
                DtypesRecordClassificationGroupPayload(
                    uuid=finding_id,
                    created_at=timestamp,
                    patient_finding=str(finding_id),
                    patient_finding_classification_choices=choices,
                )
            ],
            patient_finding_interventions=[
                DtypesRecordInterventionGroupPayload(
                    uuid=intervention_group_id,
                    created_at=timestamp,
                    patient_finding=str(finding_id),
                    patient_finding_interventions=interventions,
                )
            ]
            if interventions
            else [],
        )


def _indication_records(
    spec: TableMapping,
    values: Mapping[str, str],
    number: SourceCoordinate,
    kb: KnowledgeBase,
    source_id: UUID,
    timestamp: datetime,
) -> Iterator[DtypesRecordIndicationPayload]:
    for name, rule in spec.indications.items():
        target = f"indications.{name}"
        indication_name = values[target]
        if not indication_name:
            _reject_orphan_fields(target, values)
            continue
        indication_id = uuid5(source_id, target)
        choices: list[DtypesRecordIndicationClassificationPayload] = []
        for classification, choice_name, descriptors in _classifications(
            target, rule.classification_groups(), values, number, kb
        ):
            choice_id = uuid5(indication_id, classification)
            choices.append(
                DtypesRecordIndicationClassificationPayload(
                    uuid=choice_id,
                    created_at=timestamp,
                    classification=classification,
                    classification_choice=choice_name,
                    patient_indication=str(indication_id),
                    patient_indication_classification_descriptors=[
                        DtypesRecordIndicationClassificationDescriptorPayload(
                            uuid=uuid5(choice_id, descriptor),
                            created_at=timestamp,
                            descriptor_value=value,
                            classification_choice_descriptor=descriptor,
                            patient_indication_classification=str(choice_id),
                        )
                        for descriptor, value in descriptors.items()
                    ],
                )
            )
        yield DtypesRecordIndicationPayload(
            uuid=indication_id,
            created_at=timestamp,
            indication=indication_name,
            patient_examination=values["examination"],
            patient_indication_classifications=choices,
        )


def _reject_orphan_fields(target: str, values: Mapping[str, str]) -> None:
    if any(value for key, value in values.items() if key.startswith(f"{target}.")):
        raise ValueError("Clinical details require their parent field")


def _lx_record(
    spec: TableMapping,
    values: Mapping[str, str],
    number: SourceCoordinate,
    kb: KnowledgeBase,
    remaining_group: Iterator[tuple[int, SourceCoordinate, dict[str, str]]],
    grouped: bool,
) -> TableRecord:
    source_id = uuid5(spec.mapping_id, values["row_id"])
    examination_date = date.fromisoformat(values["examination_date"])
    timestamp = datetime.combine(examination_date, datetime.min.time(), tzinfo=UTC)
    examination = values["examination"]
    kb.get_examination(examination)
    findings = list(
        _finding_records(
            spec, values, number, kb, source_id, timestamp, 0 if grouped else None
        )
    )
    member_slices: list[tuple[SourceCoordinate, slice]] = []
    if grouped:
        member_slices.append((number, slice(0, len(findings))))
        shared_keys = tuple(key for key in values if not key.startswith("findings."))
        for index, (_, member_number, member) in enumerate(remaining_group, start=1):
            for key in shared_keys:
                if member[key] != values[key]:
                    raise TableExtractionError(
                        member_number, key, "group_field_conflict"
                    )
            start = len(findings)
            try:
                findings.extend(
                    _finding_records(
                        spec, member, member_number, kb, source_id, timestamp, index
                    )
                )
            except TableExtractionError:
                raise
            except (ValueError, KeyError) as error:
                raise TableExtractionError(
                    member_number, "record", "invalid_identity_or_terminology"
                ) from error
            member_slices.append((member_number, slice(start, len(findings))))
    record = DtypesRecordPersistencePayload(
        uuid=source_id,
        created_at=timestamp,
        patient=str(source_id),
        date=timestamp,
        examination=examination,
        examiners=list(
            dict.fromkeys(
                values[f"examiners.{key}"]
                for key in spec.examiners
                if values[f"examiners.{key}"]
            )
        ),
        patient_findings=findings,
        patient_indications=list(
            _indication_records(spec, values, number, kb, source_id, timestamp)
        ),
        knowledge_base_module=spec.knowledge_base.knowledge_base_module,
        knowledge_base_version=spec.knowledge_base.knowledge_base_version,
    )
    examination_payload = PExamination.model_validate(record.model_dump(mode="python"))
    try:
        kb.assert_examination_admissibility(examination_payload)
    except ValueError:
        for member_number, member_slice in member_slices:
            candidate = examination_payload.model_copy(
                update={
                    "patient_findings": examination_payload.patient_findings[
                        member_slice
                    ],
                    "patient_indications": [],
                }
            )
            try:
                kb.assert_examination_admissibility(candidate)
            except ValueError as error:
                raise TableExtractionError(
                    member_number, "record", "invalid_identity_or_terminology"
                ) from error
        raise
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
